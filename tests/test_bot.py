from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from booking import (
    BookingManager,
    extract_sms_code,
    normalize_belarus_phone,
    parse_sms_confirmation_form,
    parse_step2_form,
)
from formatting import format_date_short, format_notification_message, format_seats
from handlers import parse_user_date, parse_user_time_range
from monitor import find_new_seat_events
from scraper import ScraperError, Trip, parse_directions_html, parse_schedule_html, parse_seats_min
from sms_webhook import SmsWebhookServer
from storage import WatchStorage

SAMPLE_HTML = """
<html><body>
<div id="refresh">
    <form name="order_step1" method="post" action="" class="order_form">
        <select name="deriction" class="select1">
            <option value='Любань-Минск' selected>Любань-Минск</option>
            <option value='Минск-Любань'>Минск-Любань</option>
            <option value='Любань-Слуцк'>Любань-Слуцк</option>
            <option value='Слуцк-Любань'>Слуцк-Любань</option>
        </select>
        <input name="way_date" id="calendar_2" type="text" value="15-12-2026" readonly>
    </form>
    <table width="100%" border="2">
        <tr height="45px" align="center" bgcolor="#e3e3e3">
            <td>Отпр.</td>
            <td>Приб.</td>
            <td>Мест</td>
            <td></td>
        </tr>
        <tr align='center' class='tr'>
            <td>05:00</td>
            <td>07:10</td>
            <td>0</td>
            <td><tr align='center' class='tr'>
            <td>05:40</td>
            <td>07:50</td>
            <td>более 3</td>
            <td><a href='order.php?step=2&id=34693'><button class='butt2'>Заказать</button></a>
            </td>
        </tr><tr align='center' class='tr'>
            <td>07:00</td>
            <td>09:10</td>
            <td>2</td>
            <td><a href='order.php?step=2&id=34694'><button class='butt2'>Заказать</button></a>
            </td>
        </tr><tr align='center' class='tr'>
            <td>08:00</td>
            <td>10:10</td>
            <td>0</td>
            <td><tr align='center' class='tr'>
            <td>18:45</td>
            <td>20:55</td>
            <td>1</td>
            <td><a href='order.php?step=2&id=34702'><button class='butt2'>Заказать</button></a>
            </td>
        </tr>    </table>
</div>
</body></html>
"""

EMPTY_SCHEDULE_HTML = """
<html><body>
<div id="refresh">
    <table>
        <tr><td>Отпр.</td><td>Приб.</td><td>Мест</td><td></td></tr>
    </table>
</div>
</body></html>
"""

STEP2_MINSK_HTML = """
<html><body>
<div id='refresh'>
<form name='order_step2' method='post' action='order.php?step=3&id=34740'>
    <select name='stop_s' required>
        <option value=''>Выберите остановку</option>
        <option value='АВ Центральный'>АВ Центральный</option>
        <option value='Сеница'>Сеница</option>
    </select>
    <select name='stop_s2'>
        <option value=''>Выберите остановку</option>
        <option value='Уречье(Стела)'>Уречье(Стела)</option>
    </select>
    <select name='amount' required>
        <option value='1'>1</option>
        <option value='2'>2</option>
    </select>
    <input name='phone' type='text'>
    <input type='submit' value='Забронировать'>
</form>
</div>
</body></html>
"""

STEP3_SMS_HTML = """
<html><body>
<div id='refresh'>
<p>На номер +375291234567 отправлен SMS-код подтверждения.</p>
<form name='order_step3' method='post' action='order.php?step=4&id=34740'>
    <input type='hidden' name='order_token' value='abc123'>
    <input type='text' name='sms_code' maxlength='6' required>
    <input type='submit' name='confirm_btn' value='Подтвердить'>
</form>
</div>
</body></html>
"""


