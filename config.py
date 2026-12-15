from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

SITE_URL = "https://www.stolica-express.by/"
MINSK_TZ = ZoneInfo("Europe/Minsk")

# Порядок направлений соответствует <select name="deriction"> на сайте
DIRECTIONS: tuple[str, ...] = (
    "Любань-Минск",
    "Минск-Любань",
    "Любань-Слуцк",
    "Слуцк-Любань",
)

DIRECTION_LABELS: dict[str, str] = {
    "Любань-Минск": "Любань → Минск",
    "Минск-Любань": "Минск → Любань",
    "Любань-Слуцк": "Любань → Слуцк",
    "Слуцк-Любань": "Слуцк → Любань",
}

DISPATCHER_PHONES = (
    "+375 29 774-33-55",
    "+375 29 711-61-61",
)

# Резервные списки остановок посадки на случай, если в момент настройки профиля нет активных рейсов
DEFAULT_BOARDING_STOPS: dict[str, tuple[str, ...]] = {
    "Любань-Минск": (
        "«Журавинка»",
        "«Миллениум»",
        "Большая слива",
        "Васильково",
        "Весея",
        "Вокзал",
        "д. Таль",
        "Дубники",
        "Калита",
        "Колледж",
        "Костюки",
        "Ленина (д.119)",
        "Льнозавод",
        "Минимаркет",
        "Осовец",
        "Площадь",
        "поворот на Заболоть",
        "Поворот на Исерно",
        "поворот на Смольгово",
        "поворот на Юшковичи",
        "Погост",
        "Рабак",
        "Раковищи",
        "Рыбхоз",
        "Рынок",
        "Санаторий Рассвет",
        "Сорочи",
        "Уречье (Стела)",
        "Уречье д/с",
        "Уречье с/с",
        "Швейная фабрика",
    ),
    "Минск-Любань": (
        "АВ Центральный",
        "Неморшанский сад",
        "Сеница",
        "ст.м.Слуцкий гостинец",
    ),
    "Любань-Слуцк": (
        "Вокзал",
        "Площадь",
        "Рынок",
        "«Журавинка»",
        "«Миллениум»",
        "Уречье (Стела)",
    ),
    "Слуцк-Любань": (
        "Слуцк",
    ),
}

DEFAULT_DROPOFF_STOPS: dict[str, tuple[str, ...]] = {
    "Минск-Любань": (
        "Большая слива",
        "Васильково",
        "Весея",
        "д. Таль",
        "Дубники",
        "Калита",
        "Костюки",
        "Осовец",
        "поворот на Заболоть",
        "Поворот на Исерно",
        "поворот на Смольгово",
        "поворот на Юшковичи",
        "Погост",
        "Рабак",
        "Раковищи",
        "Санаторий Рассвет",
        "Сорочи",
        "Уречье д/с",
        "Уречье с/с",
        "Уречье(Стела)",
    ),
}


def _parse_int_env(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, value)


def _parse_allowed_users(raw: str) -> frozenset[int]:
    result: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            result.add(int(cleaned))
        except ValueError:
            continue
    return frozenset(result)


def _resolve_webhook_port() -> int:
    for env_name in ("SMS_WEBHOOK_PORT", "SERVER_PORT", "PORT"):
        raw = os.getenv(env_name, "").strip()
        if raw.isdigit():
            port = int(raw)
            if 1 <= port <= 65535:
                return port
    return 0


@dataclass(frozen=True)
class Settings:
    bot_token: str
    check_interval_seconds: int
    request_timeout_seconds: int
    max_watches_per_user: int
    db_path: Path
    allowed_user_ids: frozenset[int]
    log_level: str
    sms_webhook_host: str
    sms_webhook_port: int
    sms_webhook_secret: str
    sms_public_url: str
    sms_wait_timeout_seconds: int

    @property
    def sms_webhook_enabled(self) -> bool:
        return bool(self.sms_webhook_secret and self.sms_webhook_port > 0)


def load_settings() -> Settings:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError(
            "Не задана переменная окружения BOT_TOKEN. "
            "Укажите токен бота в файле .env или в настройках панели NobleHost."
        )

    db_raw = os.getenv("DB_PATH", "").strip()
    db_path = Path(db_raw) if db_raw else BASE_DIR / "data" / "bot.db"
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path

    return Settings(
        bot_token=bot_token,
        check_interval_seconds=_parse_int_env("CHECK_INTERVAL_SECONDS", default=30, minimum=10),
        request_timeout_seconds=_parse_int_env("REQUEST_TIMEOUT_SECONDS", default=15, minimum=5),
        max_watches_per_user=_parse_int_env("MAX_WATCHES_PER_USER", default=15, minimum=1),
        db_path=db_path,
        allowed_user_ids=_parse_allowed_users(os.getenv("ALLOWED_USER_IDS", "")),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        sms_webhook_host=os.getenv("SMS_WEBHOOK_HOST", "0.0.0.0").strip() or "0.0.0.0",
        sms_webhook_port=_resolve_webhook_port(),
        sms_webhook_secret=os.getenv("SMS_WEBHOOK_SECRET", "").strip(),
        sms_public_url=os.getenv("SMS_PUBLIC_URL", "").strip().rstrip("/"),
        sms_wait_timeout_seconds=_parse_int_env("SMS_WAIT_TIMEOUT_SECONDS", default=180, minimum=30),
    )
