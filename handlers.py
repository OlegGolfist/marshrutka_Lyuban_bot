from __future__ import annotations

import html
import logging
import re
from datetime import date, timedelta
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from booking import BookingManager, extract_sms_code, normalize_belarus_phone
from config import DIRECTIONS, SITE_URL, Settings
from formatting import (
    format_date_full,
    format_date_short,
    format_direction,
    format_profile_summary,
    format_schedule_message,
    format_seats,
    format_trips_list,
    format_watch_summary,
    today_minsk,
)
from scraper import ScraperError, StolicaExpressClient, Trip
from storage import Watch, WatchStorage

logger = logging.getLogger(__name__)

_TIME_RANGE_RE = re.compile(
    r"^\s*(\d{1,2})(?::(\d{2}))?\s*[-–—\s]+\s*(\d{1,2})(?::(\d{2}))?\s*$"
)

TIME_PRESETS: dict[str, tuple[str, str, str]] = {
    "morning": ("🌅 Утро (00:00–12:00)", "00:00", "12:00"),
    "day": ("☀️ День (12:00–17:00)", "12:00", "17:00"),
    "evening": ("🌆 Вечер (17:00–23:59)", "17:00", "23:59"),
}

STOPS_PER_PAGE = 16


def parse_user_date(raw: str, *, today: date | None = None) -> date | None:
    """Парсит дату от пользователя: ДД.ММ.ГГГГ, ДД-ММ-ГГГГ, ГГГГ-ММ-ДД или ДД.ММ."""
    ref = today or today_minsk()
    text = raw.strip()

    m_iso = re.match(r"^(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})$", text)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            return None

    m_full = re.match(r"^(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{2,4})$", text)
    if m_full:
        day, month, year = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
        if year < 100:
            year += 2000
        try:
            return date(year, month, day)
        except ValueError:
            return None

    m_short = re.match(r"^(\d{1,2})[.\-/](\d{1,2})$", text)
    if m_short:
        day, month = int(m_short.group(1)), int(m_short.group(2))
        try:
            candidate = date(ref.year, month, day)
        except ValueError:
            return None
        if candidate < ref:
            try:
                candidate = date(ref.year + 1, month, day)
            except ValueError:
                return None
        return candidate

    return None


def parse_user_time_range(raw: str) -> tuple[str, str] | None:
    """Парсит диапазон времени вида '07:00-14:30', '7-15', '08:00 12:00'."""
    m = _TIME_RANGE_RE.match(raw)
    if not m:
        return None
    h1, m1 = int(m.group(1)), int(m.group(2) or 0)
    h2, m2 = int(m.group(3)), int(m.group(4) or 0)
    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
        return None
    start = f"{h1:02d}:{m1:02d}"
    end = f"{h2:02d}:{m2:02d}"
    if start > end:
        return None
    return start, end


