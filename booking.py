from __future__ import annotations

import asyncio
import html
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from urllib.parse import urljoin

import httpx
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import TelegramError

from config import DEFAULT_BOARDING_STOPS, DEFAULT_DROPOFF_STOPS, MINSK_TZ, SITE_URL
from formatting import format_date_full, format_direction
from scraper import Trip, parse_schedule_html
from storage import BookingProfile, WatchStorage

logger = logging.getLogger(__name__)

# Формат белорусских мобильных номеров на сайте: 9 цифр без +375
PHONE_BY_RE = re.compile(r"^(?:25|29|33|44)\d{7}$")

_FORM_RE = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.IGNORECASE | re.DOTALL)
_FORM_OPEN_RE = re.compile(r"<form\b([^>]*)>", re.IGNORECASE | re.DOTALL)
_ATTR_RE = re.compile(
    r"([a-zA-Z_:][\w:.-]*)\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([^\s>]+))",
    re.DOTALL,
)
_SELECT_RE = re.compile(
    r"<select\b([^>]*)>(.*?)</select>",
    re.IGNORECASE | re.DOTALL,
)
_OPTION_RE = re.compile(
    r"<option\b[^>]*value=['\"]([^'\"]*)['\"][^>]*>(.*?)</option>",
    re.IGNORECASE | re.DOTALL,
)
_INPUT_RE = re.compile(r"<input\b([^>]*)/?>", re.IGNORECASE | re.DOTALL)
_BUTTON_RE = re.compile(r"<button\b([^>]*)>(.*?)</button>", re.IGNORECASE | re.DOTALL)
_REFRESH_RE = re.compile(r"<div\s+id=['\"]refresh['\"][^>]*>(.*)", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")

# Извлечение кода подтверждения из SMS
_CODE_KEYWORD_RE = re.compile(
    r"(?:код|code|парол[ья]|подтвержд\w*|pin|sms|смс|брон\w*)\D{0,20}(\d{4,6})\b",
    re.IGNORECASE,
)
_CODE_BEFORE_KEYWORD_RE = re.compile(
    r"\b(\d{4,6})\b\D{0,20}(?:код|code|подтвержд\w*|парол[ья])",
    re.IGNORECASE,
)
_DATE_OR_TIME_OR_PHONE_RE = re.compile(
    r"(?:\+?375[\s\-()]*\d{2}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}"
    r"|\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b"
    r"|\b\d{4}[./-]\d{1,2}[./-]\d{1,2}\b"
    r"|\b\d{1,2}:\d{2}\b)"
)
_ANY_CODE_RE = re.compile(r"\b(\d{4,6})\b")

_ERROR_KEYWORDS = (
    "неверн",
    "ошибк",
    "нет мест",
    "мест нет",
    "забронирован",
    "превышен",
    "истек",
    "не найден",
    "попробуйте еще",
    "попробуйте ещё",
    "уже есть заказ",
    "уже оформлен",
)

_SMS_PROMPT_KEYWORDS = (
    "введите код",
    "код из смс",
    "код из sms",
    "смс-код",
    "sms-код",
    "подтвердите заказ",
)

_SUCCESS_KEYWORDS = (
    "успешно",
    "заказ принят",
    "бронь принята",
    "заказ подтвержден",
    "заказ подтверждён",
    "бронь подтверждена",
    "заказ оформлен",
    "забронировано",
    "спасибо за заказ",
)


class BookingError(Exception):
    """Ошибка на одном из шагов бронирования."""


def normalize_belarus_phone(raw: str) -> str | None:
    """Нормализует ввод телефона (+375291234567, 80291234567, 291234567) в 9 цифр для сайта."""
    digits = re.sub(r"\D+", "", raw)
    if digits.startswith("375") and len(digits) == 12:
        digits = digits[3:]
    elif digits.startswith("80") and len(digits) == 11:
        digits = digits[2:]
    if PHONE_BY_RE.match(digits):
        return digits
    return None


def extract_sms_code(text: str) -> str | None:
    """Извлекает 4–6-значный SMS-код подтверждения, игнорируя даты, время и телефоны."""
    cleaned = text.strip()
    if not cleaned:
        return None

    # Если пользователь ввёл голый код в чат
    if re.fullmatch(r"\d{4,6}", cleaned):
        return cleaned

    scrubbed = _DATE_OR_TIME_OR_PHONE_RE.sub(" ", cleaned)

    m_kw = _CODE_KEYWORD_RE.search(scrubbed)
    if m_kw:
        return m_kw.group(1)

    m_before = _CODE_BEFORE_KEYWORD_RE.search(scrubbed)
    if m_before:
        return m_before.group(1)

    candidates = _ANY_CODE_RE.findall(scrubbed)
    if not candidates:
        return None
    # Исключаем годы вида 2026, если есть другие кандидаты
    non_years = [c for c in candidates if not (len(c) == 4 and c.startswith("20"))]
    return non_years[0] if non_years else candidates[0]


def _parse_attrs(attr_str: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in _ATTR_RE.finditer(attr_str):
        key = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))
        attrs[key] = html.unescape(val or "")
    return attrs


