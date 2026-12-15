from __future__ import annotations

import asyncio
import hmac
import json
import logging
from typing import Any
from urllib.parse import parse_qs, urlsplit

from booking import BookingManager, extract_sms_code

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 16 * 1024  # 16 KB достаточно для любого SMS-запроса


class SmsWebhookServer:
    """Лёгкий встроенный HTTP/1.1 сервер (без сторонних фреймворков) для приёма SMS с Android.

    Поддерживает:
      - GET /health -> 200 {"ok": true}
      - POST /sms (или /sms?token=SECRET) с JSON, x-www-form-urlencoded или text/plain
    Авторизация токеном:
      - заголовок X-Webhook-Token: <secret>
      - заголовок Authorization: Bearer <secret>
      - query-параметр ?token=<secret>
      - поле JSON/формы token=<secret>
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        secret: str,
        booking_manager: BookingManager,
    ) -> None:
        self._host = host
        self._port = port
        self._secret = secret
        self._booking_manager = booking_manager
        self._server: asyncio.AbstractServer | None = None

    @property
    def bound_port(self) -> int:
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self._port

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_connection,
            host=self._host,
            port=self._port,
        )
        logger.info(
            "SMS-вебхук запущен на http://%s:%d/sms",
            self._host,
            self.bound_port,
        )

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            logger.info("SMS-вебхук остановлен.")

    def _verify_token(self, provided: str) -> bool:
        if not provided or not self._secret:
            return False
        return hmac.compare_digest(provided.strip(), self._secret)

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            request_line_bytes = await asyncio.wait_for(reader.readline(), timeout=10)
            if not request_line_bytes:
                return
            request_line = request_line_bytes.decode("latin-1", errors="replace").strip()
            parts = request_line.split()
            if len(parts) < 2:
                await self._send_json(writer, 400, {"ok": False, "error": "bad_request"})
                return

            method, raw_target = parts[0].upper(), parts[1]
            headers: dict[str, str] = {}
            while True:
                line_bytes = await asyncio.wait_for(reader.readline(), timeout=10)
                if not line_bytes or line_bytes in (b"\r\n", b"\n"):
                    break
                line = line_bytes.decode("latin-1", errors="replace").strip()
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_length = 0
            if "content-length" in headers:
                try:
                    content_length = int(headers["content-length"])
                except ValueError:
                    await self._send_json(writer, 400, {"ok": False, "error": "invalid_content_length"})
                    return
                if content_length < 0 or content_length > MAX_BODY_BYTES:
                    await self._send_json(writer, 413, {"ok": False, "error": "payload_too_large"})
                    return

            body_bytes = b""
            if content_length > 0:
                body_bytes = await asyncio.wait_for(reader.readexactly(content_length), timeout=10)

            parsed_url = urlsplit(raw_target)
            path = parsed_url.path.rstrip("/") or "/"
            query_params = {k: v[0] for k, v in parse_qs(parsed_url.query).items() if v}

            if method == "GET" and path in ("/", "/health"):
                await self._send_json(writer, 200, {"ok": True, "service": "stolica-sms-webhook"})
                return

            if path != "/sms" or method not in ("POST", "GET"):
                await self._send_json(writer, 404, {"ok": False, "error": "not_found"})
                return

            payload = self._parse_payload(
                body_bytes=body_bytes,
                content_type=headers.get("content-type", ""),
                query_params=query_params,
            )

            # Проверяем секретный токен
            auth_header = headers.get("authorization", "")
            bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
            token = (
                headers.get("x-webhook-token", "")
                or bearer
                or query_params.get("token", "")
                or str(payload.get("token", ""))
            )
            if not self._verify_token(token):
                logger.warning("Отклонён запрос на /sms: неверный токен.")
                await self._send_json(writer, 401, {"ok": False, "error": "unauthorized"})
                return

            sms_text = str(
                payload.get("code")
                or payload.get("text")
                or payload.get("message")
                or payload.get("body")
                or payload.get("sms")
                or payload.get("msg")
                or ""
            ).strip()
            sender = str(payload.get("sender") or payload.get("from") or "").strip()

            user_id: int | None = None
            raw_uid = payload.get("user_id") or query_params.get("user_id")
            if raw_uid is not None and str(raw_uid).strip().isdigit():
                user_id = int(str(raw_uid).strip())

            code = extract_sms_code(sms_text)
            if not code:
                logger.info("Получено SMS на /sms, но код не найден (sender=%s).", sender)
                await self._send_json(writer, 200, {"ok": False, "status": "no_code_found"})
                return

            status, _ = await self._booking_manager.submit_sms_code(
                code=code,
                user_id=user_id,
                source="webhook",
                raw_text=sms_text,
                sender=sender,
            )
            logger.info("Webhook /sms обработан: status=%s, sender=%s", status, sender)
            await self._send_json(writer, 200, {"ok": True, "status": status, "code": code})

        except asyncio.TimeoutError:
            pass
        except Exception:
            logger.exception("Ошибка обработки HTTP-запроса в SMS-вебхуке.")
            try:
                await self._send_json(writer, 500, {"ok": False, "error": "internal_error"})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    def _parse_payload(
        *,
        body_bytes: bytes,
        content_type: str,
        query_params: dict[str, str],
    ) -> dict[str, Any]:
        result: dict[str, Any] = dict(query_params)
        if not body_bytes:
            return result

        body_text = body_bytes.decode("utf-8", errors="replace").strip()
        if not body_text:
            return result

        ct = content_type.lower()
        if "application/json" in ct or body_text.startswith("{"):
            try:
                parsed = json.loads(body_text)
                if isinstance(parsed, dict):
                    result.update(parsed)
                    return result
            except json.JSONDecodeError:
                pass

        if "application/x-www-form-urlencoded" in ct or ("=" in body_text and "\n" not in body_text):
            form = parse_qs(body_text, keep_blank_values=True)
            if form:
                for k, vals in form.items():
                    if vals:
                        result[k] = vals[0]
                return result

        result["text"] = body_text
        return result

    @staticmethod
    async def _send_json(
        writer: asyncio.StreamWriter,
        status_code: int,
        data: dict[str, Any],
    ) -> None:
        reason = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            404: "Not Found",
            413: "Payload Too Large",
            500: "Internal Server Error",
        }.get(status_code, "OK")
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        head = (
            f"HTTP/1.1 {status_code} {reason}\r\n"
            f"Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("latin-1")
        writer.write(head + payload)
        await writer.drain()
