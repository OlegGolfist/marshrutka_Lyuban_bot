from __future__ import annotations

import html
from datetime import date, datetime, timedelta

from config import DIRECTION_LABELS, DIRECTIONS, DISPATCHER_PHONES, MINSK_TZ, Settings
from scraper import Trip
from storage import BookingProfile, Watch

WEEKDAYS_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def today_minsk() -> date:
    return datetime.now(MINSK_TZ).date()


def format_direction(direction: str) -> str:
    return DIRECTION_LABELS.get(direction, direction)


def format_date_short(d: date, *, today: date | None = None) -> str:
    ref = today or today_minsk()
    wd = WEEKDAYS_SHORT[d.weekday()]
    if d == ref:
        return f"Сегодня, {d.strftime('%d.%m')} ({wd})"
    if d == ref + timedelta(days=1):
        return f"Завтра, {d.strftime('%d.%m')} ({wd})"
    return f"{d.strftime('%d.%m')} ({wd})"


def format_date_full(d: date, *, today: date | None = None) -> str:
    ref = today or today_minsk()
    wd = WEEKDAYS_SHORT[d.weekday()]
    base = f"{d.strftime('%d.%m.%Y')} ({wd})"
    if d == ref:
        return f"Сегодня, {base}"
    if d == ref + timedelta(days=1):
        return f"Завтра, {base}"
    return base


def format_seats(seats_text: str) -> str:
    cleaned = seats_text.strip()
    lower = cleaned.lower()
    if "более" in lower or "больше" in lower:
        return f"{cleaned} мест"
    if cleaned.isdigit():
        n = int(cleaned)
        if n == 0:
            return "нет мест"
        mod100 = n % 100
        mod10 = n % 10
        if 11 <= mod100 <= 14:
            word = "мест"
        elif mod10 == 1:
            word = "место"
        elif 2 <= mod10 <= 4:
            word = "места"
        else:
            word = "мест"
        return f"{n} {word}"
    return cleaned


def format_filter(watch: Watch) -> str:
    if watch.filter_mode == "times" and watch.selected_times:
        return "Рейсы: " + ", ".join(watch.selected_times)
    if watch.filter_mode == "range":
        start = watch.time_from or "00:00"
        end = watch.time_to or "23:59"
        return f"Интервал: {start}–{end}"
    return "Все рейсы за день"


def format_trips_list(trips: list[Trip], *, highlight_only_bookable: bool = False) -> str:
    if not trips:
        return "<i>На эту дату рейсы на сайте пока не опубликованы.</i>"

    lines: list[str] = []
    for trip in trips:
        if highlight_only_bookable and not trip.can_book:
            continue
        icon = "🟢" if trip.can_book else "🔴"
        seats_str = html.escape(format_seats(trip.seats_text))
        lines.append(f"{icon} <b>{trip.departure}</b> → {trip.arrival} — {seats_str}")

    if not lines:
        return "<i>Свободных мест сейчас нет.</i>"
    return "\n".join(lines)


def format_schedule_message(direction: str, trip_date: date, trips: list[Trip]) -> str:
    dir_label = html.escape(format_direction(direction))
    date_label = html.escape(format_date_full(trip_date))
    bookable_count = sum(1 for t in trips if t.can_book)
    header = f"🚌 <b>{dir_label}</b>\n📅 <b>{date_label}</b>\n"
    if trips:
        header += f"Доступно рейсов: <b>{bookable_count} из {len(trips)}</b>\n\n"
    else:
        header += "\n"
    return header + format_trips_list(trips)


def format_watch_summary(watch: Watch, *, display_num: int | None = None) -> str:
    dir_label = html.escape(format_direction(watch.direction))
    date_label = html.escape(format_date_full(watch.trip_date))
    filter_label = html.escape(format_filter(watch))
    auto_line = (
        f"\n⚡ Автобронь: <b>ВКЛ</b> ({format_seats(str(watch.seats_needed))})"
        if watch.auto_book
        else ""
    )
    checked = ""
    if watch.last_checked_at:
        try:
            dt = datetime.fromisoformat(watch.last_checked_at)
            checked = f"\n🕒 Проверка: {dt.strftime('%H:%M:%S')}"
        except ValueError:
            pass
    header = f"<b>#{display_num}</b> · {dir_label}" if display_num is not None else f"🚌 <b>{dir_label}</b>"
    return f"{header}\n📅 {date_label}\n🎯 {filter_label}{auto_line}{checked}"


def format_profile_summary(profile: BookingProfile, settings: Settings) -> str:
    phone_str = f"<b>+375{html.escape(profile.phone)}</b>" if profile.phone else "<i>не указан</i>"
    seats_str = html.escape(format_seats(str(profile.default_seats)))
    comment_str = html.escape(profile.comment) if profile.comment else "<i>нет</i>"

    stop_lines: list[str] = []
    for direction in DIRECTIONS:
        stop_s = profile.get_stop_s(direction)
        stop_s2 = profile.get_stop_s2(direction)
        label = html.escape(format_direction(direction))
        if stop_s:
            val = html.escape(stop_s)
            if stop_s2:
                val += f" (высадка: {html.escape(stop_s2)})"
            stop_lines.append(f"  • {label}: <b>{val}</b>")
        else:
            stop_lines.append(f"  • {label}: <i>не выбрана</i>")

    webhook_status = (
        f"🟢 Активен (порт <code>{settings.sms_webhook_port}</code>)"
        if settings.sms_webhook_enabled
        else "⚪ Не настроен (задайте <code>SMS_WEBHOOK_SECRET</code> и порт в NobleHost)"
    )

    return (
        "⚡ <b>Профиль автобронирования</b>\n\n"
        f"📱 Телефон: {phone_str}\n"
        f"💺 Мест по умолчанию: <b>{seats_str}</b>\n"
        f"💬 Комментарий: {comment_str}\n\n"
        "🚏 <b>Остановки посадки:</b>\n"
        + "\n".join(stop_lines)
        + f"\n\n📲 <b>Приём SMS с Android:</b> {webhook_status}"
    )


def format_notification_message(
    watch: Watch,
    events: list[tuple[Trip, str, str | None]],
) -> str:
    dir_label = html.escape(format_direction(watch.direction))
    date_label = html.escape(format_date_full(watch.trip_date))
    filter_label = html.escape(format_filter(watch))

    lines = [
        "🚨 <b>Появились свободные места!</b>",
        "",
        f"🚌 <b>{dir_label}</b>",
        f"📅 <b>{date_label}</b>",
        f"🎯 {filter_label}",
        "",
    ]

    for trip, reason, prev_seats in events:
        seats_str = html.escape(format_seats(trip.seats_text))
        if reason == "new_trip":
            note = "новый рейс"
        elif reason == "increased" and prev_seats is not None:
            note = f"было: {html.escape(prev_seats)}"
        else:
            note = "места освободились"
        lines.append(
            f"🟢 <b>{trip.departure}</b> → {trip.arrival} — <b>{seats_str}</b> <i>({note})</i>"
        )

    phones = " / ".join(DISPATCHER_PHONES)
    lines.extend(
        [
            "",
            f"📞 Диспетчер: {phones}",
            "<i>Нажмите кнопку ниже, чтобы забронировать место.</i>",
        ]
    )
    return "\n".join(lines)