def _clean_visible_text(page_html: str) -> str:
    m = _REFRESH_RE.search(page_html)
    chunk = m.group(1) if m else page_html
    # Обрезаем футер/скрипты
    for marker in ("<footer", "<section data-bs-version=\"5.1\" class=\"footer", "<script"):
        idx = chunk.lower().find(marker)
        if idx != -1:
            chunk = chunk[:idx]
    text = _TAG_RE.sub(" ", chunk)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


@dataclass(frozen=True)
class Step2FormInfo:
    action_url: str
    boarding_stops: list[str]
    dropoff_stops: list[str]
    has_dropoff: bool
    amounts: list[str]


@dataclass(frozen=True)
class SmsFormInfo:
    action_url: str
    code_field_name: str
    hidden_fields: dict[str, str]
    submit_field: tuple[str, str] | None


def parse_step2_form(page_html: str, page_url: str) -> Step2FormInfo:
    m_refresh = _REFRESH_RE.search(page_html)
    scope = m_refresh.group(1) if m_refresh else page_html

    form_match = _FORM_RE.search(scope)
    if not form_match:
        raise BookingError("Форма оформления заказа (step=2) не найдена — возможно, места уже разобрали.")

    form_attrs = _parse_attrs(form_match.group(1))
    form_body = form_match.group(2)
    action_url = urljoin(page_url, form_attrs.get("action") or page_url)

    boarding_stops: list[str] = []
    dropoff_stops: list[str] = []
    amounts: list[str] = []
    has_dropoff = False

    for sel_match in _SELECT_RE.finditer(form_body):
        sel_attrs = _parse_attrs(sel_match.group(1))
        name = sel_attrs.get("name", "")
        opts = [
            html.unescape(opt_m.group(1)).strip()
            for opt_m in _OPTION_RE.finditer(sel_match.group(2))
            if html.unescape(opt_m.group(1)).strip()
        ]
        if name == "stop_s":
            boarding_stops = opts
        elif name == "stop_s2":
            has_dropoff = True
            dropoff_stops = opts
        elif name == "amount":
            amounts = opts

    return Step2FormInfo(
        action_url=action_url,
        boarding_stops=boarding_stops,
        dropoff_stops=dropoff_stops,
        has_dropoff=has_dropoff,
        amounts=amounts,
    )


def _iter_forms(scope: str) -> list[tuple[str, str]]:
    """Извлекает пары (form_attrs, form_body), даже если на сайте забыли закрыть </form>."""
    forms: list[tuple[str, str]] = []
    matches = list(_FORM_OPEN_RE.finditer(scope))
    for idx, match in enumerate(matches):
        attrs_str = match.group(1)
        body_start = match.end()
        body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(scope)
        chunk = scope[body_start:body_end]
        close_idx = chunk.lower().find("</form>")
        if close_idx != -1:
            chunk = chunk[:close_idx]
        else:
            for marker in ("<footer", "<section data-bs-version=\"5.1\" class=\"footer", "<script"):
                m_idx = chunk.lower().find(marker)
                if m_idx != -1:
                    chunk = chunk[:m_idx]
        forms.append((attrs_str, chunk))
    return forms


