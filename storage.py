from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator

from config import MINSK_TZ
from scraper import Trip


@dataclass
class Watch:
    id: int
    chat_id: int
    user_id: int
    direction: str
    trip_date: date
    filter_mode: str  # "all" | "times" | "range"
    selected_times: tuple[str, ...]
    time_from: str | None
    time_to: str | None
    last_snapshot: dict[str, dict[str, Any]]
    active: bool
    created_at: str
    last_checked_at: str | None
    auto_book: bool = False
    seats_needed: int = 1

    def matches_trip(self, trip: Trip) -> bool:
        if self.filter_mode == "times" and self.selected_times:
            return trip.departure in self.selected_times
        if self.filter_mode == "range":
            if self.time_from and trip.departure < self.time_from:
                return False
            if self.time_to and trip.departure > self.time_to:
                return False
            return True
        return True


@dataclass
class BookingProfile:
    user_id: int
    phone: str  # 9 цифр без +375, например '291234567'
    stops: dict[str, dict[str, str]]  # {direction: {"stop_s": "...", "stop_s2": "..."}}
    default_seats: int
    comment: str
    updated_at: str

    def get_stop_s(self, direction: str) -> str | None:
        entry = self.stops.get(direction)
        if not entry:
            return None
        val = (entry.get("stop_s") or "").strip()
        return val or None

    def get_stop_s2(self, direction: str) -> str:
        entry = self.stops.get(direction)
        if not entry:
            return ""
        return (entry.get("stop_s2") or "").strip()

    def is_ready_for(self, direction: str) -> bool:
        return bool(self.phone and self.get_stop_s(direction))


