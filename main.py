from __future__ import annotations

import logging
import sys

from telegram import BotCommand, Update
from telegram.ext import Application, ApplicationBuilder

from booking import BookingManager
from config import load_settings
from handlers import BotHandlers
from monitor import SeatMonitor
from scraper import StolicaExpressClient
from sms_webhook import SmsWebhookServer
from storage import WatchStorage


def setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def main() -> None:
    settings = load_settings()
    setup_logging(settings.log_level)
    logger = logging.getLogger("main")

    storage = WatchStorage(settings.db_path)
    client = StolicaExpressClient(timeout_seconds=settings.request_timeout_seconds)
    runtime: dict[str, object] = {}

    async def post_init(app: Application) -> None:
        await client.start()
        await app.bot.set_my_commands(
            [
                BotCommand("start", "Главное меню"),
                BotCommand("watch", "Добавить отслеживание"),
                BotCommand("check", "Проверить места сейчас"),
                BotCommand("list", "Мои отслеживания"),
                BotCommand("profile", "Профиль автоброни и SMS"),
                BotCommand("help", "Справка"),
            ]
        )

        booking_manager: BookingManager = runtime["booking_manager"]  # type: ignore[assignment]

        monitor = SeatMonitor(
            bot=app.bot,
            storage=storage,
            client=client,
            booking_manager=booking_manager,
            check_interval_seconds=settings.check_interval_seconds,
        )
        monitor.start()
        runtime["monitor"] = monitor

        if settings.sms_webhook_enabled:
            webhook = SmsWebhookServer(
                host=settings.sms_webhook_host,
                port=settings.sms_webhook_port,
                secret=settings.sms_webhook_secret,
                booking_manager=booking_manager,
            )
            await webhook.start()
            runtime["webhook"] = webhook
        else:
            logger.info(
                "SMS-вебхук отключён (для включения задайте SMS_WEBHOOK_SECRET и порт SERVER_PORT/SMS_WEBHOOK_PORT)."
            )

        logger.info("Бот запущен и готов к работе.")

    async def post_shutdown(app: Application) -> None:
        webhook = runtime.get("webhook")
        if isinstance(webhook, SmsWebhookServer):
            await webhook.stop()
        monitor = runtime.get("monitor")
        if isinstance(monitor, SeatMonitor):
            await monitor.stop()
        booking_manager = runtime.get("booking_manager")
        if isinstance(booking_manager, BookingManager):
            await booking_manager.close_all()
        await client.close()
        logger.info("Бот корректно остановлен.")

    app = (
        ApplicationBuilder()
        .token(settings.bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    booking_manager = BookingManager(
        bot=app.bot,
        storage=storage,
        request_timeout_seconds=settings.request_timeout_seconds,
        sms_wait_timeout_seconds=settings.sms_wait_timeout_seconds,
    )
    runtime["booking_manager"] = booking_manager

    handlers = BotHandlers(
        settings=settings,
        storage=storage,
        client=client,
        booking_manager=booking_manager,
    )
    handlers.register(app)

    logger.info(
        "Запуск Telegram-бота (интервал проверки: %d сек., БД: %s)...",
        settings.check_interval_seconds,
        settings.db_path,
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