def parse_sms_confirmation_form(page_html: str, page_url: str) -> SmsFormInfo | None:
    """Динамически разбирает форму ввода SMS-кода на странице order.php?step=3."""
    m_refresh = _REFRESH_RE.search(page_html)
    scope = m_refresh.group(1) if m_refresh else page_html

    for attrs_str, form_body in _iter_forms(scope):
        form_attrs = _parse_attrs(attrs_str)
        action_raw = form_attrs.get("action", "")
        action_url = urljoin(page_url, action_raw) if action_raw else page_url

        hidden_fields: dict[str, str] = {}
        text_candidates: list[tuple[int, str]] = []
        submit_field: tuple[str, str] | None = None

        for inp_match in _INPUT_RE.finditer(form_body):
            attrs = _parse_attrs(inp_match.group(1))
            inp_type = attrs.get("type", "text").lower()
            name = attrs.get("name", "").strip()
            val = attrs.get("value", "")

            if not name:
                continue

            if inp_type == "hidden":
                hidden_fields[name] = val
            elif inp_type == "submit":
                if submit_field is None:
                    submit_field = (name, val)
            elif inp_type in ("text", "number", "tel", "password", ""):
                lower = name.lower()
                priority = 10
                if any(k in lower for k in ("code", "kod", "sms", "pin", "confirm", "pass", "verif")):
                    priority = 1
                elif lower in ("deriction", "way_date", "phone"):
                    priority = 50
                text_candidates.append((priority, name))

        if submit_field is None:
            for btn_match in _BUTTON_RE.finditer(form_body):
                b_attrs = _parse_attrs(btn_match.group(1))
                b_name = b_attrs.get("name", "").strip()
                if b_name:
                    submit_field = (b_name, b_attrs.get("value", ""))
                    break

        if text_candidates:
            text_candidates.sort(key=lambda item: item[0])
            best_priority, best_name = text_candidates[0]
            if best_priority < 50:
                return SmsFormInfo(
                    action_url=action_url,
                    code_field_name=best_name,
                    hidden_fields=hidden_fields,
                    submit_field=submit_field,
                )

    return None


@dataclass
class PendingBooking:
    booking_id: int
    user_id: int
    chat_id: int
    watch_id: int | None
    direction: str
    trip_date: date
    trip: Trip
    stop_s: str
    stop_s2: str
    seats: int
    phone: str
    client: httpx.AsyncClient
    step3_url: str
    sms_form: SmsFormInfo
    created_at: datetime
    expires_at: datetime
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    timeout_task: asyncio.Task[None] | None = None
    attempts: int = 0