class WatchStorage:
    """Хранилище подписок и профилей бронирования (SQLite)."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS watches (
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
                    last_checked_at TEXT,
                    auto_book INTEGER NOT NULL DEFAULT 0,
                    seats_needed INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            # Безопасная миграция для уже существующих БД без колонок auto_book / seats_needed
            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(watches)").fetchall()
            }
            if "auto_book" not in existing_cols:
                conn.execute("ALTER TABLE watches ADD COLUMN auto_book INTEGER NOT NULL DEFAULT 0")
            if "seats_needed" not in existing_cols:
                conn.execute("ALTER TABLE watches ADD COLUMN seats_needed INTEGER NOT NULL DEFAULT 1")

            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_watches_active ON watches (active, trip_date)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_watches_user ON watches (user_id, active)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS booking_profiles (
                    user_id INTEGER PRIMARY KEY,
                    phone TEXT NOT NULL DEFAULT '',
                    stops_json TEXT NOT NULL DEFAULT '{}',
                    default_seats INTEGER NOT NULL DEFAULT 1,
                    comment TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                )
                """
            )

    @staticmethod
    def _row_to_watch(row: sqlite3.Row) -> Watch:
        times_raw = json.loads(row["selected_times_json"] or "[]")
        snapshot_raw = json.loads(row["last_snapshot_json"] or "{}")
        return Watch(
            id=int(row["id"]),
            chat_id=int(row["chat_id"]),
            user_id=int(row["user_id"]),
            direction=str(row["direction"]),
            trip_date=date.fromisoformat(str(row["trip_date"])),
            filter_mode=str(row["filter_mode"]),
            selected_times=tuple(str(t) for t in times_raw),
            time_from=row["time_from"],
            time_to=row["time_to"],
            last_snapshot=snapshot_raw if isinstance(snapshot_raw, dict) else {},
            active=bool(row["active"]),
            created_at=str(row["created_at"]),
            last_checked_at=row["last_checked_at"],
            auto_book=bool(row["auto_book"]),
            seats_needed=max(1, min(3, int(row["seats_needed"] or 1))),
        )

    @staticmethod
    def _row_to_profile(row: sqlite3.Row) -> BookingProfile:
        stops_raw = json.loads(row["stops_json"] or "{}")
        return BookingProfile(
            user_id=int(row["user_id"]),
            phone=str(row["phone"] or ""),
            stops=stops_raw if isinstance(stops_raw, dict) else {},
            default_seats=max(1, min(3, int(row["default_seats"] or 1))),
            comment=str(row["comment"] or ""),
            updated_at=str(row["updated_at"]),
        )

    # --- Watches ---

    def create_watch(
        self,
        *,
        chat_id: int,
        user_id: int,
        direction: str,
        trip_date: date,
        filter_mode: str = "all",
        selected_times: list[str] | tuple[str, ...] = (),
        time_from: str | None = None,
        time_to: str | None = None,
        initial_trips: list[Trip] | None = None,
        auto_book: bool = False,
        seats_needed: int = 1,
    ) -> Watch:
        now_iso = datetime.now(MINSK_TZ).isoformat(timespec="seconds")
        snapshot = {t.key: t.to_snapshot() for t in (initial_trips or [])}
        sorted_times = sorted(set(selected_times))
        seats_clamped = max(1, min(3, int(seats_needed)))

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO watches (
                    chat_id, user_id, direction, trip_date,
                    filter_mode, selected_times_json, time_from, time_to,
                    last_snapshot_json, active, created_at, last_checked_at,
                    auto_book, seats_needed
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    chat_id,
                    user_id,
                    direction,
                    trip_date.isoformat(),
                    filter_mode,
                    json.dumps(sorted_times, ensure_ascii=False),
                    time_from,
                    time_to,
                    json.dumps(snapshot, ensure_ascii=False),
                    now_iso,
                    now_iso if initial_trips is not None else None,
                    1 if auto_book else 0,
                    seats_clamped,
                ),
            )
            watch_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM watches WHERE id = ?", (watch_id,)).fetchone()
            assert row is not None
            return self._row_to_watch(row)

    def get_watch(self, watch_id: int) -> Watch | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM watches WHERE id = ?", (watch_id,)).fetchone()
            return self._row_to_watch(row) if row else None

    def list_user_watches(self, user_id: int, active_only: bool = True) -> list[Watch]:
        query = "SELECT * FROM watches WHERE user_id = ?"
        params: list[Any] = [user_id]
        if active_only:
            query += " AND active = 1"
        query += " ORDER BY trip_date ASC, id ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_watch(r) for r in rows]

    def list_all_active_watches(self) -> list[Watch]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM watches WHERE active = 1 ORDER BY trip_date ASC, id ASC"
            ).fetchall()
            return [self._row_to_watch(r) for r in rows]

    def count_user_active_watches(self, user_id: int) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM watches WHERE user_id = ? AND active = 1",
                (user_id,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def update_snapshot(self, watch_id: int, trips: list[Trip]) -> None:
        now_iso = datetime.now(MINSK_TZ).isoformat(timespec="seconds")
        snapshot = {t.key: t.to_snapshot() for t in trips}
        with self._connect() as conn:
            conn.execute(
                "UPDATE watches SET last_snapshot_json = ?, last_checked_at = ? WHERE id = ?",
                (json.dumps(snapshot, ensure_ascii=False), now_iso, watch_id),
            )

    def set_watch_auto_book(self, watch_id: int, enabled: bool, user_id: int | None = None) -> bool:
        with self._connect() as conn:
            if user_id is not None:
                cur = conn.execute(
                    "UPDATE watches SET auto_book = ? WHERE id = ? AND user_id = ? AND active = 1",
                    (1 if enabled else 0, watch_id, user_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE watches SET auto_book = ? WHERE id = ? AND active = 1",
                    (1 if enabled else 0, watch_id),
                )
            return cur.rowcount > 0

    def deactivate_watch(self, watch_id: int, user_id: int | None = None) -> bool:
        with self._connect() as conn:
            if user_id is not None:
                cur = conn.execute(
                    "UPDATE watches SET active = 0 WHERE id = ? AND user_id = ? AND active = 1",
                    (watch_id, user_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE watches SET active = 0 WHERE id = ? AND active = 1",
                    (watch_id,),
                )
            return cur.rowcount > 0

    def deactivate_all_user_watches(self, user_id: int) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE watches SET active = 0 WHERE user_id = ? AND active = 1",
                (user_id,),
            )
            return cur.rowcount

    def expire_past_watches(self, today: date) -> list[Watch]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM watches WHERE active = 1 AND trip_date < ?",
                (today.isoformat(),),
            ).fetchall()
            expired = [self._row_to_watch(r) for r in rows]
            if expired:
                conn.execute(
                    "UPDATE watches SET active = 0 WHERE active = 1 AND trip_date < ?",
                    (today.isoformat(),),
                )
            return expired

    # --- Booking Profiles ---

    def get_profile(self, user_id: int) -> BookingProfile:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM booking_profiles WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row:
                return self._row_to_profile(row)
        return BookingProfile(
            user_id=user_id,
            phone="",
            stops={},
            default_seats=1,
            comment="",
            updated_at="",
        )

    def _upsert_profile(self, profile: BookingProfile) -> BookingProfile:
        now_iso = datetime.now(MINSK_TZ).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO booking_profiles (user_id, phone, stops_json, default_seats, comment, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    phone = excluded.phone,
                    stops_json = excluded.stops_json,
                    default_seats = excluded.default_seats,
                    comment = excluded.comment,
                    updated_at = excluded.updated_at
                """,
                (
                    profile.user_id,
                    profile.phone,
                    json.dumps(profile.stops, ensure_ascii=False),
                    max(1, min(3, int(profile.default_seats))),
                    profile.comment[:255],
                    now_iso,
                ),
            )
            row = conn.execute(
                "SELECT * FROM booking_profiles WHERE user_id = ?",
                (profile.user_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_profile(row)

    def set_profile_phone(self, user_id: int, phone: str) -> BookingProfile:
        profile = self.get_profile(user_id)
        profile.phone = phone
        return self._upsert_profile(profile)

    def set_profile_stop(
        self,
        user_id: int,
        direction: str,
        *,
        stop_s: str | None = None,
        stop_s2: str | None = None,
    ) -> BookingProfile:
        profile = self.get_profile(user_id)
        entry = dict(profile.stops.get(direction, {}))
        if stop_s is not None:
            entry["stop_s"] = stop_s
        if stop_s2 is not None:
            entry["stop_s2"] = stop_s2
        profile.stops[direction] = entry
        return self._upsert_profile(profile)

    def set_profile_seats(self, user_id: int, seats: int) -> BookingProfile:
        profile = self.get_profile(user_id)
        profile.default_seats = max(1, min(3, int(seats)))
        return self._upsert_profile(profile)

    def set_profile_comment(self, user_id: int, comment: str) -> BookingProfile:
        profile = self.get_profile(user_id)
        profile.comment = comment.strip()[:255]
        return self._upsert_profile(profile)
