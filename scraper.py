from __future__ import annotations

import asyncio
import html
import logging
import re
from dataclasses import dataclass
from datetime import date

import httpx

from config import DIRECTIONS, SITE_URL

logger = logging.getLogger(__name__)

_TABLE_RE = re.compile(
    r'<div\s+id=["\']refresh["\'][^>]*>.*?(<table\b.*?</table>)',
    re.IGNORECASE | re.DOTALL,
)
_ROW_SPLIT_RE = re.compile(
    r"<tr\b[^>]*class=['\"]?tr['\"]?[^>]*>",
    re.IGNORECASE,
)
_TD_OPEN_RE = re.compile(r"<td\b[^>]*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_ORDER_LINK_RE = re.compile(
    r"href=['\"]?(order\.php\?[^'\"\s>]+)['\"]?",
    re.IGNORECASE,
)
_ORDER_ID_RE = re.compile(r"(?:^|[?&])id=(\d+)", re.IGNORECASE)
_OPTION_RE = re.compile(
    r"<select\b[^>]*name=['\"]deriction['\"][^>]*>(.*?)</select>",
    re.IGNORECASE | re.DOTALL,
)
_OPTION_VAL_RE = re.compile(r"<option\b[^>]*value=['\"]([^'\"]+)['\"]", re.IGNORECASE)
_TIME_RE = re.compile(r"^\d{1,2}:\d{2}$")
_MORE_THAN_RE = re.compile(r"(?:более|больше)\s*(\d+)", re.IGNORECASE)
_INT_RE = re.compile(r"\d+")


class ScraperError(Exception):
    """Ошибка при получении или разборе расписания с stolica-express.by."""


@dataclass(frozen=True)
class Trip:
    key: str
    departure: str
    arrival: str
    seats_text: str
    seats_min: int
    can_book: bool
    trip_id: str | None = None

    def to_snapshot(self) -> dict[str, object]:
        return {
            "departure": self.departure,
            "arrival": self.arrival,
            "seats_text": self.seats_text,
            "seats_min": self.seats_min,
            "can_book": self.can_book,
            "trip_id": self.trip_id,
        }


def parse_seats_min(seats_text: str, can_book: bool) -> int:
    """Преобразует строку количества мест ('0', '1', '2', 'более 3') в числовой минимум."""
    cleaned = seats_text.strip().lower()
    m_more = _MORE_THAN_RE.search(cleaned)
    if m_more:
        return int(m_more.group(1)) + 1

    m_int = _INT_RE.search(cleaned)
    if m_int:
        return int(m_int.group(0))

    return 1 if can_book else 0


def _strip_tags(fragment: str) -> str:
    text = _TAG_RE.sub("", fragment)
    return html.unescape(text).strip()


def _extract_cells(row_html: str) -> list[str]:
    """Извлекает ячейки <td> из строки, корректно обрабатывая незакрытые <td>/<tr> на сайте."""
    matches = list(_TD_OPEN_RE.finditer(row_html))
    cells: list[str] = []
    for idx, match in enumerate(matches):
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(row_html)
        chunk = row_html[start:end]
        close_idx = chunk.lower().find("</td>")
        if close_idx != -1:
            chunk = chunk[:close_idx]
        else:
            tr_close = chunk.lower().find("</tr>")
            if tr_close != -1:
                chunk = chunk[:tr_close]
            table_close = chunk.lower().find("</table>")
            if table_close != -1:
                chunk = chunk[:table_close]
        cells.append(chunk)
    return cells


def parse_directions_html(page_html: str) -> list[str]:
    m = _OPTION_RE.search(page_html)
    if not m:
        return list(DIRECTIONS)
    options = [html.unescape(val).strip() for val in _OPTION_VAL_RE.findall(m.group(1))]
    return options if options else list(DIRECTIONS)


def parse_schedule_html(page_html: str) -> list[Trip]:
    """Парсит таблицу рейсов из HTML страницы stolica-express.by.

    На сайте у строк с 0 мест отсутствуют закрывающие теги </td></tr> перед следующим <tr>,
    поэтому разбор идёт по разделителю <tr ... class='tr'> внутри блока #refresh.
    """
    table_match = _TABLE_RE.search(page_html)
    if not table_match:
        raise ScraperError("Не найдена таблица расписания (#refresh table) на странице сайта.")

    table_html = table_match.group(1)
    parts = _ROW_SPLIT_RE.split(table_html)
    if len(parts) <= 1:
        return []

    trips: list[Trip] = []
    seen_counts: dict[str, int] = {}

    for raw_row in parts[1:]:
        cells = _extract_cells(raw_row)
        if len(cells) < 3:
            continue

        departure = _strip_tags(cells[0])
        arrival = _strip_tags(cells[1])
        seats_text = _strip_tags(cells[2])
        action_html = cells[3] if len(cells) >= 4 else ""

        if not _TIME_RE.match(departure):
            continue

        # Нормализуем время вида 5:40 -> 05:40
        if len(departure) == 4:
            departure = f"0{departure}"
        if _TIME_RE.match(arrival) and len(arrival) == 4:
            arrival = f"0{arrival}"

        link_match = _ORDER_LINK_RE.search(action_html)
        trip_id: str | None = None
        can_book = False
        if link_match:
            can_book = True
            id_match = _ORDER_ID_RE.search(link_match.group(1))
            if id_match:
                trip_id = id_match.group(1)
        elif "заказать" in _strip_tags(action_html).lower():
            can_book = True

        seats_min = parse_seats_min(seats_text, can_book=can_book)
        if seats_min == 0:
            can_book = False

        base_key = f"{departure}-{arrival}"
        count = seen_counts.get(base_key, 0) + 1
        seen_counts[base_key] = count
        key = base_key if count == 1 else f"{base_key}#{count}"

        trips.append(
            Trip(
                key=key,
                departure=departure,
                arrival=arrival,
                seats_text=seats_text or ("0" if not can_book else "?"),
                seats_min=seats_min,
                can_book=can_book,
                trip_id=trip_id,
            )
        )

    return trips


class StolicaExpressClient:
    """Асинхронный клиент для получения расписания и наличия мест на stolica-express.by."""

    def __init__(self, timeout_seconds: int = 15, max_retries: int = 2) -> None:
        self._timeout = httpx.Timeout(timeout_seconds, connect=min(10, timeout_seconds))
        self._max_retries = max_retries
        self._client: httpx.AsyncClient | None = None

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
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

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def fetch_trips(self, direction: str, trip_date: date) -> list[Trip]:
        if self._client is None:
            await self.start()
        assert self._client is not None

        payload = {
            "deriction": direction,  # На сайте именно опечатка 'deriction'
            "way_date": trip_date.strftime("%d-%m-%Y"),
        }

        last_exc: Exception | None = None
        for attempt in range(1, self._max_retries + 2):
            try:
                response = await self._client.post(SITE_URL, data=payload)
                response.raise_for_status()
                return parse_schedule_html(response.text)
            except (httpx.HTTPError, ScraperError) as exc:
                last_exc = exc
                logger.warning(
                    "Ошибка запроса расписания (%s %s), попытка %d/%d: %s",
                    direction,
                    trip_date.isoformat(),
                    attempt,
                    self._max_retries + 1,
                    exc,
                )
                if attempt <= self._max_retries:
                    await asyncio.sleep(1.5 * attempt)

        raise ScraperError(
            f"Не удалось получить расписание для {direction} на {trip_date.strftime('%d.%m.%Y')}: {last_exc}"
        ) from last_exc