class BotHandlers:
    def __init__(
        self,
        *,
        settings: Settings,
        storage: WatchStorage,
        client: StolicaExpressClient,
        booking_manager: BookingManager,
    ) -> None:
        self._settings = settings
        self._storage = storage
        self._client = client
        self._booking_manager = booking_manager

    def register(self, app: Application) -> None:
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("help", self.cmd_help))
        app.add_handler(CommandHandler("watch", self.cmd_watch))
        app.add_handler(CommandHandler("check", self.cmd_check))
        app.add_handler(CommandHandler("list", self.cmd_list))
        app.add_handler(CommandHandler("profile", self.cmd_profile))
        app.add_handler(CommandHandler("cancel", self.cmd_cancel))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text))

    # --- Проверка доступа ---

    def _is_allowed(self, user_id: int | None) -> bool:
        if not self._settings.allowed_user_ids:
            return True
        return user_id is not None and user_id in self._settings.allowed_user_ids

    async def _guard(self, update: Update) -> bool:
        user = update.effective_user
        if self._is_allowed(user.id if user else None):
            return True
        if update.callback_query:
            await self._safe_answer(update.callback_query, "⛔ Нет доступа к этому боту.", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("⛔ У вас нет доступа к этому боту.")
        return False

    # --- Клавиатуры ---

    def _main_menu_keyboard(self, user_id: int) -> InlineKeyboardMarkup:
        count = self._storage.count_user_active_watches(user_id)
        list_label = f"📋 Мои отслеживания ({count})" if count else "📋 Мои отслеживания"
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("➕ Добавить отслеживание", callback_data="menu:add")],
                [InlineKeyboardButton("🔍 Проверить места сейчас", callback_data="menu:now")],
                [InlineKeyboardButton(list_label, callback_data="menu:list")],
                [InlineKeyboardButton("⚡ Профиль автоброни и SMS", callback_data="menu:profile")],
                [
                    InlineKeyboardButton("🌐 Сайт бронирования", url=SITE_URL),
                    InlineKeyboardButton("ℹ️ Помощь", callback_data="menu:help"),
                ],
            ]
        )

    def _main_menu_text(self) -> str:
        return (
            "🚌 <b>Мониторинг и автобронь Столица-Экспресс</b>\n\n"
            "Выберите направление и дату — бот будет проверять сайт "
            f"<b>каждые {self._settings.check_interval_seconds} сек.</b>, уведомит о свободных местах "
            "и при включённой автоброне сам оформит заказ и подтвердит его по SMS-коду."
        )

    @staticmethod
    def _directions_keyboard(mode: str) -> InlineKeyboardMarkup:
        rows = [
            [
                InlineKeyboardButton(
                    format_direction(direction),
                    callback_data=f"dir:{mode}:{idx}",
                )
            ]
            for idx, direction in enumerate(DIRECTIONS)
        ]
        rows.append([InlineKeyboardButton("⬅️ Главное меню", callback_data="menu:home")])
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _dates_keyboard(mode: str, dir_idx: int) -> InlineKeyboardMarkup:
        today = today_minsk()
        buttons = [
            InlineKeyboardButton(
                format_date_short(today + timedelta(days=offset), today=today),
                callback_data=f"dt:{mode}:{dir_idx}:{(today + timedelta(days=offset)).strftime('%Y%m%d')}",
            )
            for offset in range(10)
        ]
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        rows.append(
            [
                InlineKeyboardButton(
                    "✏️ Ввести другую дату",
                    callback_data=f"dt_custom:{mode}:{dir_idx}",
                )
            ]
        )
        back_cb = "menu:add" if mode == "w" else "menu:now"
        rows.append([InlineKeyboardButton("⬅️ Другое направление", callback_data=back_cb)])
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _draft_keyboard(draft: dict[str, Any]) -> InlineKeyboardMarkup:
        dir_idx: int = draft["dir_idx"]
        trips: list[Trip] = draft["trips"]
        selected: set[str] = draft["selected"]
        auto_book: bool = bool(draft.get("auto_book", False))
        seats_needed: int = int(draft.get("seats_needed", 1))

        ab_label = (
            f"⚡ Автобронь: ВКЛ ({format_seats(str(seats_needed))})"
            if auto_book
            else "⚡ Автобронь: ВЫКЛ (только уведомление)"
        )
        rows: list[list[InlineKeyboardButton]] = [
            [InlineKeyboardButton(ab_label, callback_data="tog:ab")],
            [InlineKeyboardButton("🔔 Все рейсы за этот день", callback_data="save:all")],
        ]

        if trips:
            trip_buttons: list[InlineKeyboardButton] = []
            for idx, trip in enumerate(trips):
                is_sel = trip.departure in selected
                mark = "☑️" if is_sel else ("🟢" if trip.can_book else "🔴")
                seats_short = "3+" if "более" in trip.seats_text.lower() else trip.seats_text
                label = f"{mark} {trip.departure} ({seats_short})"
                trip_buttons.append(InlineKeyboardButton(label, callback_data=f"tog:{idx}"))

            for i in range(0, len(trip_buttons), 2):
                rows.append(trip_buttons[i : i + 2])

            if selected:
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"✅ Отслеживать выбранные ({len(selected)})",
                            callback_data="save:sel",
                        )
                    ]
                )

        rows.append(
            [
                InlineKeyboardButton("🕐 Интервал времени", callback_data="range:menu"),
                InlineKeyboardButton("🔄 Обновить", callback_data="ref:draft"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton("⬅️ Другая дата", callback_data=f"dir:w:{dir_idx}"),
                InlineKeyboardButton("🏠 Меню", callback_data="menu:home"),
            ]
        )
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _range_keyboard() -> InlineKeyboardMarkup:
        rows = [
            [InlineKeyboardButton(label, callback_data=f"range:preset:{key}")]
            for key, (label, _, _) in TIME_PRESETS.items()
        ]
        rows.append(
            [InlineKeyboardButton("✏️ Ввести свой интервал (напр. 07:00-14:00)", callback_data="range:custom")]
        )
        rows.append([InlineKeyboardButton("⬅️ Назад к рейсам", callback_data="range:back")])
        return InlineKeyboardMarkup(rows)

    def _profile_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📱 Телефон", callback_data="prof:phone"),
                    InlineKeyboardButton("💺 Кол-во мест", callback_data="prof:seats"),
                ],
                [InlineKeyboardButton("🚏 Посадка: Любань → Минск", callback_data="prof:stop:0:s1")],
                [InlineKeyboardButton("🚏 Посадка: Минск → Любань", callback_data="prof:stop:1:s1")],
                [InlineKeyboardButton("🏁 Высадка: Минск → Любань (опц.)", callback_data="prof:stop:1:s2")],
                [
                    InlineKeyboardButton("🚏 Любань → Слуцк", callback_data="prof:stop:2:s1"),
                    InlineKeyboardButton("🚏 Слуцк → Любань", callback_data="prof:stop:3:s1"),
                ],
                [
                    InlineKeyboardButton("💬 Комментарий", callback_data="prof:comment"),
                    InlineKeyboardButton("📲 SMS с Android", callback_data="prof:sms"),
                ],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="menu:home")],
            ]
        )

    @staticmethod
    def _stops_page_keyboard(
        stops: list[str],
        *,
        dir_idx: int,
        slot: str,
        page: int,
    ) -> InlineKeyboardMarkup:
        total_pages = max(1, (len(stops) + STOPS_PER_PAGE - 1) // STOPS_PER_PAGE)
        page = max(0, min(page, total_pages - 1))
        start = page * STOPS_PER_PAGE
        chunk = stops[start : start + STOPS_PER_PAGE]

        buttons = [
            InlineKeyboardButton(name, callback_data=f"pstop:{start + idx}")
            for idx, name in enumerate(chunk)
        ]
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]

        if slot == "s2":
            rows.append([InlineKeyboardButton("🚫 Без остановки высадки (до конечной)", callback_data="pstop:clear")])

        if total_pages > 1:
            nav: list[InlineKeyboardButton] = []
            if page > 0:
                nav.append(InlineKeyboardButton("⬅️ Назад", callback_data=f"pstop_p:{page - 1}"))
            nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
            if page + 1 < total_pages:
                nav.append(InlineKeyboardButton("Вперёд ➡️", callback_data=f"pstop_p:{page + 1}"))
            rows.append(nav)

        rows.append([InlineKeyboardButton("⬅️ К профилю", callback_data="menu:profile")])
        return InlineKeyboardMarkup(rows)

    # --- Вспомогательный рендер ---

    @staticmethod
    async def _safe_answer(query, text: str | None = None, *, show_alert: bool = False) -> None:
        try:
            await query.answer(text=text, show_alert=show_alert)
        except BadRequest:
            pass

    @staticmethod
    async def _safe_edit(
        query,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> bool:
        try:
            await query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return True
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return False
            raise

    @staticmethod
    def _draft_text(draft: dict[str, Any]) -> str:
        direction = DIRECTIONS[draft["dir_idx"]]
        trip_date = date.fromisoformat(draft["date"])
        trips: list[Trip] = draft["trips"]
        selected: set[str] = draft["selected"]
        auto_book: bool = bool(draft.get("auto_book", False))

        base = format_schedule_message(direction, trip_date, trips)
        hint_lines = ["", "<b>Настройка отслеживания:</b>"]
        if auto_book:
            hint_lines.append("⚡ <b>Автобронь ВКЛ</b> — при появлении мест бот сам отправит заявку и дождётся SMS-код.")
        if trips:
            hint_lines.append(
                "Нажмите <b>«Все рейсы за этот день»</b>, отметьте нужные рейсы кнопками ниже "
                "или задайте временной интервал."
            )
            if selected:
                hint_lines.append(f"Выбрано рейсов: <b>{', '.join(sorted(selected))}</b>")
        else:
            hint_lines.append(
                "Нажмите <b>«Все рейсы за этот день»</b> или выберите <b>«Интервал времени»</b> — "
                "бот сработает, как только откроется бронирование на эту дату."
            )
        return base + "\n" + "\n".join(hint_lines)

    # --- Команды ---

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        context.user_data.pop("awaiting", None)
        user = update.effective_user
        assert user is not None and update.effective_message is not None
        await update.effective_message.reply_text(
            self._main_menu_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=self._main_menu_keyboard(user.id),
            disable_web_page_preview=True,
        )

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        assert update.effective_message is not None
        user = update.effective_user
        assert user is not None
        await update.effective_message.reply_text(
            self._help_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=self._main_menu_keyboard(user.id),
            disable_web_page_preview=True,
        )

    async def cmd_profile(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        context.user_data.pop("awaiting", None)
        user = update.effective_user
        assert user is not None and update.effective_message is not None
        profile = self._storage.get_profile(user.id)
        await update.effective_message.reply_text(
            format_profile_summary(profile, self._settings),
            parse_mode=ParseMode.HTML,
            reply_markup=self._profile_keyboard(),
        )

    async def cmd_watch(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        context.user_data.pop("awaiting", None)
        user = update.effective_user
        assert user is not None and update.effective_message is not None
        if not self._can_add_watch(user.id):
            await update.effective_message.reply_text(
                f"⚠️ Достигнут лимит активных отслеживаний ({self._settings.max_watches_per_user}). "
                "Удалите ненужные в разделе «Мои отслеживания».",
                reply_markup=self._main_menu_keyboard(user.id),
            )
            return
        await update.effective_message.reply_text(
            "➕ <b>Новое отслеживание</b>\n\nШаг 1 из 3: выберите направление:",
            parse_mode=ParseMode.HTML,
            reply_markup=self._directions_keyboard("w"),
        )

    async def cmd_check(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        context.user_data.pop("awaiting", None)
        assert update.effective_message is not None
        await update.effective_message.reply_text(
            "🔍 <b>Проверка мест сейчас</b>\n\nВыберите направление:",
            parse_mode=ParseMode.HTML,
            reply_markup=self._directions_keyboard("c"),
        )

    async def cmd_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        context.user_data.pop("awaiting", None)
        user = update.effective_user
        assert user is not None and update.effective_message is not None
        text, kb = self._build_watches_list(user.id)
        await update.effective_message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True,
        )

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        context.user_data.pop("awaiting", None)
        user = update.effective_user
        assert user is not None and update.effective_message is not None
        cancelled_booking = await self._booking_manager.cancel_pending(user.id, notify=False)
        msg = "Ожидание SMS-кода и ввод отменены." if cancelled_booking else "Действие отменено."
        await update.effective_message.reply_text(
            msg,
            reply_markup=self._main_menu_keyboard(user.id),
        )

    def _help_text(self) -> str:
        return (
            "ℹ️ <b>Как работает бот</b>\n\n"
            "1. <b>Отслеживание мест:</b> нажмите «➕ Добавить отслеживание», выберите направление, дату и рейсы.\n"
            "2. <b>Автобронирование:</b> заполните телефон и остановку в разделе «⚡ Профиль автоброни» (/profile) "
            "и включите переключатель «⚡ Автобронь» при создании отслеживания.\n"
            "3. <b>Подтверждение по SMS:</b> когда появится место, бот сам отправит заявку на сайт. "
            "Если настроена пересылка SMS с Android (MacroDroid → webhook сервера) — код подтвердится "
            "автоматически. Также вы всегда можете ввести SMS-код вручную прямо в этот чат.\n\n"
            "<b>Команды:</b>\n"
            "/start — главное меню\n"
            "/watch — добавить отслеживание\n"
            "/check — проверить места сейчас\n"
            "/list — мои активные отслеживания\n"
            "/profile — профиль автоброни и настройка SMS\n"
            "/cancel — отменить ввод или ожидание SMS"
        )

    def _sms_setup_text(self, user_id: int) -> str:
        if not self._settings.sms_webhook_enabled:
            return (
                "📲 <b>Автоматическая пересылка SMS с Android</b>\n\n"
                "Сейчас встроенный SMS-вебхук <b>выключен</b>.\n"
                "Чтобы включить его на NobleHost:\n"
                "1. В файле <code>.env</code> (или в Startup) задайте секретный ключ:\n"
                "   <code>SMS_WEBHOOK_SECRET=придумайте_длинный_пароль</code>\n"
                "2. Убедитесь, что серверу выделен порт во вкладке <b>Network</b> в NobleHost "
                "(переменная <code>SERVER_PORT</code> подхватится автоматически, либо укажите <code>SMS_WEBHOOK_PORT</code>).\n"
                "3. Перезапустите сервер.\n\n"
                "Подробная пошаговая инструкция для MacroDroid есть в README."
            )

        base_url = (
            self._settings.sms_public_url
            if self._settings.sms_public_url
            else f"http://IP_СЕРВЕРА:{self._settings.sms_webhook_port}"
        )
        endpoint = f"{base_url}/sms"
        return (
            "📲 <b>Автоматическая пересылка SMS с Android (MacroDroid)</b>\n\n"
            f"Статус вебхука: 🟢 <b>Активен</b> (порт <code>{self._settings.sms_webhook_port}</code>)\n\n"
            "<b>Настройка в MacroDroid на Android:</b>\n"
            "1. Триггер: <b>Входящее SMS</b> (От кого: любое или Столица / текст содержит <code>код</code>).\n"
            "2. Действие: <b>HTTP-запрос (POST)</b>:\n"
            f"   • URL: <code>http://{html.escape(endpoint)}?token={html.escape(self._settings.sms_webhook_secret)}&amp;user_id={user_id}</code>\n"
            "   • Content-Type: <code>application/json</code>\n"
            "   • Тело запроса:\n"
            '<code>{"sender": "[sms_number]", "text": "[sms_message]"}</code>\n\n'
            "Нажмите кнопку ниже, чтобы проверить работу пересылки прямо сейчас!"
        )

    def _can_add_watch(self, user_id: int) -> bool:
        return self._storage.count_user_active_watches(user_id) < self._settings.max_watches_per_user

    def _build_watches_list(self, user_id: int) -> tuple[str, InlineKeyboardMarkup]:
        watches = self._storage.list_user_watches(user_id, active_only=True)
        if not watches:
            text = (
                "📋 <b>Активных отслеживаний нет</b>\n\n"
                "Нажмите «➕ Добавить отслеживание», чтобы получать уведомления о свободных местах."
            )
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("➕ Добавить отслеживание", callback_data="menu:add")],
                    [InlineKeyboardButton("🏠 Главное меню", callback_data="menu:home")],
                ]
            )
            return text, kb

        blocks = [format_watch_summary(w, display_num=idx) for idx, w in enumerate(watches, start=1)]
        text = f"📋 <b>Ваши активные отслеживания ({len(watches)})</b>\n\n" + "\n\n".join(blocks)

        rows: list[list[InlineKeyboardButton]] = []
        for idx, w in enumerate(watches, start=1):
            ab_icon = "⚡ВКЛ" if w.auto_book else "⚡ВЫКЛ"
            rows.append(
                [
                    InlineKeyboardButton(f"🔍 #{idx}", callback_data=f"chk:{w.id}"),
                    InlineKeyboardButton(f"{ab_icon} #{idx}", callback_data=f"ab:{w.id}"),
                    InlineKeyboardButton(f"❌ #{idx}", callback_data=f"del:{w.id}"),
                ]
            )

        if len(watches) >= 2:
            rows.append([InlineKeyboardButton("🗑 Удалить все", callback_data="delall:ask")])

        rows.append(
            [
                InlineKeyboardButton("➕ Добавить ещё", callback_data="menu:add"),
                InlineKeyboardButton("🏠 Меню", callback_data="menu:home"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    # --- Callback-кнопки ---

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        query = update.callback_query
        user = update.effective_user
        assert query is not None and user is not None
        data = query.data or ""

        if data == "noop":
            await self._safe_answer(query)
            return

        if not data.startswith("dt_custom:") and data not in ("range:custom", "prof:phone", "prof:comment"):
            context.user_data.pop("awaiting", None)

        if data == "menu:home":
            await self._safe_answer(query)
            await self._safe_edit(query, self._main_menu_text(), self._main_menu_keyboard(user.id))
            return

        if data == "menu:help":
            await self._safe_answer(query)
            await self._safe_edit(query, self._help_text(), self._main_menu_keyboard(user.id))
            return

        if data == "menu:profile":
            await self._safe_answer(query)
            profile = self._storage.get_profile(user.id)
            await self._safe_edit(query, format_profile_summary(profile, self._settings), self._profile_keyboard())
            return

        if data == "menu:add":
            if not self._can_add_watch(user.id):
                await self._safe_answer(
                    query,
                    f"Лимит отслеживаний ({self._settings.max_watches_per_user}) достигнут.",
                    show_alert=True,
                )
                return
            await self._safe_answer(query)
            await self._safe_edit(
                query,
                "➕ <b>Новое отслеживание</b>\n\nШаг 1 из 3: выберите направление:",
                self._directions_keyboard("w"),
            )
            return

        if data == "menu:now":
            await self._safe_answer(query)
            await self._safe_edit(
                query,
                "🔍 <b>Проверка мест сейчас</b>\n\nВыберите направление:",
                self._directions_keyboard("c"),
            )
            return

        if data == "menu:list":
            await self._safe_answer(query)
            text, kb = self._build_watches_list(user.id)
            await self._safe_edit(query, text, kb)
            return

        # --- Настройка профиля автоброни ---

        if data == "prof:phone":
            context.user_data["awaiting"] = {"kind": "phone"}
            await self._safe_answer(query)
            await self._safe_edit(
                query,
                "📱 <b>Введите ваш белорусский номер телефона</b>\n\n"
                "Примеры: <code>+375291234567</code>, <code>80291234567</code> или <code>291234567</code>.\n"
                "На этот номер сайт будет отправлять SMS-код подтверждения.",
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ К профилю", callback_data="menu:profile")]]),
            )
            return

        if data == "prof:seats":
            await self._safe_answer(query)
            await self._safe_edit(
                query,
                "💺 <b>Сколько мест бронировать по умолчанию?</b>",
                InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("1 место", callback_data="prof:seats:1"),
                            InlineKeyboardButton("2 места", callback_data="prof:seats:2"),
                            InlineKeyboardButton("3 места", callback_data="prof:seats:3"),
                        ],
                        [InlineKeyboardButton("⬅️ К профилю", callback_data="menu:profile")],
                    ]
                ),
            )
            return

        if data.startswith("prof:seats:"):
            val = data.split(":", 2)[2]
            if val in ("1", "2", "3"):
                profile = self._storage.set_profile_seats(user.id, int(val))
                await self._safe_answer(query, f"Сохранено: {format_seats(val)} ✓")
                await self._safe_edit(
                    query,
                    format_profile_summary(profile, self._settings),
                    self._profile_keyboard(),
                )
                return

        if data == "prof:comment":
            context.user_data["awaiting"] = {"kind": "comment"}
            await self._safe_answer(query)
            await self._safe_edit(
                query,
                "💬 <b>Введите комментарий к заказу</b> (до 255 символов)\n"
                "Или отправьте <code>-</code>, чтобы очистить комментарий.",
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ К профилю", callback_data="menu:profile")]]),
            )
            return

        if data == "prof:sms":
            await self._safe_answer(query)
            rows = []
            if self._settings.sms_webhook_enabled:
                rows.append([InlineKeyboardButton("🧪 Проверить приём SMS (3 мин.)", callback_data="prof:sms_test")])
            rows.append([InlineKeyboardButton("⬅️ К профилю", callback_data="menu:profile")])
            await self._safe_edit(query, self._sms_setup_text(user.id), InlineKeyboardMarkup(rows))
            return

        if data == "prof:sms_test":
            if not self._settings.sms_webhook_enabled:
                await self._safe_answer(query, "Сначала включите SMS-вебхук в настройках сервера.", show_alert=True)
                return
            self._booking_manager.enable_sms_test(user.id, query.message.chat_id, duration_seconds=180)
            await self._safe_answer(query, "Режим теста включён на 3 минуты ✓")
            await self._safe_edit(
                query,
                "🧪 <b>Ожидаю тестовое SMS на вебхук (3 минуты)...</b>\n\n"
                "Отправьте тестовый запрос из MacroDroid (или SMS с кодом вроде <code>Код: 4821</code>) — "
                "как только сервер получит его, я сразу пришлю подтверждение в этот чат.",
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="prof:sms")]]),
            )
            return

        if data.startswith("prof:stop:"):
            parts = data.split(":")
            if len(parts) != 4 or not parts[2].isdigit() or parts[3] not in ("s1", "s2"):
                await self._safe_answer(query)
                return
            dir_idx = int(parts[2])
            slot = parts[3]
            if not (0 <= dir_idx < len(DIRECTIONS)):
                await self._safe_answer(query)
                return
            direction = DIRECTIONS[dir_idx]
            boarding, dropoff = await self._booking_manager.fetch_stops_for_direction(direction)
            stops = boarding if slot == "s1" else dropoff
            if not stops:
                await self._safe_answer(query, "Для этого направления список остановок пуст.", show_alert=True)
                return
            context.user_data["stop_picker"] = {
                "dir_idx": dir_idx,
                "slot": slot,
                "stops": stops,
            }
            kind_title = "остановку посадки" if slot == "s1" else "остановку высадки"
            await self._safe_answer(query)
            await self._safe_edit(
                query,
                f"🚏 <b>Выберите {kind_title}</b> для направления <b>{html.escape(format_direction(direction))}</b>:",
                self._stops_page_keyboard(stops, dir_idx=dir_idx, slot=slot, page=0),
            )
            return

        if data.startswith("pstop_p:"):
            picker = context.user_data.get("stop_picker")
            page_str = data.split(":", 1)[1]
            if not picker or not page_str.isdigit():
                await self._safe_answer(query, "Откройте выбор остановки заново.")
                return
            direction = DIRECTIONS[picker["dir_idx"]]
            kind_title = "остановку посадки" if picker["slot"] == "s1" else "остановку высадки"
            await self._safe_answer(query)
            await self._safe_edit(
                query,
                f"🚏 <b>Выберите {kind_title}</b> для направления <b>{html.escape(format_direction(direction))}</b>:",
                self._stops_page_keyboard(
                    picker["stops"],
                    dir_idx=picker["dir_idx"],
                    slot=picker["slot"],
                    page=int(page_str),
                ),
            )
            return

        if data.startswith("pstop:"):
            picker = context.user_data.get("stop_picker")
            if not picker:
                await self._safe_answer(query, "Откройте выбор остановки заново.", show_alert=True)
                return
            val = data.split(":", 1)[1]
            direction = DIRECTIONS[picker["dir_idx"]]
            slot = picker["slot"]
            if val == "clear" and slot == "s2":
                profile = self._storage.set_profile_stop(user.id, direction, stop_s2="")
                await self._safe_answer(query, "Остановка высадки очищена ✓")
            elif val.isdigit() and 0 <= int(val) < len(picker["stops"]):
                chosen = picker["stops"][int(val)]
                if slot == "s1":
                    profile = self._storage.set_profile_stop(user.id, direction, stop_s=chosen)
                else:
                    profile = self._storage.set_profile_stop(user.id, direction, stop_s2=chosen)
                await self._safe_answer(query, f"Сохранено: {chosen} ✓")
            else:
                await self._safe_answer(query)
                return
            context.user_data.pop("stop_picker", None)
            await self._safe_edit(query, format_profile_summary(profile, self._settings), self._profile_keyboard())
            return

        # --- Отмена ожидающего бронирования ---

        if data == "book:cancel":
            cancelled = await self._booking_manager.cancel_pending(user.id, notify=False)
            await self._safe_answer(query, "Бронирование отменено" if cancelled else "Нет активной брони")
            await self._safe_edit(
                query,
                "🛑 Ожидание SMS-кода отменено, бронирование прервано.",
                self._main_menu_keyboard(user.id),
            )
            return

        # --- Быстрая бронь по кнопке из уведомления ---

        if data.startswith("qbook:"):
            parts = data.split(":")
            if len(parts) != 5 or not parts[1].isdigit() or not parts[4].isdigit():
                await self._safe_answer(query, "Некорректные данные.")
                return
            dir_idx = int(parts[1])
            ymd = parts[2]
            hhmm = parts[3]
            watch_id = int(parts[4])
            if not (0 <= dir_idx < len(DIRECTIONS)) or len(hhmm) != 4:
                await self._safe_answer(query, "Некорректные данные.")
                return
            direction = DIRECTIONS[dir_idx]
            try:
                trip_date = date(int(ymd[0:4]), int(ymd[4:6]), int(ymd[6:8]))
            except ValueError:
                await self._safe_answer(query, "Некорректная дата.")
                return
            departure = f"{hhmm[:2]}:{hhmm[2:]}"
            await self._safe_answer(query, "Отправляю заявку на сайт...")
            watch = self._storage.get_watch(watch_id)
            seats = watch.seats_needed if watch else None
            dummy_trip = Trip(
                key=f"{departure}-",
                departure=departure,
                arrival="",
                seats_text="",
                seats_min=1,
                can_book=True,
            )
            ok, msg = await self._booking_manager.start_booking(
                user_id=user.id,
                chat_id=query.message.chat_id,
                direction=direction,
                trip_date=trip_date,
                trip=dummy_trip,
                seats=seats,
                watch_id=watch_id if watch and watch.active else None,
                triggered_by_auto=False,
            )
            kb = (
                InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отменить бронирование", callback_data="book:cancel")]])
                if ok and self._booking_manager.has_pending(user.id)
                else InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Открыть сайт", url=SITE_URL)]])
            )
            await query.message.reply_text(
                msg,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return

        # --- Выбор направления -> показать даты ---

        if data.startswith("dir:"):
            parts = data.split(":")
            if len(parts) != 3 or parts[1] not in ("w", "c") or not parts[2].isdigit():
                await self._safe_answer(query, "Некорректные данные.")
                return
            mode, dir_idx = parts[1], int(parts[2])
            if not (0 <= dir_idx < len(DIRECTIONS)):
                await self._safe_answer(query, "Направление не найдено.")
                return
            await self._safe_answer(query)
            dir_label = html.escape(format_direction(DIRECTIONS[dir_idx]))
            title = (
                f"➕ <b>Новое отслеживание</b>\n🚌 {dir_label}\n\nШаг 2 из 3: выберите дату:"
                if mode == "w"
                else f"🔍 <b>Проверка мест</b>\n🚌 {dir_label}\n\nВыберите дату:"
            )
            await self._safe_edit(query, title, self._dates_keyboard(mode, dir_idx))
            return

        # --- Ввод даты вручную ---

        if data.startswith("dt_custom:"):
            parts = data.split(":")
            if len(parts) != 3 or parts[1] not in ("w", "c") or not parts[2].isdigit():
                await self._safe_answer(query, "Некорректные данные.")
                return
            mode, dir_idx = parts[1], int(parts[2])
            context.user_data["awaiting"] = {"kind": "date", "mode": mode, "dir_idx": dir_idx}
            await self._safe_answer(query)
            await self._safe_edit(
                query,
                f"✏️ <b>Введите дату поездки</b> для направления <b>{html.escape(format_direction(DIRECTIONS[dir_idx]))}</b>.\n\n"
                "Примеры: <code>20.12</code> или <code>20.12.2026</code>\n"
                "Для отмены нажмите кнопку ниже или отправьте /cancel.",
                InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Назад к датам", callback_data=f"dir:{mode}:{dir_idx}")]]
                ),
            )
            return

        # --- Выбор даты -> загрузить расписание ---

        if data.startswith("dt:"):
            parts = data.split(":")
            if len(parts) != 4 or parts[1] not in ("w", "c") or not parts[2].isdigit():
                await self._safe_answer(query, "Некорректные данные.")
                return
            mode, dir_idx, ymd = parts[1], int(parts[2]), parts[3]
            if not (0 <= dir_idx < len(DIRECTIONS)):
                await self._safe_answer(query, "Направление не найдено.")
                return
            try:
                trip_date = date(int(ymd[0:4]), int(ymd[4:6]), int(ymd[6:8]))
            except (ValueError, IndexError):
                await self._safe_answer(query, "Некорректная дата.")
                return

            await self._open_date_screen(
                query=query,
                user_id=user.id,
                context=context,
                mode=mode,
                dir_idx=dir_idx,
                trip_date=trip_date,
            )
            return

        # --- Переключение автоброни в черновике ---

        if data == "tog:ab":
            draft = context.user_data.get("draft")
            if not draft:
                await self._safe_answer(query, "Сессия выбора устарела, начните заново.", show_alert=True)
                return
            direction = DIRECTIONS[draft["dir_idx"]]
            profile = self._storage.get_profile(user.id)
            if not draft.get("auto_book") and not profile.is_ready_for(direction):
                await self._safe_answer(
                    query,
                    "Сначала укажите телефон и остановку посадки в разделе «⚡ Профиль автоброни» (/profile).",
                    show_alert=True,
                )
                return
            draft["auto_book"] = not bool(draft.get("auto_book", False))
            draft["seats_needed"] = profile.default_seats
            await self._safe_answer(query, "Автобронь включена ⚡" if draft["auto_book"] else "Автобронь выключена")
            await self._safe_edit(query, self._draft_text(draft), self._draft_keyboard(draft))
            return

        # --- Переключение конкретного рейса в черновике ---

        if data.startswith("tog:"):
            draft = context.user_data.get("draft")
            if not draft:
                await self._safe_answer(query, "Сессия выбора устарела, начните заново.", show_alert=True)
                return
            idx_str = data.split(":", 1)[1]
            if not idx_str.isdigit():
                await self._safe_answer(query)
                return
            idx = int(idx_str)
            trips: list[Trip] = draft["trips"]
            if not (0 <= idx < len(trips)):
                await self._safe_answer(query)
                return
            dep = trips[idx].departure
            selected: set[str] = draft["selected"]
            if dep in selected:
                selected.remove(dep)
            else:
                selected.add(dep)
            await self._safe_answer(query)
            await self._safe_edit(query, self._draft_text(draft), self._draft_keyboard(draft))
            return

        # --- Обновление расписания в черновике ---

        if data == "ref:draft":
            draft = context.user_data.get("draft")
            if not draft:
                await self._safe_answer(query, "Сессия выбора устарела, начните заново.", show_alert=True)
                return
            await self._open_date_screen(
                query=query,
                user_id=user.id,
                context=context,
                mode="w",
                dir_idx=draft["dir_idx"],
                trip_date=date.fromisoformat(draft["date"]),
                keep_selected=draft.get("selected"),
                keep_auto_book=bool(draft.get("auto_book", False)),
            )
            return

        # --- Меню выбора временного интервала ---

        if data == "range:menu":
            draft = context.user_data.get("draft")
            if not draft:
                await self._safe_answer(query, "Сессия выбора устарела, начните заново.", show_alert=True)
                return
            await self._safe_answer(query)
            direction = DIRECTIONS[draft["dir_idx"]]
            trip_date = date.fromisoformat(draft["date"])
            await self._safe_edit(
                query,
                f"🕐 <b>Выберите временной интервал отправления</b>\n\n"
                f"🚌 {html.escape(format_direction(direction))}\n"
                f"📅 {html.escape(format_date_full(trip_date))}",
                self._range_keyboard(),
            )
            return

        if data == "range:back":
            draft = context.user_data.get("draft")
            if not draft:
                await self._safe_answer(query, "Сессия выбора устарела.", show_alert=True)
                return
            await self._safe_answer(query)
            await self._safe_edit(query, self._draft_text(draft), self._draft_keyboard(draft))
            return

        if data == "range:custom":
            draft = context.user_data.get("draft")
            if not draft:
                await self._safe_answer(query, "Сессия выбора устарела.", show_alert=True)
                return
            context.user_data["awaiting"] = {"kind": "range"}
            await self._safe_answer(query)
            await self._safe_edit(
                query,
                "✏️ <b>Введите интервал времени отправления</b>\n\n"
                "Примеры: <code>07:00-14:00</code>, <code>15:00-21:30</code> или <code>8-13</code>.\n"
                "Для отмены нажмите кнопку ниже или отправьте /cancel.",
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="range:menu")]]),
            )
            return

        if data.startswith("range:preset:"):
            preset_key = data.split(":", 2)[2]
            preset = TIME_PRESETS.get(preset_key)
            draft = context.user_data.get("draft")
            if not preset or not draft:
                await self._safe_answer(query, "Сессия выбора устарела.", show_alert=True)
                return
            _, time_from, time_to = preset
            await self._safe_answer(query, "Создаю отслеживание...")
            await self._save_draft_watch(
                query=query,
                user_id=user.id,
                chat_id=query.message.chat_id,
                context=context,
                filter_mode="range",
                time_from=time_from,
                time_to=time_to,
            )
            return

        # --- Сохранение подписки ---

        if data in ("save:all", "save:sel"):
            draft = context.user_data.get("draft")
            if not draft:
                await self._safe_answer(query, "Сессия выбора устарела, начните заново.", show_alert=True)
                return
            if data == "save:sel":
                selected = sorted(draft.get("selected", set()))
                if not selected:
                    await self._safe_answer(query, "Сначала отметьте хотя бы один рейс.", show_alert=True)
                    return
                await self._safe_answer(query, "Создаю отслеживание...")
                await self._save_draft_watch(
                    query=query,
                    user_id=user.id,
                    chat_id=query.message.chat_id,
                    context=context,
                    filter_mode="times",
                    selected_times=selected,
                )
            else:
                await self._safe_answer(query, "Создаю отслеживание...")
                await self._save_draft_watch(
                    query=query,
                    user_id=user.id,
                    chat_id=query.message.chat_id,
                    context=context,
                    filter_mode="all",
                )
            return

        # --- Переключение автоброни у существующей подписки ---

        if data.startswith("ab:"):
            wid_str = data.split(":", 1)[1]
            if not wid_str.isdigit():
                await self._safe_answer(query)
                return
            watch = self._storage.get_watch(int(wid_str))
            if not watch or watch.user_id != user.id or not watch.active:
                await self._safe_answer(query, "Отслеживание не найдено.", show_alert=True)
                return
            new_state = not watch.auto_book
            if new_state:
                profile = self._storage.get_profile(user.id)
                if not profile.is_ready_for(watch.direction):
                    await self._safe_answer(
                        query,
                        "Сначала заполните телефон и остановку в «⚡ Профиль автоброни» (/profile).",
                        show_alert=True,
                    )
                    return
            self._storage.set_watch_auto_book(watch.id, new_state, user_id=user.id)
            await self._safe_answer(query, "Автобронь ВКЛ ⚡" if new_state else "Автобронь ВЫКЛ")
            text, kb = self._build_watches_list(user.id)
            await self._safe_edit(query, text, kb)
            return

        # --- Мгновенная проверка по существующей подписке ---

        if data.startswith("chk:"):
            wid_str = data.split(":", 1)[1]
            if not wid_str.isdigit():
                await self._safe_answer(query)
                return
            watch = self._storage.get_watch(int(wid_str))
            if not watch or watch.user_id != user.id:
                await self._safe_answer(query, "Отслеживание не найдено.", show_alert=True)
                return
            try:
                trips = await self._client.fetch_trips(watch.direction, watch.trip_date)
                self._storage.update_snapshot(watch.id, trips)
            except ScraperError as exc:
                await self._safe_answer(query, "Ошибка сайта")
                await query.message.reply_text(f"⚠️ Не удалось получить данные с сайта:\n{exc}")
                return

            matched = [t for t in trips if watch.matches_trip(t)]
            text = format_schedule_message(
                watch.direction,
                watch.trip_date,
                matched if watch.filter_mode != "all" else trips,
            )
            if watch.filter_mode != "all":
                text += "\n\n<i>Показаны рейсы по фильтру подписки.</i>"
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🌐 Забронировать на сайте", url=SITE_URL)],
                    [
                        InlineKeyboardButton("🔄 Обновить", callback_data=f"chk:{watch.id}"),
                        InlineKeyboardButton("🛑 Остановить", callback_data=f"del:{watch.id}"),
                    ],
                    [InlineKeyboardButton("📋 Мои отслеживания", callback_data="menu:list")],
                ]
            )
            edited = await self._safe_edit(query, text, kb)
            await self._safe_answer(query, "Обновлено ✓" if edited else "Изменений нет ✓")
            return

        # --- Удаление одной подписки ---

        if data.startswith("del:"):
            wid_str = data.split(":", 1)[1]
            if not wid_str.isdigit():
                await self._safe_answer(query)
                return
            removed = self._storage.deactivate_watch(int(wid_str), user_id=user.id)
            await self._safe_answer(query, "Отслеживание остановлено ✓" if removed else "Уже было остановлено.")
            text, kb = self._build_watches_list(user.id)
            await self._safe_edit(query, text, kb)
            return

        # --- Удаление всех подписок ---

        if data == "delall:ask":
            await self._safe_answer(query)
            await self._safe_edit(
                query,
                "🗑 <b>Удалить все активные отслеживания?</b>",
                InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("✅ Да, удалить все", callback_data="delall:yes"),
                            InlineKeyboardButton("⬅️ Отмена", callback_data="menu:list"),
                        ]
                    ]
                ),
            )
            return

        if data == "delall:yes":
            removed = self._storage.deactivate_all_user_watches(user.id)
            await self._safe_answer(query, f"Удалено отслеживаний: {removed}")
            text, kb = self._build_watches_list(user.id)
            await self._safe_edit(query, text, kb)
            return

        await self._safe_answer(query)

    # --- Текстовый ввод ---

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        message = update.effective_message
        user = update.effective_user
        assert message is not None and user is not None

        raw_text = (message.text or "").strip()
        awaiting = context.user_data.get("awaiting")

        # 1. Если ждём SMS-код подтверждения брони — принимаем его прямо из чата
        if not awaiting and self._booking_manager.has_pending(user.id):
            code = extract_sms_code(raw_text)
            if code:
                status, msg = await self._booking_manager.submit_sms_code(
                    code=code,
                    user_id=user.id,
                    source="telegram",
                    raw_text=raw_text,
                )
                if status == "retry":
                    await message.reply_text(msg, parse_mode=ParseMode.HTML)
                return
            await message.reply_text(
                "📩 Сейчас ожидается SMS-код подтверждения брони (4–6 цифр).\n"
                "Отправьте код цифрами или нажмите /cancel для отмены."
            )
            return

        if not awaiting:
            await message.reply_text(
                "Используйте кнопки меню ниже 👇",
                reply_markup=self._main_menu_keyboard(user.id),
            )
            return

        kind = awaiting.get("kind")

        if kind == "phone":
            normalized = normalize_belarus_phone(raw_text)
            if not normalized:
                await message.reply_text(
                    "❌ Неверный формат белорусского номера.\n"
                    "Поддерживаются коды операторов 25, 29, 33, 44.\n"
                    "Пример: <code>+375291234567</code> или <code>291234567</code>.",
                    parse_mode=ParseMode.HTML,
                )
                return
            context.user_data.pop("awaiting", None)
            profile = self._storage.set_profile_phone(user.id, normalized)
            await message.reply_text(
                f"✅ Телефон <b>+375{normalized}</b> сохранён!\n\n"
                + format_profile_summary(profile, self._settings),
                parse_mode=ParseMode.HTML,
                reply_markup=self._profile_keyboard(),
            )
            return

        if kind == "comment":
            context.user_data.pop("awaiting", None)
            new_comment = "" if raw_text == "-" else raw_text
            profile = self._storage.set_profile_comment(user.id, new_comment)
            await message.reply_text(
                "✅ Комментарий обновлён!\n\n" + format_profile_summary(profile, self._settings),
                parse_mode=ParseMode.HTML,
                reply_markup=self._profile_keyboard(),
            )
            return

        if kind == "date":
            today = today_minsk()
            parsed = parse_user_date(raw_text, today=today)
            if parsed is None:
                await message.reply_text(
                    "❌ Не удалось распознать дату.\n"
                    "Введите дату в формате <code>ДД.ММ</code> или <code>ДД.ММ.ГГГГ</code> "
                    "(например, <code>20.12</code> или <code>20.12.2026</code>).",
                    parse_mode=ParseMode.HTML,
                )
                return
            if parsed < today:
                await message.reply_text(
                    "❌ Эта дата уже в прошлом. Введите сегодняшнюю или будущую дату."
                )
                return
            if parsed > today + timedelta(days=60):
                await message.reply_text(
                    "❌ Слишком далёкая дата (максимум 60 дней вперёд). Введите более близкую дату."
                )
                return

            mode = awaiting["mode"]
            dir_idx = awaiting["dir_idx"]
            context.user_data.pop("awaiting", None)

            status_msg = await message.reply_text("⏳ Загружаю расписание с сайта...")
            await self._open_date_screen_message(
                message=status_msg,
                user_id=user.id,
                context=context,
                mode=mode,
                dir_idx=dir_idx,
                trip_date=parsed,
            )
            return

        if kind == "range":
            draft = context.user_data.get("draft")
            if not draft:
                context.user_data.pop("awaiting", None)
                await message.reply_text(
                    "Сессия выбора устарела. Начните заново через меню.",
                    reply_markup=self._main_menu_keyboard(user.id),
                )
                return
            parsed_range = parse_user_time_range(raw_text)
            if parsed_range is None:
                await message.reply_text(
                    "❌ Неверный формат интервала.\n"
                    "Введите время «от» и «до», например: <code>07:00-14:00</code> или <code>8-13</code>.",
                    parse_mode=ParseMode.HTML,
                )
                return
            time_from, time_to = parsed_range
            context.user_data.pop("awaiting", None)
            await self._save_draft_watch_message(
                message=message,
                user_id=user.id,
                chat_id=message.chat_id,
                context=context,
                filter_mode="range",
                time_from=time_from,
                time_to=time_to,
            )

    # --- Общая логика экранов ---

    def _quick_book_rows(
        self,
        *,
        user_id: int,
        dir_idx: int,
        trip_date: date,
        trips: list[Trip],
        watch_id: int = 0,
        limit: int = 12,
    ) -> list[list[InlineKeyboardButton]]:
        direction = DIRECTIONS[dir_idx]
        profile = self._storage.get_profile(user_id)
        if not profile.is_ready_for(direction):
            return []
        bookable = [t for t in trips if t.can_book][:limit]
        if not bookable:
            return []
        ymd = trip_date.strftime("%Y%m%d")
        buttons = [
            InlineKeyboardButton(
                f"⚡ Бронь {t.departure}",
                callback_data=f"qbook:{dir_idx}:{ymd}:{t.departure.replace(':', '')}:{watch_id}",
            )
            for t in bookable
        ]
        return [buttons[i : i + 2] for i in range(0, len(buttons), 2)]

    async def _open_date_screen(
        self,
        *,
        query,
        user_id: int,
        context: ContextTypes.DEFAULT_TYPE,
        mode: str,
        dir_idx: int,
        trip_date: date,
        keep_selected: set[str] | None = None,
        keep_auto_book: bool = False,
    ) -> None:
        direction = DIRECTIONS[dir_idx]
        try:
            trips = await self._client.fetch_trips(direction, trip_date)
        except ScraperError as exc:
            await self._safe_answer(query, "Ошибка загрузки с сайта")
            await self._safe_edit(
                query,
                f"⚠️ <b>Не удалось загрузить расписание с сайта</b>\n\n<code>{html.escape(str(exc))}</code>",
                InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🔄 Повторить",
                                callback_data=f"dt:{mode}:{dir_idx}:{trip_date.strftime('%Y%m%d')}",
                            )
                        ],
                        [InlineKeyboardButton("⬅️ Назад", callback_data=f"dir:{mode}:{dir_idx}")],
                    ]
                ),
            )
            return

        if mode == "c":
            text = format_schedule_message(direction, trip_date, trips)
            rows = self._quick_book_rows(
                user_id=user_id,
                dir_idx=dir_idx,
                trip_date=trip_date,
                trips=trips,
            )
            rows.extend(
                [
                    [
                        InlineKeyboardButton(
                            "🔔 Отслеживать эту дату",
                            callback_data=f"dt:w:{dir_idx}:{trip_date.strftime('%Y%m%d')}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "🔄 Обновить",
                            callback_data=f"dt:c:{dir_idx}:{trip_date.strftime('%Y%m%d')}",
                        ),
                        InlineKeyboardButton("🌐 Открыть сайт", url=SITE_URL),
                    ],
                    [
                        InlineKeyboardButton("⬅️ Другая дата", callback_data=f"dir:c:{dir_idx}"),
                        InlineKeyboardButton("🏠 Меню", callback_data="menu:home"),
                    ],
                ]
            )
            kb = InlineKeyboardMarkup(rows)
            edited = await self._safe_edit(query, text, kb)
            await self._safe_answer(query, "Обновлено ✓" if edited else "Изменений нет ✓")
            return

        profile = self._storage.get_profile(user_id)
        available_deps = {t.departure for t in trips}
        selected = {d for d in (keep_selected or set()) if d in available_deps}
        draft = {
            "dir_idx": dir_idx,
            "date": trip_date.isoformat(),
            "trips": trips,
            "selected": selected,
            "auto_book": keep_auto_book and profile.is_ready_for(direction),
            "seats_needed": profile.default_seats,
        }
        context.user_data["draft"] = draft
        edited = await self._safe_edit(query, self._draft_text(draft), self._draft_keyboard(draft))
        await self._safe_answer(query, None if edited else "Изменений нет ✓")

    async def _open_date_screen_message(
        self,
        *,
        message,
        user_id: int,
        context: ContextTypes.DEFAULT_TYPE,
        mode: str,
        dir_idx: int,
        trip_date: date,
    ) -> None:
        direction = DIRECTIONS[dir_idx]
        try:
            trips = await self._client.fetch_trips(direction, trip_date)
        except ScraperError as exc:
            await message.edit_text(
                f"⚠️ <b>Не удалось загрузить расписание с сайта</b>\n\n<code>{html.escape(str(exc))}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Назад", callback_data=f"dir:{mode}:{dir_idx}")]]
                ),
            )
            return

        if mode == "c":
            text = format_schedule_message(direction, trip_date, trips)
            rows = self._quick_book_rows(
                user_id=user_id,
                dir_idx=dir_idx,
                trip_date=trip_date,
                trips=trips,
            )
            rows.extend(
                [
                    [
                        InlineKeyboardButton(
                            "🔔 Отслеживать эту дату",
                            callback_data=f"dt:w:{dir_idx}:{trip_date.strftime('%Y%m%d')}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "🔄 Обновить",
                            callback_data=f"dt:c:{dir_idx}:{trip_date.strftime('%Y%m%d')}",
                        ),
                        InlineKeyboardButton("🌐 Открыть сайт", url=SITE_URL),
                    ],
                    [
                        InlineKeyboardButton("⬅️ Другая дата", callback_data=f"dir:c:{dir_idx}"),
                        InlineKeyboardButton("🏠 Меню", callback_data="menu:home"),
                    ],
                ]
            )
            kb = InlineKeyboardMarkup(rows)
            await message.edit_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return

        profile = self._storage.get_profile(user_id)
        draft = {
            "dir_idx": dir_idx,
            "date": trip_date.isoformat(),
            "trips": trips,
            "selected": set(),
            "auto_book": False,
            "seats_needed": profile.default_seats,
        }
        context.user_data["draft"] = draft
        await message.edit_text(
            self._draft_text(draft),
            parse_mode=ParseMode.HTML,
            reply_markup=self._draft_keyboard(draft),
            disable_web_page_preview=True,
        )

    def _create_watch_from_draft(
        self,
        *,
        user_id: int,
        chat_id: int,
        draft: dict[str, Any],
        filter_mode: str,
        selected_times: list[str] = (),
        time_from: str | None = None,
        time_to: str | None = None,
    ) -> tuple[Watch, list[Trip]]:
        direction = DIRECTIONS[draft["dir_idx"]]
        trip_date = date.fromisoformat(draft["date"])
        initial_trips: list[Trip] = draft.get("trips", [])
        watch = self._storage.create_watch(
            chat_id=chat_id,
            user_id=user_id,
            direction=direction,
            trip_date=trip_date,
            filter_mode=filter_mode,
            selected_times=list(selected_times),
            time_from=time_from,
            time_to=time_to,
            initial_trips=initial_trips,
            auto_book=bool(draft.get("auto_book", False)),
            seats_needed=int(draft.get("seats_needed", 1)),
        )
        matching_bookable = [t for t in initial_trips if watch.matches_trip(t) and t.can_book]
        return watch, matching_bookable

    def _watch_created_payload(
        self,
        watch: Watch,
        matching_bookable: list[Trip],
    ) -> tuple[str, InlineKeyboardMarkup]:
        lines = [
            "✅ <b>Отслеживание запущено!</b>",
            "",
            format_watch_summary(watch),
            "",
            f"⏱ Проверка каждые <b>{self._settings.check_interval_seconds} сек.</b>",
        ]
        if watch.auto_book:
            lines.append(
                "⚡ При появлении мест бот <b>автоматически</b> отправит заявку и подтвердит её по SMS-коду."
            )
        else:
            lines.append("Пришлю уведомление, как только появятся новые места или откроются рейсы.")

        if matching_bookable:
            lines.extend(
                [
                    "",
                    "💡 <b>Прямо сейчас уже есть свободные места:</b>",
                    format_trips_list(matching_bookable, highlight_only_bookable=True),
                ]
            )

        rows: list[list[InlineKeyboardButton]] = []
        if matching_bookable and watch.direction in DIRECTIONS:
            rows.extend(
                self._quick_book_rows(
                    user_id=watch.user_id,
                    dir_idx=DIRECTIONS.index(watch.direction),
                    trip_date=watch.trip_date,
                    trips=matching_bookable,
                    watch_id=watch.id,
                    limit=6,
                )
            )
        if matching_bookable:
            rows.append([InlineKeyboardButton("🌐 Забронировать на сайте", url=SITE_URL)])
        rows.append(
            [
                InlineKeyboardButton("📋 Мои отслеживания", callback_data="menu:list"),
                InlineKeyboardButton("🛑 Остановить", callback_data=f"del:{watch.id}"),
            ]
        )
        rows.append([InlineKeyboardButton("🏠 Главное меню", callback_data="menu:home")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def _save_draft_watch(
        self,
        *,
        query,
        user_id: int,
        chat_id: int,
        context: ContextTypes.DEFAULT_TYPE,
        filter_mode: str,
        selected_times: list[str] = (),
        time_from: str | None = None,
        time_to: str | None = None,
    ) -> None:
        if not self._can_add_watch(user_id):
            await self._safe_edit(
                query,
                f"⚠️ Достигнут лимит активных отслеживаний ({self._settings.max_watches_per_user}).",
                self._main_menu_keyboard(user_id),
            )
            return
        draft = context.user_data.pop("draft")
        watch, matching_bookable = self._create_watch_from_draft(
            user_id=user_id,
            chat_id=chat_id,
            draft=draft,
            filter_mode=filter_mode,
            selected_times=selected_times,
            time_from=time_from,
            time_to=time_to,
        )
        text, kb = self._watch_created_payload(watch, matching_bookable)
        await self._safe_edit(query, text, kb)

    async def _save_draft_watch_message(
        self,
        *,
        message,
        user_id: int,
        chat_id: int,
        context: ContextTypes.DEFAULT_TYPE,
        filter_mode: str,
        selected_times: list[str] = (),
        time_from: str | None = None,
        time_to: str | None = None,
    ) -> None:
        if not self._can_add_watch(user_id):
            await message.reply_text(
                f"⚠️ Достигнут лимит активных отслеживаний ({self._settings.max_watches_per_user}).",
                reply_markup=self._main_menu_keyboard(user_id),
            )
            return
        draft = context.user_data.pop("draft")
        watch, matching_bookable = self._create_watch_from_draft(
            user_id=user_id,
            chat_id=chat_id,
            draft=draft,
            filter_mode=filter_mode,
            selected_times=selected_times,
            time_from=time_from,
            time_to=time_to,
        )
        text, kb = self._watch_created_payload(watch, matching_bookable)
        await message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