class BookingManager:
    """Управляет процессом автобронирования и ожиданием SMS-кода подтверждения."""

    def __init__(
        self,
        *,
        bot: Bot,
        storage: WatchStorage,
        request_timeout_seconds: int = 15,
        sms_wait_timeout_seconds: int = 180,
    ) -> None:
        self._bot = bot
        self._storage = storage
        self._req_timeout = httpx.Timeout(
            request_timeout_seconds,
            connect=min(10, request_timeout_seconds),
        )
        self._sms_timeout = sms_wait_timeout_seconds
        self._pending_by_user: dict[int, PendingBooking] = {}
        self._in_progress_watches: set[int] = set()
        self._seq = 0
        # Режим тестирования SMS-вебхука: user_id -> (chat_id, expires_at)
        self._sms_test_listeners: dict[int, tuple[int, datetime]] = {}

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self._req_timeout,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            },
        )

    def has_pending(self, user_id: int) -> bool:
        return user_id in self._pending_by_user

    def get_pending(self, user_id: int) -> PendingBooking | None:
        return self._pending_by_user.get(user_id)

    def is_watch_busy(self, watch_id: int) -> bool:
        return watch_id in self._in_progress_watches

    def enable_sms_test(self, user_id: int, chat_id: int, duration_seconds: int = 180) -> None:
        self._sms_test_listeners[user_id] = (
            chat_id,
            datetime.now(MINSK_TZ) + timedelta(seconds=duration_seconds),
        )

    async def close_all(self) -> None:
        for user_id in list(self._pending_by_user.keys()):
            await self.cancel_pending(user_id, notify=False)

    async def fetch_stops_for_direction(self, direction: str) -> tuple[list[str], list[str]]:
        """Пробует получить актуальный список остановок прямо с сайта, иначе возвращает резервный."""
        today = datetime.now(MINSK_TZ).date()
        async with self._new_client() as client:
            for offset in range(5):
                check_date = today + timedelta(days=offset)
                try:
                    r1 = await client.post(
                        SITE_URL,
                        data={
                            "deriction": direction,
                            "way_date": check_date.strftime("%d-%m-%Y"),
                        },
                    )
                    r1.raise_for_status()
                    trips = parse_schedule_html(r1.text)
                    target = next((t for t in trips if t.can_book and t.trip_id), None)
                    if not target:
                        continue
                    step2_url = f"{SITE_URL}order.php?step=2&id={target.trip_id}"
                    r2 = await client.get(step2_url, headers={"Referer": SITE_URL})
                    r2.raise_for_status()
                    info = parse_step2_form(r2.text, str(r2.url))
                    if info.boarding_stops:
                        return info.boarding_stops, info.dropoff_stops
                except Exception as exc:
                    logger.debug("Не удалось загрузить остановки (%s %s): %s", direction, check_date, exc)

        return (
            list(DEFAULT_BOARDING_STOPS.get(direction, ())),
            list(DEFAULT_DROPOFF_STOPS.get(direction, ())),
        )

    async def start_booking(
        self,
        *,
        user_id: int,
        chat_id: int,
        direction: str,
        trip_date: date,
        trip: Trip,
        seats: int | None = None,
        watch_id: int | None = None,
        profile: BookingProfile | None = None,
        triggered_by_auto: bool = False,
    ) -> tuple[bool, str]:
        """Открывает сессию бронирования, заполняет step=2 и отправляет запрос на SMS-код (step=3)."""
        if user_id in self._pending_by_user:
            return False, "У вас уже идёт оформление другой брони (ожидается SMS-код)."

        prof = profile or self._storage.get_profile(user_id)
        stop_s = prof.get_stop_s(direction)
        if not prof.phone or not stop_s:
            return (
                False,
                "Профиль бронирования не заполнен: укажите телефон и остановку посадки в разделе «⚡ Профиль автоброни».",
            )

        if watch_id is not None:
            self._in_progress_watches.add(watch_id)

        seats_count = max(1, min(3, int(seats or prof.default_seats)))
        stop_s2 = prof.get_stop_s2(direction)
        client = self._new_client()

        try:
            # Шаг 1: получаем свежую сессию PHPSESSID и актуальный trip_id
            r1 = await client.post(
                SITE_URL,
                data={
                    "deriction": direction,
                    "way_date": trip_date.strftime("%d-%m-%Y"),
                },
            )
            r1.raise_for_status()
            live_trips = parse_schedule_html(r1.text)
            live_trip = next(
                (t for t in live_trips if t.key == trip.key and t.can_book and t.trip_id),
                None,
            )
            if live_trip is None:
                live_trip = next(
                    (t for t in live_trips if t.departure == trip.departure and t.can_book and t.trip_id),
                    None,
                )
            if live_trip is None or not live_trip.trip_id:
                raise BookingError(
                    f"Рейс {trip.departure} уже стал недоступен для бронирования — места успели разобрать."
                )

            # Шаг 2: открываем форму order.php?step=2&id=...
            step2_url = f"{SITE_URL}order.php?step=2&id={live_trip.trip_id}"
            r2 = await client.get(step2_url, headers={"Referer": SITE_URL})
            r2.raise_for_status()
            step2_info = parse_step2_form(r2.text, str(r2.url))

            # Сопоставляем остановку (точное совпадение или без учёта регистра)
            matched_stop_s = next(
                (s for s in step2_info.boarding_stops if s == stop_s),
                None,
            ) or next(
                (s for s in step2_info.boarding_stops if s.lower() == stop_s.lower()),
                None,
            )
            if not matched_stop_s:
                raise BookingError(
                    f"Остановка «{stop_s}» не найдена в списке на сайте. Обновите её в профиле автоброни."
                )

            if step2_info.amounts and str(seats_count) not in step2_info.amounts:
                raise BookingError(
                    f"На рейсе {live_trip.departure} сейчас доступно меньше {seats_count} мест "
                    f"(варианты на сайте: {', '.join(step2_info.amounts)})."
                )

            payload: dict[str, str] = {
                "stop_s": matched_stop_s,
                "amount": str(seats_count),
                "phone": prof.phone,
                "agreement": "on",
                "coment": prof.comment,
            }
            if step2_info.has_dropoff:
                matched_stop_s2 = next(
                    (s for s in step2_info.dropoff_stops if s.lower() == stop_s2.lower()),
                    "",
                ) if stop_s2 else ""
                payload["stop_s2"] = matched_stop_s2

            # Шаг 3: отправляем анкету -> сайт отправляет SMS и показывает форму ввода кода
            r3 = await client.post(
                step2_info.action_url,
                data=payload,
                headers={"Referer": str(r2.url)},
            )
            r3.raise_for_status()
            step3_url = str(r3.url)
            step3_html = r3.text
            visible = _clean_visible_text(step3_html)
            visible_low = visible.lower()

            sms_form = parse_sms_confirmation_form(step3_html, step3_url)
            if sms_form is None:
                await client.aclose()
                if watch_id is not None:
                    self._in_progress_watches.discard(watch_id)

                is_sms_prompt = any(k in visible_low for k in _SMS_PROMPT_KEYWORDS)
                if (
                    not is_sms_prompt
                    and any(k in visible_low for k in _SUCCESS_KEYWORDS)
                    and not any(k in visible_low for k in _ERROR_KEYWORDS)
                ):
                    if watch_id is not None:
                        self._storage.deactivate_watch(watch_id)
                    msg = (
                        f"✅ <b>Бронь оформлена без SMS-подтверждения!</b>\n\n"
                        f"🚌 <b>{html.escape(format_direction(direction))}</b>\n"
                        f"📅 <b>{html.escape(format_date_full(trip_date))}</b>\n"
                        f"🕐 Рейс: <b>{live_trip.departure} → {live_trip.arrival}</b>\n"
                        f"🚏 Посадка: {html.escape(matched_stop_s)}\n"
                        f"💺 Мест: <b>{seats_count}</b>\n\n"
                        f"Ответ сайта: <i>{html.escape(visible[:300])}</i>"
                    )
                    if triggered_by_auto:
                        await self._send_safe(chat_id, msg)
                    return True, msg

                m_ref = _REFRESH_RE.search(step3_html)
                raw_snippet = (m_ref.group(1) if m_ref else step3_html)[:2000]
                logger.warning(
                    "order.php?step=3 не удалось разобрать форму SMS-кода. URL=%s\nRAW_REFRESH=%s",
                    step3_url,
                    raw_snippet,
                )
                raise BookingError(
                    f"Сайт запросил SMS-код, но не удалось разобрать форму. "
                    f"Ответ сайта: «{visible[:250] or 'пустой ответ'}» "
                    f"(сырой HTML записан в консоль NobleHost)."
                )

            # Создаём ожидающую бронь
            self._seq += 1
            now = datetime.now(MINSK_TZ)
            pending = PendingBooking(
                booking_id=self._seq,
                user_id=user_id,
                chat_id=chat_id,
                watch_id=watch_id,
                direction=direction,
                trip_date=trip_date,
                trip=live_trip,
                stop_s=matched_stop_s,
                stop_s2=payload.get("stop_s2", ""),
                seats=seats_count,
                phone=prof.phone,
                client=client,
                step3_url=step3_url,
                sms_form=sms_form,
                created_at=now,
                expires_at=now + timedelta(seconds=self._sms_timeout),
            )
            pending.timeout_task = asyncio.create_task(
                self._watch_timeout(user_id, pending.booking_id),
                name=f"booking-timeout-{pending.booking_id}",
            )
            self._pending_by_user[user_id] = pending

            logger.info(
                "Заявка #%d отправлена (user=%d, %s %s %s, поле кода=%s -> %s).",
                pending.booking_id,
                user_id,
                direction,
                trip_date,
                live_trip.departure,
                sms_form.code_field_name,
                sms_form.action_url,
            )

            prefix = "⚡ <b>Найдены места — запущена автобронь!</b>" if triggered_by_auto else "⚡ <b>Заявка отправлена!</b>"
            msg = (
                f"{prefix}\n\n"
                f"🚌 <b>{html.escape(format_direction(direction))}</b>\n"
                f"📅 <b>{html.escape(format_date_full(trip_date))}</b>\n"
                f"🕐 Рейс: <b>{live_trip.departure} → {live_trip.arrival}</b>\n"
                f"🚏 Посадка: {html.escape(matched_stop_s)}\n"
                f"💺 Мест: <b>{seats_count}</b> · 📱 +375{prof.phone}\n\n"
                f"📩 <b>Ожидаю SMS-код ({self._sms_timeout} сек.)</b>\n"
                "Если настроена пересылка с Android — бот подтвердит бронь сам.\n"
                "Также вы можете просто отправить код цифрами прямо сюда в чат."
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Отменить бронирование", callback_data="book:cancel")]]
            )
            if triggered_by_auto:
                await self._send_safe(chat_id, msg, reply_markup=kb)
            return True, msg

        except BookingError as exc:
            await client.aclose()
            if watch_id is not None:
                self._in_progress_watches.discard(watch_id)
            logger.warning("Ошибка бронирования (user=%d): %s", user_id, exc)
            return False, f"⚠️ Не удалось начать бронирование:\n{exc}"
        except httpx.HTTPError as exc:
            await client.aclose()
            if watch_id is not None:
                self._in_progress_watches.discard(watch_id)
            logger.warning("Сетевая ошибка бронирования (user=%d): %s", user_id, exc)
            return False, f"⚠️ Сетевая ошибка при обращении к сайту:\n{exc}"

    async def submit_sms_code(
        self,
        *,
        code: str,
        user_id: int | None = None,
        source: str = "telegram",
        raw_text: str = "",
        sender: str = "",
    ) -> tuple[str, str]:
        """Подтверждает ожидающую бронь SMS-кодом (из webhook Android или из чата Telegram).

        Возвращает (status, message):
          status in ("confirmed", "retry", "failed", "no_pending", "test_ok")
        """
        # Проверяем, не включён ли тестовый режим приёма SMS (для настройки MacroDroid)
        if source == "webhook" and not self._pending_by_user:
            notified_test = await self._handle_test_sms(code=code, raw_text=raw_text, sender=sender)
            if notified_test:
                return "test_ok", f"Тестовое SMS принято (код: {code})"

        pending: PendingBooking | None = None
        if user_id is not None:
            pending = self._pending_by_user.get(user_id)
        elif len(self._pending_by_user) == 1:
            pending = next(iter(self._pending_by_user.values()))
        elif len(self._pending_by_user) > 1:
            # Выбираем самую свежую ожидающую бронь
            pending = max(self._pending_by_user.values(), key=lambda p: p.created_at)

        if pending is None:
            return "no_pending", "Нет активного бронирования, ожидающего SMS-код."

        async with pending.lock:
            # Повторно проверяем, что бронь ещё активна
            if self._pending_by_user.get(pending.user_id) is not pending:
                return "no_pending", "Бронирование уже завершено."

            pending.attempts += 1
            form = pending.sms_form
            payload = dict(form.hidden_fields)
            payload[form.code_field_name] = code
            if form.submit_field is not None:
                payload[form.submit_field[0]] = form.submit_field[1]

            try:
                resp = await pending.client.post(
                    form.action_url,
                    data=payload,
                    headers={"Referer": pending.step3_url},
                )
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                logger.error("Ошибка отправки SMS-кода (#%d): %s", pending.booking_id, exc)
                err_msg = f"⚠️ Ошибка сети при отправке SMS-кода: {exc}. Попробуйте ввести код ещё раз."
                if source == "webhook":
                    await self._send_safe(pending.chat_id, err_msg)
                return "retry", err_msg

            resp_html = resp.text
            resp_url = str(resp.url)
            visible = _clean_visible_text(resp_html)
            visible_low = visible.lower()

            # Если на странице снова есть форма ввода SMS-кода (неверный код)
            retry_form = parse_sms_confirmation_form(resp_html, resp_url)
            if retry_form is not None and (
                "неверн" in visible_low
                or "ошибк" in visible_low
                or "повтор" in visible_low
                or pending.attempts < 3
            ):
                pending.sms_form = retry_form
                pending.step3_url = resp_url
                retry_msg = (
                    f"❌ Код <code>{html.escape(code)}</code> не подошёл "
                    f"(попытка {pending.attempts}).\n"
                    f"Ответ сайта: <i>{html.escape(visible[:200])}</i>\n"
                    "Отправьте правильный код в чат или дождитесь нового SMS."
                )
                if source == "webhook":
                    await self._send_safe(pending.chat_id, retry_msg)
                return "retry", retry_msg

            # Финал: закрываем сессию и снимаем ожидание
            await self._cleanup_pending(pending.user_id)

            is_error = any(k in visible_low for k in _ERROR_KEYWORDS) and not any(
                k in visible_low for k in _SUCCESS_KEYWORDS
            )
            if is_error:
                fail_msg = (
                    f"❌ <b>Не удалось подтвердить бронь</b>\n\n"
                    f"🚌 {html.escape(format_direction(pending.direction))} · "
                    f"📅 {html.escape(format_date_full(pending.trip_date))} · "
                    f"🕐 {pending.trip.departure}\n"
                    f"Ответ сайта: <i>{html.escape(visible[:300])}</i>"
                )
                await self._send_safe(
                    pending.chat_id,
                    fail_msg,
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("🌐 Открыть сайт", url=SITE_URL)]]
                    ),
                )
                return "failed", fail_msg

            # Успешное бронирование — отключаем подписку, чтобы гарантированно не забронировать дважды!
            if pending.watch_id is not None:
                self._storage.deactivate_watch(pending.watch_id)

            via = "автоматически по SMS с Android" if source == "webhook" else "по коду из чата"
            ok_msg = (
                f"🎉 <b>Место успешно забронировано ({via})!</b>\n\n"
                f"🚌 <b>{html.escape(format_direction(pending.direction))}</b>\n"
                f"📅 <b>{html.escape(format_date_full(pending.trip_date))}</b>\n"
                f"🕐 Рейс: <b>{pending.trip.departure} → {pending.trip.arrival}</b>\n"
                f"🚏 Посадка: {html.escape(pending.stop_s)}\n"
                f"💺 Мест: <b>{pending.seats}</b> · 📱 +375{pending.phone}\n"
                f"🔑 Код: <code>{html.escape(code)}</code>\n\n"
                f"Ответ сайта: <i>{html.escape(visible[:300] or 'Заказ подтверждён')}</i>"
            )
            if pending.watch_id is not None:
                ok_msg += "\n\n<i>Отслеживание автоматически остановлено, чтобы избежать повторной брони.</i>"

            await self._send_safe(pending.chat_id, ok_msg)
            logger.info(
                "Бронь #%d подтверждена (%s, user=%d, %s %s %s).",
                pending.booking_id,
                source,
                pending.user_id,
                pending.direction,
                pending.trip_date,
                pending.trip.departure,
            )
            return "confirmed", ok_msg

    async def cancel_pending(self, user_id: int, *, notify: bool = True) -> bool:
        pending = self._pending_by_user.get(user_id)
        if pending is None:
            return False
        chat_id = pending.chat_id
        await self._cleanup_pending(user_id)
        if notify:
            await self._send_safe(chat_id, "🛑 Ожидание SMS-кода отменено, бронирование прервано.")
        return True

    async def _cleanup_pending(self, user_id: int) -> None:
        pending = self._pending_by_user.pop(user_id, None)
        if pending is None:
            return
        if pending.watch_id is not None:
            self._in_progress_watches.discard(pending.watch_id)
        if pending.timeout_task is not None and pending.timeout_task is not asyncio.current_task():
            pending.timeout_task.cancel()
        try:
            await pending.client.aclose()
        except Exception:
            pass

    async def _watch_timeout(self, user_id: int, booking_id: int) -> None:
        try:
            await asyncio.sleep(self._sms_timeout)
        except asyncio.CancelledError:
            return

        pending = self._pending_by_user.get(user_id)
        if pending is None or pending.booking_id != booking_id:
            return

        chat_id = pending.chat_id
        direction = pending.direction
        dep = pending.trip.departure
        await self._cleanup_pending(user_id)
        await self._send_safe(
            chat_id,
            f"⌛ Время ожидания SMS-кода ({self._sms_timeout} сек.) для рейса "
            f"<b>{html.escape(format_direction(direction))} {dep}</b> истекло.\n"
            "Бронирование не было завершено.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🌐 Забронировать вручную", url=SITE_URL)]]
            ),
        )

    async def _handle_test_sms(self, *, code: str, raw_text: str, sender: str) -> bool:
        now = datetime.now(MINSK_TZ)
        notified = False
        for uid, (chat_id, exp) in list(self._sms_test_listeners.items()):
            if exp < now:
                self._sms_test_listeners.pop(uid, None)
                continue
            self._sms_test_listeners.pop(uid, None)
            sender_part = f"\nОтправитель: <code>{html.escape(sender)}</code>" if sender else ""
            snippet = html.escape(raw_text[:200]) if raw_text else ""
            await self._send_safe(
                chat_id,
                f"✅ <b>Тест SMS-вебхука прошёл успешно!</b>{sender_part}\n"
                f"Извлечённый код: <code>{html.escape(code)}</code>\n"
                + (f"Текст: <i>{snippet}</i>\n\n" if snippet else "\n")
                + "Пересылка с Android работает корректно — автобронь готова к работе!",
            )
            notified = True
        return notified

    async def _send_safe(
        self,
        chat_id: int,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        try:
            await self._bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        except TelegramError as exc:
            logger.error("Не удалось отправить сообщение о бронировании (chat=%d): %s", chat_id, exc)