class TestScraper(unittest.TestCase):
    def test_parse_malformed_schedule_html(self) -> None:
        trips = parse_schedule_html(SAMPLE_HTML)
        self.assertEqual(len(trips), 5)
        self.assertFalse(trips[0].can_book)
        self.assertTrue(trips[1].can_book)
        self.assertEqual(trips[1].seats_min, 4)
        self.assertEqual(trips[1].trip_id, "34693")
        self.assertEqual(trips[2].seats_min, 2)
        self.assertFalse(trips[3].can_book)
        self.assertEqual(trips[4].seats_min, 1)

    def test_parse_empty_schedule(self) -> None:
        self.assertEqual(parse_schedule_html(EMPTY_SCHEDULE_HTML), [])

    def test_parse_invalid_page_raises(self) -> None:
        with self.assertRaises(ScraperError):
            parse_schedule_html("<html><body>502 Bad Gateway</body></html>")

    def test_parse_directions(self) -> None:
        self.assertEqual(
            parse_directions_html(SAMPLE_HTML),
            ["Любань-Минск", "Минск-Любань", "Любань-Слуцк", "Слуцк-Любань"],
        )

    def test_parse_seats_min(self) -> None:
        self.assertEqual(parse_seats_min("0", False), 0)
        self.assertEqual(parse_seats_min("1", True), 1)
        self.assertEqual(parse_seats_min("более 3", True), 4)


class TestBookingParsersAndSms(unittest.TestCase):
    def test_normalize_belarus_phone(self) -> None:
        self.assertEqual(normalize_belarus_phone("+375 (29) 123-45-67"), "291234567")
        self.assertEqual(normalize_belarus_phone("80441112233"), "441112233")
        self.assertEqual(normalize_belarus_phone("331234567"), "331234567")
        self.assertEqual(normalize_belarus_phone("251234567"), "251234567")
        self.assertIsNone(normalize_belarus_phone("+375171234567"))
        self.assertIsNone(normalize_belarus_phone("12345"))

    def test_extract_sms_code(self) -> None:
        self.assertEqual(extract_sms_code("4821"), "4821")
        self.assertEqual(
            extract_sms_code("Столица-Экспресс: ваш код подтверждения 7391. Рейс 15.12.2026 в 07:00"),
            "7391",
        )
        self.assertEqual(
            extract_sms_code("Бронь на 16-12-2026 08:10. Код: 554321. Тел +375297743355"),
            "554321",
        )
        self.assertEqual(extract_sms_code("1298 - ваш код для подтверждения брони"), "1298")
        self.assertIsNone(extract_sms_code("Поездка 15.12.2026 в 07:00 тел +375297743355"))

    def test_parse_step2_and_step3_forms(self) -> None:
        s2 = parse_step2_form(STEP2_MINSK_HTML, "https://www.stolica-express.by/order.php?step=2&id=34740")
        self.assertEqual(s2.action_url, "https://www.stolica-express.by/order.php?step=3&id=34740")
        self.assertEqual(s2.boarding_stops, ["АВ Центральный", "Сеница"])
        self.assertTrue(s2.has_dropoff)
        self.assertEqual(s2.dropoff_stops, ["Уречье(Стела)"])
        self.assertEqual(s2.amounts, ["1", "2"])

        s3 = parse_sms_confirmation_form(
            STEP3_SMS_HTML,
            "https://www.stolica-express.by/order.php?step=3&id=34740",
        )
        self.assertIsNotNone(s3)
        assert s3 is not None
        self.assertEqual(s3.action_url, "https://www.stolica-express.by/order.php?step=4&id=34740")
        self.assertEqual(s3.code_field_name, "sms_code")
        self.assertEqual(s3.hidden_fields, {"order_token": "abc123"})
        self.assertEqual(s3.submit_field, ("confirm_btn", "Подтвердить"))

        # Проверка разбора формы без закрывающего </form> (как часто бывает на этом сайте)
        unclosed_step3 = """
        <div id='refresh'>
            <form method='post' action='order.php?step=4&id=34740'>
                <div>Для подтверждения - введите код из СМС и нажмите отправить</div>
                <input name='kod' type='text'>
                <input type='submit' value='Отправить'>
        </div>
        """
        s3_unclosed = parse_sms_confirmation_form(
            unclosed_step3,
            "https://www.stolica-express.by/order.php?step=3&id=34740",
        )
        self.assertIsNotNone(s3_unclosed)
        assert s3_unclosed is not None
        self.assertEqual(s3_unclosed.code_field_name, "kod")
        self.assertEqual(s3_unclosed.action_url, "https://www.stolica-express.by/order.php?step=4&id=34740")


