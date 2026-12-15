from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError

from booking import BookingManager
from config import DIRECTIONS, SITE_URL
from formatting import format_date_full, format_direction, format_notification_message, today_minsk
from scraper import ScraperError, StolicaExpressClient, Trip
from storage import Watch, WatchStorage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SeatEvent:
    trip: Trip
    reason: str  # "new_trip" | "opened" | "increased"
    prev_seats_text: str | None


def find_new_seat_events(watch: Watch, current_trips: list[Trip]) -> list[SeatEvent]:
    """Сравнивает текущее расписание с последним снимком подписки.

    Уведомление формируется только когда:
    - появился новый доступный для бронирования рейс;
    - ранее занятый рейс (0 мест / недоступен) снова стал доступен;
    - на уже доступном рейсе увеличилось количество мест (например, 1 -> 2 или 2 -> более 3).
    """
    events: list[SeatEvent] = []
    snapshot = watch.last_snapshot

    for trip in current_trips:
        if not watch.matches_trip(trip):
            continue
        if not trip.can_book:
            continue

        prev = snapshot.get(trip.key)
        if prev is None:
            events.append(SeatEvent(trip=trip, reason="new_trip", prev_seats_text=None))
            continue

        prev_can_book = bool(prev.get("can_book", False))
        prev_seats_min = int(prev.get("seats_min", 0))
        prev_seats_text = str(prev.get("seats_text", "0"))

        if not prev_can_book:
            events.append(SeatEvent(trip=trip, reason="opened", prev_seats_text=prev_seats_text))
        elif trip.seats_min > prev_seats_min:
            events.append(SeatEvent(trip=trip, reason="increased", prev_seats_text=prev_seats_text))

    return events


class SeatMonitor:
    """Фоновый планировщик, который периодически проверяет места для всех активных подписок."""

    def __init__(
        self,
        *,
        bot: Bot,
        storage: WatchStorage,
        client: StolicaExpressClient,
        booking_manager: BookingManager | None = None,
        check_interval_seconds: int = 30,
    ) -> None:
        self._bot = bot
        self._storage = storage
        self._client = client
        self._booking_manager = booking_manager
        self._interval = check_interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="seat-monitor")
            logger.info("Фоновый мониторинг запущен (интервал: %d сек).", self._interval)

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            logger.info("Фоновый мониторинг остановлен.")

    async def _run_loop(self) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=3)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Неожиданная ошибка в цикле мониторинга.")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                continue

    async def check_once(self) -> None:
        today = today_minsk()
        expired = self._storage.expire_past_watches(today)
        for watch in expired:
            await self._notify_expired(watch)

        active_watches = self._storage.list_all_active_watches()
        if not active_watches:
            return

        # Группируем по (direction, trip_date), чтобы не дублировать HTTP-запросы к сайту
        grouped: dict[tuple[str, date], list[Watch]] = defaultdict(list)
        for watch in active_watches:
            grouped[(watch.direction, watch.trip_date)].append(watch)

        items = list(grouped.items())
        for idx, ((direction, trip_date), watches) in enumerate(items):
            if self._stop_event.is_set():
                return

            try:
                trips = await self._client.fetch_trips(direction, trip_date)
            except ScraperError as exc:
                logger.warning("Пропуск проверки %s %s: %s", direction, trip_date, exc)
                continue

            for watch in watches:
                events = find_new_seat_events(watch, trips)
                self._storage.update_snapshot(watch.id, trips)
                if not events:
                    continue

                auto_handled = await self._try_auto_book(watch, events)
                if not auto_handled:
                    await self._send_seat_alert(watch, events)

            if idx + 1 < len(items):
                await asyncio.sleep(0.35)

    async def _try_auto_book(self, watch: Watch, events: list[SeatEvent]) -> bool:
        if not watch.auto_book or self._booking_manager is None:
            return False
        if self._booking_manager.has_pending(watch.user_id) or self._booking_manager.is_watch_busy(watch.id):
            return False

        candidate = next(
            (e.trip for e in events if e.trip.can_book and e.trip.trip_id and e.trip.seats_min >= watch.seats_needed),
            None,
        )
        if candidate is None:
            return False

        profile = self._storage.get_profile(watch.user_id)
        if not profile.is_ready_for(watch.direction):
            return False

        ok, msg = await self._booking_manager.start_booking(
            user_id=watch.user_id,
            chat_id=watch.chat_id,
            direction=watch.direction,
            trip_date=watch.trip_date,
            trip=candidate,
            seats=watch.seats_needed,
            watch_id=watch.id,
            profile=profile,
            triggered_by_auto=True,
        )
        if ok:
            return True

        # Если автобронь не удалась, сообщаем причину и дополнительно отправим обычное уведомление
        try:
            await self._bot.send_message(
                chat_id=watch.chat_id,
                text=msg,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except TelegramError:
            pass
        return False

    async def _send_seat_alert(self, watch: Watch, events: list[SeatEvent]) -> None:
        text = format_notification_message(
            watch,
            [(e.trip, e.reason, e.prev_seats_text) for e in events],
        )

        rows: list[list[InlineKeyboardButton]] = []

        # Если у пользователя настроен профиль бронирования, даём кнопки быстрой брони в 1 тап
        if self._booking_manager is not None and watch.direction in DIRECTIONS:
            profile = self._storage.get_profile(watch.user_id)
            if profile.is_ready_for(watch.direction):
                dir_idx = DIRECTIONS.index(watch.direction)
                ymd = watch.trip_date.strftime("%Y%m%d")
                for ev in events[:3]:
                    if ev.trip.can_book:
                        hhmm = ev.trip.departure.replace(":", "")
                        rows.append(
                            [
                                InlineKeyboardButton(
                                    f"⚡ Забронировать {ev.trip.departure}",
                                    callback_data=f"qbook:{dir_idx}:{ymd}:{hhmm}:{watch.id}",
                                )
                            ]
                        )

        rows.append([InlineKeyboardButton("🌐 Забронировать на сайте", url=SITE_URL)])
        rows.append(
            [
                InlineKeyboardButton(
                    "🔍 Актуальное расписание",
                    callback_data=f"chk:{watch.id}",
                ),
                InlineKeyboardButton(
                    "🛑 Стоп",
                    callback_data=f"del:{watch.id}",
                ),
            ]
        )

        try:
            await self._bot.send_message(
                chat_id=watch.chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows),
                disable_web_page_preview=True,
            )
            logger.info(
                "Отправлено уведомление для подписки #%d (user=%d, %s %s, событий=%d).",
                watch.id,
                watch.user_id,
                watch.direction,
                watch.trip_date,
                len(events),
            )
        except Forbidden:
            logger.warning(
                "Пользователь %d заблокировал бота. Отключаем его подписки.",
                watch.user_id,
            )
            self._storage.deactivate_all_user_watches(watch.user_id)
        except TelegramError as exc:
            logger.error("Не удалось отправить уведомление (watch #%d): %s", watch.id, exc)

    async def _notify_expired(self, watch: Watch) -> None:
        text = (
            f"⌛ Отслеживание <b>#{watch.id}</b> завершено (дата прошла):\n"
            f"🚌 {format_direction(watch.direction)} · 📅 {format_date_full(watch.trip_date)}"
        )
        try:
            await self._bot.send_message(
                chat_id=watch.chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