class TestMonitorDiffAndStorage(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.db"
        self.storage = WatchStorage(self.db_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_opened_increased_and_no_spam(self) -> None:
        initial = [
            Trip("07:00-09:10", "07:00", "09:10", "0", 0, False, None),
            Trip("08:00-10:10", "08:00", "10:10", "1", 1, True, "101"),
            Trip("18:45-20:55", "18:45", "20:55", "более 3", 4, True, "102"),
        ]
        watch = self.storage.create_watch(
            chat_id=100,
            user_id=100,
            direction="Любань-Минск",
            trip_date=date(2026, 12, 16),
            filter_mode="all",
            initial_trips=initial,
            auto_book=True,
            seats_needed=2,
        )
        self.assertTrue(watch.auto_book)
        self.assertEqual(watch.seats_needed, 2)
        self.assertEqual(find_new_seat_events(watch, initial), [])

        updated = [
            Trip("07:00-09:10", "07:00", "09:10", "1", 1, True, "100"),
            Trip("08:00-10:10", "08:00", "10:10", "2", 2, True, "101"),
            Trip("18:45-20:55", "18:45", "20:55", "более 3", 4, True, "102"),
            Trip("19:30-21:40", "19:30", "21:40", "более 3", 4, True, "103"),
        ]
        events = find_new_seat_events(watch, updated)
        self.assertEqual(
            [(e.trip.departure, e.reason) for e in events],
            [("07:00", "opened"), ("08:00", "increased"), ("19:30", "new_trip")],
        )

        msg = format_notification_message(
            watch, [(e.trip, e.reason, e.prev_seats_text) for e in events]
        )
        self.assertIn("07:00", msg)
        self.assertIn("19:30", msg)

        self.storage.update_snapshot(watch.id, updated)
        watch_reloaded = self.storage.get_watch(watch.id)
        assert watch_reloaded is not None
        decreased = [
            Trip("07:00-09:10", "07:00", "09:10", "0", 0, False, None),
            Trip("08:00-10:10", "08:00", "10:10", "1", 1, True, "101"),
            Trip("18:45-20:55", "18:45", "20:55", "более 3", 4, True, "102"),
            Trip("19:30-21:40", "19:30", "21:40", "более 3", 4, True, "103"),
        ]
        self.assertEqual(find_new_seat_events(watch_reloaded, decreased), [])

    def test_booking_profile_and_migration(self) -> None:
        # Проверка миграции со старой таблицы watches без auto_book/seats_needed
        legacy_db = Path(self.tmpdir.name) / "legacy.db"
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            """
            CREATE TABLE watches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                direction TEXT NOT NULL,
                trip_date TEXT NOT NULL,
                filter_mode TEXT NOT NULL DEFAULT 'all',
                selected_times_json TEXT NOT NULL DEFAULT '[]',
                time_from TEXT,
                time_to TEXT,
                last_snapshot_json TEXT NOT NULL DEFAULT '{}',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_checked_at TEXT
            )
            """
        )
        conn.commit()
        conn.close()

        migrated = WatchStorage(legacy_db)
        prof = migrated.set_profile_phone(42, "291234567")
        self.assertEqual(prof.phone, "291234567")
        self.assertFalse(prof.is_ready_for("Любань-Минск"))
        prof = migrated.set_profile_stop(42, "Любань-Минск", stop_s="Вокзал")
        self.assertTrue(prof.is_ready_for("Любань-Минск"))
        self.assertEqual(prof.get_stop_s("Любань-Минск"), "Вокзал")
        prof = migrated.set_profile_seats(42, 2)
        self.assertEqual(prof.default_seats, 2)

    def test_filters_and_expiration(self) -> None:
        watch_times = self.storage.create_watch(
            chat_id=1,
            user_id=1,
            direction="Любань-Минск",
            trip_date=date(2026, 12, 15),
            filter_mode="times",
            selected_times=["07:00", "11:20"],
            initial_trips=[],
        )
        watch_range = self.storage.create_watch(
            chat_id=1,
            user_id=1,
            direction="Любань-Минск",
            trip_date=date(2026, 12, 16),
            filter_mode="range",
            time_from="08:00",
            time_to="15:00",
            initial_trips=[],
        )

        trips = [
            Trip("07:00-09:10", "07:00", "09:10", "1", 1, True, "1"),
            Trip("08:00-10:10", "08:00", "10:10", "1", 1, True, "2"),
            Trip("16:50-19:00", "16:50", "19:00", "2", 2, True, "3"),
        ]

        self.assertEqual([e.trip.departure for e in find_new_seat_events(watch_times, trips)], ["07:00"])
        self.assertEqual([e.trip.departure for e in find_new_seat_events(watch_range, trips)], ["08:00"])

        expired = self.storage.expire_past_watches(date(2026, 12, 16))
        self.assertEqual([w.id for w in expired], [watch_times.id])


class TestSmsWebhookServer(unittest.IsolatedAsyncioTestCase):
    async def test_health_auth_and_test_sms_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = WatchStorage(Path(tmpdir) / "wh.db")
            fake_bot = AsyncMock()
            manager = BookingManager(bot=fake_bot, storage=storage)
            server = SmsWebhookServer(
                host="127.0.0.1",
                port=0,
                secret="super-secret-123",
                booking_manager=manager,
            )
            await server.start()
            base_url = f"http://127.0.0.1:{server.bound_port}"
            try:
                async with httpx.AsyncClient() as http:
                    # 1. Health check
                    r_health = await http.get(f"{base_url}/health")
                    self.assertEqual(r_health.status_code, 200)
                    self.assertTrue(r_health.json()["ok"])

                    # 2. Неверный токен -> 401
                    r_unauth = await http.post(
                        f"{base_url}/sms?token=wrong",
                        json={"text": "Код: 4821"},
                    )
                    self.assertEqual(r_unauth.status_code, 401)

                    # 3. Включаем тестовый режим приёма SMS и шлём запрос как из MacroDroid
                    manager.enable_sms_test(user_id=777, chat_id=777, duration_seconds=60)
                    r_ok = await http.post(
                        f"{base_url}/sms?token=super-secret-123&user_id=777",
                        json={"sender": "Stolica", "text": "Ваш код подтверждения: 9412"},
                    )
                    self.assertEqual(r_ok.status_code, 200)
                    body = r_ok.json()
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["status"], "test_ok")
                    self.assertEqual(body["code"], "9412")
                    fake_bot.send_message.assert_awaited_once()
                    sent_text = fake_bot.send_message.await_args.kwargs["text"]
                    self.assertIn("9412", sent_text)
            finally:
                await server.stop()


class TestInputParsingAndFormatting(unittest.TestCase):
    def test_parse_user_date(self) -> None:
        ref = date(2026, 12, 15)
        self.assertEqual(parse_user_date("18.12", today=ref), date(2026, 12, 18))
        self.assertEqual(parse_user_date("05.01", today=ref), date(2027, 1, 5))
        self.assertEqual(parse_user_date("20.12.2026", today=ref), date(2026, 12, 20))
        self.assertEqual(parse_user_date("2026-12-20", today=ref), date(2026, 12, 20))
        self.assertIsNone(parse_user_date("31.02.2026", today=ref))

    def test_parse_user_time_range(self) -> None:
        self.assertEqual(parse_user_time_range("07:00-14:30"), ("07:00", "14:30"))
        self.assertEqual(parse_user_time_range("7-15"), ("07:00", "15:00"))
        self.assertEqual(parse_user_time_range("08:15 — 12:00"), ("08:15", "12:00"))
        self.assertIsNone(parse_user_time_range("18:00-09:00"))

    def test_formatting(self) -> None:
        self.assertEqual(format_seats("0"), "нет мест")
        self.assertEqual(format_seats("1"), "1 место")
        self.assertEqual(format_seats("2"), "2 места")
        self.assertEqual(format_seats("5"), "5 мест")
        self.assertEqual(format_seats("более 3"), "более 3 мест")
        self.assertIn("Сегодня", format_date_short(date(2026, 12, 15), today=date(2026, 12, 15)))


if __name__ == "__main__":
    unittest.main()
