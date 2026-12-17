from __future__ import annotations

import csv
import io
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Sequence

import requests

from tanker_watch import __version__
from tanker_watch.security import SlidingWindowRateLimiter
from tanker_watch.subscribers import (
    SubscriberBlockedError,
    SubscriberCapacityError,
    SubscriberStore,
)


LOG = logging.getLogger(__name__)
DEVELOPMENT_DISCLAIMER = "🧪 Сервис ещё в разработке и может галлюцинировать."
ACCESS_NOTICE = "🔐 Для предоставления доступа новым пользователям обратитесь к владельцу бота."
BOT_DISCLAIMER = f"{DEVELOPMENT_DISCLAIMER}\n{ACCESS_NOTICE}"
MAX_SAFE_TEXT_CHARS = 3800
MAX_TELEGRAM_RESPONSE_BYTES = 2 * 1024 * 1024
TELEGRAM_TOKEN_PATTERN = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{20,100}")


def with_disclaimer(text: str) -> str:
    """Append the standard notice once to bot-authored text and captions."""
    clean = str(text).replace("\x00", "").rstrip()
    if clean.endswith(BOT_DISCLAIMER):
        return clean[:4096]
    available = MAX_SAFE_TEXT_CHARS - len(BOT_DISCLAIMER) - 2
    return f"{clean[:available].rstrip()}\n\n{BOT_DISCLAIMER}"


class TelegramAPIError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class TelegramAPI:
    def __init__(self, token: str, timeout: float = 20.0) -> None:
        if TELEGRAM_TOKEN_PATTERN.fullmatch(token) is None:
            raise ValueError("Некорректный формат TELEGRAM_BOT_TOKEN")
        self._base_url = f"https://api.telegram.org/bot{token}"
        self._timeout = timeout
        self._session = requests.Session()
        # Telegram is reachable through the Windows HTTPS proxy on this host.
        # requests still validates Telegram's TLS certificate through CONNECT.
        self._session.trust_env = True
        self._session.headers.update({"User-Agent": f"TankerWatch/{__version__}"})

    def close(self) -> None:
        self._session.close()

    def _post(self, method: str, *, request_timeout: float | None = None, **kwargs: object) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                response = self._session.post(
                    f"{self._base_url}/{method}",
                    timeout=request_timeout or self._timeout,
                    allow_redirects=False,
                    **kwargs,
                )
                content_length = response.headers.get("Content-Length")
                if content_length and int(content_length) > MAX_TELEGRAM_RESPONSE_BYTES:
                    raise TelegramAPIError("Telegram response is too large", response.status_code)
                if len(response.content) > MAX_TELEGRAM_RESPONSE_BYTES:
                    raise TelegramAPIError("Telegram response is too large", response.status_code)
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise TelegramAPIError(
                        f"Telegram returned non-JSON response for {method}", response.status_code
                    ) from exc
                if not response.ok or not payload.get("ok"):
                    description = str(payload.get("description", "request rejected"))[:300]
                    error = TelegramAPIError(
                        f"Telegram API rejected {method}: {description}", response.status_code
                    )
                    if response.status_code < 500 and response.status_code != 429:
                        raise error
                    raise requests.RequestException(str(error))
                return payload
            except TelegramAPIError:
                raise
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                if attempt < 3:
                    LOG.warning("Ошибка Telegram (%d/3): %s", attempt, type(exc).__name__)
                    time.sleep(2 ** (attempt - 1))
        error_name = type(last_error).__name__ if last_error else "unknown error"
        raise TelegramAPIError(f"Telegram request failed after 3 attempts: {error_name}") from last_error

    def get_me(self) -> dict[str, Any]:
        return dict(self._post("getMe").get("result", {}))

    def set_commands(self) -> None:
        commands = [
            {"command": "start", "description": "Регистрация или справка"},
            {"command": "status", "description": "Проверить подписку"},
            {"command": "health", "description": "Состояние сервиса и версия"},
            {"command": "stop", "description": "Отключить уведомления"},
        ]
        self._post("setMyCommands", json={"commands": commands})

    def get_updates(self, offset: int | None, poll_timeout: int = 20) -> list[dict[str, Any]]:
        data: dict[str, object] = {
            "timeout": poll_timeout,
            "limit": 100,
            "allowed_updates": ["message", "edited_message"],
        }
        if offset is not None:
            data["offset"] = offset
        payload = self._post(
            "getUpdates",
            json=data,
            request_timeout=max(self._timeout, poll_timeout + 5),
        )
        result = payload.get("result", [])
        return result if isinstance(result, list) else []

    @staticmethod
    def _message_id(payload: dict[str, Any], method: str) -> int:
        result = payload.get("result")
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            raise TelegramAPIError(f"Telegram {method} returned no message_id")
        return message_id

    def send_message(self, chat_id: int, text: str) -> int:
        payload = self._post(
            "sendMessage",
            data={"chat_id": chat_id, "text": with_disclaimer(text)},
        )
        return self._message_id(payload, "sendMessage")

    def send_document(
        self,
        chat_id: int,
        content: bytes,
        filename: str,
        caption: str,
    ) -> int:
        payload = self._post(
            "sendDocument",
            data={"chat_id": chat_id, "caption": with_disclaimer(caption)},
            files={"document": (filename, content, "text/csv")},
        )
        return self._message_id(payload, "sendDocument")

    def copy_message(self, chat_id: int, from_chat_id: int, message_id: int) -> int:
        """Copy an operator message verbatim and return the new Telegram message ID."""
        payload = self._post(
            "copyMessage",
            data={
                "chat_id": chat_id,
                "from_chat_id": from_chat_id,
                "message_id": message_id,
            },
        )
        result = payload.get("result")
        copied_message_id = result.get("message_id") if isinstance(result, dict) else None
        if not isinstance(copied_message_id, int):
            raise TelegramAPIError("Telegram copyMessage returned no message_id")
        return copied_message_id

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        entities: object = None,
    ) -> None:
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
        }
        if isinstance(entities, list):
            payload["entities"] = entities
        self._post("editMessageText", json=payload)

    def edit_message_caption(
        self,
        chat_id: int,
        message_id: int,
        caption: str,
        caption_entities: object = None,
    ) -> None:
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "caption": caption,
        }
        if isinstance(caption_entities, list):
            payload["caption_entities"] = caption_entities
        self._post("editMessageCaption", json=payload)

    def delete_message(self, chat_id: int, message_id: int) -> None:
        self._post(
            "deleteMessage",
            data={"chat_id": chat_id, "message_id": message_id},
        )

    def send_photo(self, chat_id: int, jpeg: bytes, caption: str, filename: str = "tanker.jpg") -> int:
        payload = self._post(
            "sendPhoto",
            data={"chat_id": chat_id, "caption": with_disclaimer(caption)},
            files={"photo": (filename, jpeg, "image/jpeg")},
        )
        return self._message_id(payload, "sendPhoto")

    def send_media_group(
        self,
        chat_id: int,
        photos: Sequence[tuple[str, bytes]],
        caption: str,
    ) -> list[int]:
        """Send 2–10 photos as one grouped Telegram album."""
        if not 2 <= len(photos) <= 10:
            raise ValueError("Telegram media groups require 2 to 10 photos")
        media_items = []
        files: dict[str, tuple[str, bytes, str]] = {}
        for index, (filename, jpeg) in enumerate(photos):
            attachment = f"photo{index}"
            item = {"type": "photo", "media": f"attach://{attachment}"}
            if index == 0:
                item["caption"] = with_disclaimer(caption)
            media_items.append(item)
            files[attachment] = (filename, jpeg, "image/jpeg")
        media = json.dumps(media_items, ensure_ascii=False)
        payload = self._post(
            "sendMediaGroup",
            data={"chat_id": chat_id, "media": media},
            files=files,
        )
        result = payload.get("result")
        if not isinstance(result, list):
            raise TelegramAPIError("Telegram sendMediaGroup returned no messages")
        message_ids = [
            item.get("message_id") if isinstance(item, dict) else None
            for item in result
        ]
        if (
            len(message_ids) != len(photos)
            or any(not isinstance(message_id, int) or isinstance(message_id, bool) for message_id in message_ids)
        ):
            raise TelegramAPIError("Telegram sendMediaGroup returned invalid message IDs")
        return [int(message_id) for message_id in message_ids]


def build_users_csv(rows: Sequence[tuple[str, str, str, str, bool, bool]]) -> bytes:
    """Build an Excel-friendly UTF-8 CSV while deliberately excluding chat IDs."""
    def safe_cell(value: object) -> str:
        clean = str(value).replace("\x00", "").replace("\r", " ").replace("\n", " ")
        if clean.lstrip().startswith(("=", "+", "-", "@")):
            clean = "'" + clean
        return clean[:256]

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("user_key", "username", "first_name", "registered_at", "active", "blocked"))
    for user_key, username, first_name, registered_at, active, blocked in rows:
        writer.writerow(
            (
                safe_cell(user_key),
                safe_cell(username),
                safe_cell(first_name),
                safe_cell(registered_at),
                "yes" if active else "no",
                "yes" if blocked else "no",
            )
        )
    return output.getvalue().encode("utf-8-sig")


class RegistrationBot:
    MAX_FAILED_ATTEMPTS = 5
    ATTEMPT_WINDOW_SECONDS = 15 * 60
    BLOCK_SECONDS = 15 * 60
    MAX_ACCESS_CODE_LENGTH = 128

    def __init__(
        self,
        api: TelegramAPI,
        store: SubscriberStore,
        access_code_hash: str = "",
        health_provider: Callable[[], str] | None = None,
        availability_callback: Callable[[bool], None] | None = None,
    ) -> None:
        self.api = api
        self.store = store
        # Kept in the signature so existing service launchers remain compatible.
        # Shared registration secrets are intentionally no longer accepted.
        del access_code_hash
        self._health_provider = health_provider or (
            lambda: f"✅ Сервис работает\nВерсия: {__version__}"
        )
        self._availability_callback = availability_callback
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="telegram-registration", daemon=True)
        self._inbound_limiter = SlidingWindowRateLimiter(30, 60, max_keys=4096)
        self._verification_limiter = SlidingWindowRateLimiter(30, 60, max_keys=1)
        self._broadcast_limiter = SlidingWindowRateLimiter(10, 60, max_keys=4)
        self._notice_limiter = SlidingWindowRateLimiter(1, 60, max_keys=4096)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=3)
        close = getattr(self.api, "close", None)
        if callable(close):
            close()

    def _report_availability(self, available: bool) -> None:
        if self._availability_callback is None:
            return
        try:
            self._availability_callback(available)
        except Exception:
            LOG.exception("Не удалось обновить состояние подключения Telegram")

    @staticmethod
    def _content_kind(message: dict[str, Any]) -> str:
        if isinstance(message.get("text"), str):
            return "text"
        return "none"

    def _remember_bot_group(self, messages: Sequence[tuple[int, int]]) -> None:
        try:
            self.store.save_bot_message_group(messages)
        except Exception:
            # Delivery already succeeded; audit bookkeeping must never break the bot loop.
            LOG.exception("Не удалось сохранить связь отправленных сообщений Telegram")

    def _send_bot_message(self, chat_id: int, text: str) -> None:
        message_id = self.api.send_message(chat_id, text)
        if isinstance(message_id, int) and not isinstance(message_id, bool):
            self._remember_bot_group(((chat_id, message_id),))

    def _delete_owner_reply(self, message: dict[str, Any]) -> None:
        chat = message.get("chat")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        reply = message.get("reply_to_message")
        replied_message_id = reply.get("message_id") if isinstance(reply, dict) else None
        if (
            not isinstance(chat_id, int)
            or isinstance(chat_id, bool)
            or not isinstance(replied_message_id, int)
            or isinstance(replied_message_id, bool)
        ):
            if isinstance(chat_id, int) and not isinstance(chat_id, bool):
                self.api.send_message(chat_id, "⚠️ Ответьте командой /delete на сообщение бота.")
            return
        targets = self.store.bot_message_group(chat_id, replied_message_id)
        if not targets:
            self.api.send_message(
                chat_id,
                "⚠️ Не удалось найти копии сообщения. Можно удалять только сообщения, отправленные после обновления и не старше 47 часов.",
            )
            return
        recipient_count = len({target_chat_id for target_chat_id, _ in targets})
        # Delete remote copies first. If Telegram is temporarily unavailable, the
        # owner's replied-to message remains in place so the same command can be retried.
        targets = sorted(targets, key=lambda target: target[0] == chat_id)
        deleted = 0
        retryable_failure = False
        for target_chat_id, target_message_id in targets:
            try:
                self.api.delete_message(target_chat_id, target_message_id)
                deleted += 1
            except TelegramAPIError as exc:
                LOG.warning(
                    "Не удалось удалить сообщение Telegram chat_id=%s message_id=%s: %s",
                    target_chat_id,
                    target_message_id,
                    exc,
                )
                if exc.status_code == 403:
                    self.store.deactivate(target_chat_id)
                if exc.status_code not in {400, 403}:
                    retryable_failure = True
                    break
        if retryable_failure:
            self.api.send_message(chat_id, "⚠️ Telegram временно не выполнил удаление. Повторите команду позже.")
            return
        self.store.forget_bot_message_group(chat_id, replied_message_id)

        # Telegram may reject deletion of an incoming private message. The attempt is
        # still useful when platform permissions allow it, and failure stays invisible.
        command_message_id = message.get("message_id")
        if isinstance(command_message_id, int) and not isinstance(command_message_id, bool):
            try:
                self.api.delete_message(chat_id, command_message_id)
            except TelegramAPIError:
                pass
        LOG.info("Владелец удалил сообщений Telegram: %d/%d", deleted, len(targets))
        self.api.send_message(
            chat_id,
            f"✅ Уведомление удалено у {recipient_count} пользователей.",
        )

    def _broadcast_owner_message(self, message: dict[str, Any]) -> None:
        if self._content_kind(message) != "text":
            return
        source_chat = message.get("chat")
        source_chat_id = source_chat.get("id") if isinstance(source_chat, dict) else None
        source_message_id = message.get("message_id")
        if not isinstance(source_chat_id, int) or not isinstance(source_message_id, int):
            return
        copies: dict[int, int] = {}
        for target_chat_id in self.store.active_chat_ids():
            try:
                copies[target_chat_id] = self.api.send_message(
                    target_chat_id,
                    str(message["text"]),
                )
            except TelegramAPIError as exc:
                LOG.error(
                    "Не удалось скопировать сообщение владельца chat_id=%s: %s",
                    target_chat_id,
                    exc,
                )
                if exc.status_code in {400, 403}:
                    self.store.deactivate(target_chat_id)
        if copies:
            self.store.save_broadcast_copies(
                source_chat_id,
                source_message_id,
                copies,
                self._content_kind(message),
            )
            self._remember_bot_group(tuple(copies.items()))

    def _synchronize_owner_edit(self, message: dict[str, Any]) -> None:
        source_chat = message.get("chat")
        source_chat_id = source_chat.get("id") if isinstance(source_chat, dict) else None
        source_message_id = message.get("message_id")
        if not isinstance(source_chat_id, int) or not isinstance(source_message_id, int):
            return
        stored = self.store.broadcast_copies(source_chat_id, source_message_id)
        if stored is None:
            return
        copies, stored_kind = stored
        current_kind = self._content_kind(message)
        if stored_kind != "text" or current_kind != "text":
            return
        for target_chat_id, target_message_id in copies.items():
            if not self.store.is_active(target_chat_id):
                continue
            try:
                self.api.edit_message_text(
                    target_chat_id,
                    target_message_id,
                    with_disclaimer(str(message["text"])),
                    message.get("entities"),
                )
            except TelegramAPIError as exc:
                LOG.error(
                    "Не удалось обновить копию сообщения chat_id=%s: %s",
                    target_chat_id,
                    exc,
                )
                if exc.status_code in {400, 403}:
                    self.store.deactivate(target_chat_id)

    def handle_update(self, update: dict[str, Any]) -> None:
        edited_message = update.get("edited_message")
        is_edited = isinstance(edited_message, dict)
        message = edited_message if is_edited else update.get("message")
        if not isinstance(message, dict):
            return
        chat = message.get("chat")
        sender = message.get("from")
        if not isinstance(chat, dict) or not isinstance(sender, dict):
            return
        chat_id_raw = chat.get("id")
        if not isinstance(chat_id_raw, int) or isinstance(chat_id_raw, bool):
            return
        chat_id = chat_id_raw
        if chat.get("type") != "private":
            return
        if not 0 < chat_id < 2**63:
            return
        if sender.get("id") != chat_id or sender.get("is_bot") is True:
            return
        if not self._inbound_limiter.allow(chat_id):
            return

        text = message.get("text")
        text = text.strip() if isinstance(text, str) else ""
        command = text.split(maxsplit=1)[0].split("@", 1)[0].casefold() if text.startswith("/") else ""
        is_active = self.store.is_active(chat_id)
        is_blocked = self.store.is_blocked(chat_id)
        is_owner = chat_id == self.store.first_registered_chat_id()

        if is_edited:
            if is_active and is_owner:
                self._synchronize_owner_edit(message)
            return

        # Intentionally undocumented. For every non-owner this command is a silent no-op.
        if command == "/delete":
            if is_owner:
                self._delete_owner_reply(message)
            return

        if is_blocked:
            if self._notice_limiter.allow(f"blocked:{chat_id}"):
                self._send_bot_message(chat_id, "⛔ Доступ заблокирован администратором.")
            return

        if command in {"/start", "/help"}:
            if is_active:
                self._send_bot_message(chat_id, "✅ Вы зарегистрированы и будете получать уведомления.")
            else:
                self._send_bot_message(chat_id, "Введите одноразовый код доступа одним сообщением.")
            return
        if command == "/status":
            status = (
                "✅ Подписка активна."
                if is_active
                else "⛔ Вы не зарегистрированы. Получите у администратора одноразовый код."
            )
            self._send_bot_message(chat_id, status)
            return
        if command in {"/health", "/wealth"}:
            if not is_active:
                self._send_bot_message(
                    chat_id,
                    "⛔ Команда доступна только зарегистрированным пользователям.",
                )
                return
            try:
                health = self._health_provider()
            except Exception:
                LOG.exception("Не удалось сформировать статус сервиса")
                health = f"⚠️ Статус временно недоступен\nВерсия: {__version__}"
            self._send_bot_message(chat_id, health)
            return
        if command in {"/stop", "/unsubscribe"}:
            self.store.deactivate(chat_id)
            self._send_bot_message(
                chat_id,
                "Уведомления отключены. Для повторной регистрации потребуется новый одноразовый код.",
            )
            return
        if is_active and is_owner and not command:
            if isinstance(message.get("text"), str):
                if not self._broadcast_limiter.allow(chat_id):
                    if self._notice_limiter.allow(f"broadcast:{chat_id}"):
                        self._send_bot_message(
                            chat_id,
                            "Слишком много сообщений для рассылки. Повторите через минуту.",
                        )
                    return
                self._broadcast_owner_message(message)
            return
        if is_active:
            self._send_bot_message(chat_id, "Вы уже зарегистрированы. Команда /stop отключает уведомления.")
            return
        if not text:
            self._send_bot_message(chat_id, "Отправьте одноразовый код текстовым сообщением.")
            return

        now = time.time()
        if self.store.registration_is_blocked(chat_id, now):
            self._send_bot_message(chat_id, "Слишком много попыток. Повторите через 15 минут.")
            return
        can_verify = (
            len(text) <= self.MAX_ACCESS_CODE_LENGTH
            and self._verification_limiter.allow("global")
        )
        registered = False
        if can_verify:
            try:
                registered = self.store.register_with_invitation_code(
                    text,
                    chat_id,
                    str(sender.get("username")) if sender.get("username") else None,
                    str(sender.get("first_name")) if sender.get("first_name") else None,
                )
            except SubscriberBlockedError:
                self._send_bot_message(chat_id, "⛔ Доступ заблокирован администратором.")
                return
            except SubscriberCapacityError:
                LOG.error("Достигнут безопасный предел числа Telegram-пользователей")
                self._send_bot_message(chat_id, "Регистрация временно недоступна.")
                return
        if registered:
            self.store.clear_registration_failures(chat_id)
            self._send_bot_message(
                chat_id,
                "✅ Регистрация завершена. Код погашен и больше не может быть использован.",
            )
            LOG.info("Зарегистрирован новый Telegram-пользователь: chat_id=%s", chat_id)
            return

        blocked = self.store.record_registration_failure(
            chat_id,
            max_attempts=self.MAX_FAILED_ATTEMPTS,
            window_seconds=self.ATTEMPT_WINDOW_SECONDS,
            block_seconds=self.BLOCK_SECONDS,
            now=now,
        )
        self._send_bot_message(
            chat_id,
            (
                "Слишком много попыток. Повторите через 15 минут."
                if blocked
                else "Неверный код."
            ),
        )

    def _run(self) -> None:
        offset = self.store.telegram_update_offset()
        while not self._stop.is_set():
            try:
                updates = self.api.get_updates(offset)
                self._report_availability(True)
                for update in updates:
                    update_id = update.get("update_id")
                    if (
                        not isinstance(update_id, int)
                        or isinstance(update_id, bool)
                        or update_id < 0
                    ):
                        continue
                    if offset is not None and update_id < offset:
                        continue
                    # Persist before side effects: after a crash an operator
                    # broadcast is never replayed to every subscriber.
                    offset = update_id + 1
                    self.store.advance_telegram_update_offset(offset)
                    try:
                        self.handle_update(update)
                    except Exception:
                        LOG.exception("Не удалось обработать сообщение Telegram")
            except Exception:
                self._report_availability(False)
                if not self._stop.is_set():
                    LOG.exception("Ошибка long polling Telegram; повтор через 5 секунд")
                    self._stop.wait(5)


class TelegramService:
    def __init__(
        self,
        token: str,
        access_code_hash: str,
        subscribers_db: Path,
        timeout: float = 20.0,
        health_provider: Callable[[], str] | None = None,
        owner_username: str = "",
    ) -> None:
        self.store = SubscriberStore(subscribers_db)
        if owner_username and not self.store.set_owner_by_username(owner_username):
            LOG.warning("Пользователь-владелец @%s пока не найден в базе", owner_username)
        self._send_api = TelegramAPI(token, timeout)
        self._available = threading.Event()
        self._commands_configured = threading.Event()
        self._commands_lock = threading.Lock()
        self._registration = RegistrationBot(
            TelegramAPI(token, timeout),
            self.store,
            access_code_hash,
            health_provider,
            self._on_registration_availability,
        )
        self._send_lock = threading.Lock()
        self._started = False

    def get_me(self) -> dict[str, Any]:
        return self._send_api.get_me()

    @property
    def available(self) -> bool:
        return self._available.is_set()

    def _remember_bot_group(self, messages: Sequence[tuple[int, int]]) -> None:
        if not messages:
            return
        try:
            self.store.save_bot_message_group(messages)
        except Exception:
            # The Telegram delivery already happened; bookkeeping is deliberately non-fatal.
            LOG.exception("Не удалось сохранить связь отправленных сообщений Telegram")

    def _configure_commands_once(self) -> None:
        if self._commands_configured.is_set():
            return
        with self._commands_lock:
            if self._commands_configured.is_set():
                return
            try:
                with self._send_lock:
                    self._send_api.set_commands()
            except TelegramAPIError as exc:
                LOG.warning("Не удалось обновить команды Telegram; повторю после восстановления связи: %s", exc)
                return
            self._commands_configured.set()

    def _on_registration_availability(self, available: bool) -> None:
        if available:
            self._available.set()
            self._configure_commands_once()
        else:
            self._available.clear()

    def start(self) -> dict[str, Any]:
        if self._started:
            return {}
        self._registration.start()
        self._started = True
        try:
            identity = self.get_me()
        except TelegramAPIError as exc:
            LOG.warning(
                "Telegram недоступен при запуске; камера и панель продолжат работу, "
                "бот переподключится в фоне: %s",
                exc,
            )
            return {}
        self._available.set()
        self._configure_commands_once()
        LOG.info(
            "Telegram-бот @%s запущен; подписчиков: %d",
            identity.get("username", "?"),
            self.store.active_count(),
        )
        return identity

    def close(self) -> None:
        if self._started:
            self._registration.close()
            self._started = False
        self._available.clear()
        self._send_api.close()

    def send_message_to_all(self, text: str) -> int:
        with self._send_lock:
            sent = 0
            messages: list[tuple[int, int]] = []
            for chat_id in self.store.active_chat_ids():
                try:
                    message_id = self._send_api.send_message(chat_id, text)
                    if isinstance(message_id, int) and not isinstance(message_id, bool):
                        messages.append((chat_id, message_id))
                    sent += 1
                except TelegramAPIError as exc:
                    LOG.error("Не удалось отправить сообщение chat_id=%s: %s", chat_id, exc)
                    if exc.status_code in {400, 403}:
                        self.store.deactivate(chat_id)
            self._remember_bot_group(messages)
            return sent

    def send_message_to_first(self, text: str) -> int:
        """Send a technical message only to the earliest registered active user."""
        with self._send_lock:
            chat_id = self.store.first_active_chat_id()
            if chat_id is None:
                return 0
            try:
                message_id = self._send_api.send_message(chat_id, text)
                if isinstance(message_id, int) and not isinstance(message_id, bool):
                    self._remember_bot_group(((chat_id, message_id),))
                return 1
            except TelegramAPIError as exc:
                LOG.error("Не удалось отправить системное сообщение chat_id=%s: %s", chat_id, exc)
                if exc.status_code in {400, 403}:
                    self.store.deactivate(chat_id)
                return 0

    def send_photo(self, jpeg: bytes, caption: str) -> int:
        return self.send_photos(jpeg, None, caption)

    def send_photos(self, annotated_jpeg: bytes, raw_jpeg: bytes | None, caption: str) -> int:
        """Send one logical event as an annotated photo and optional raw photo."""
        if raw_jpeg is not None:
            return self.send_frame_pairs(((annotated_jpeg, raw_jpeg),), caption)
        with self._send_lock:
            recipients = self.store.active_chat_ids()
            if not recipients:
                LOG.warning("Нет зарегистрированных получателей; событие сохранено только локально")
                return 0
            sent = 0
            messages: list[tuple[int, int]] = []
            for chat_id in recipients:
                try:
                    message_id = self._send_api.send_photo(
                        chat_id,
                        annotated_jpeg,
                        caption,
                        filename="tanker-annotated.jpg",
                    )
                    if isinstance(message_id, int) and not isinstance(message_id, bool):
                        messages.append((chat_id, message_id))
                    sent += 1
                except TelegramAPIError as exc:
                    LOG.error("Не удалось отправить фото chat_id=%s: %s", chat_id, exc)
                    if exc.status_code in {400, 403}:
                        self.store.deactivate(chat_id)
            if sent == 0:
                raise TelegramAPIError("Не удалось доставить фото ни одному получателю")
            self._remember_bot_group(messages)
            return sent

    def send_frame_pairs(
        self,
        frame_pairs: Sequence[tuple[bytes, bytes]],
        caption: str,
    ) -> int:
        """Send annotated/raw pairs from consecutive frames in one album."""
        if not frame_pairs or len(frame_pairs) > 5:
            raise ValueError("An event must contain 1 to 5 annotated/raw frame pairs")
        photos: list[tuple[str, bytes]] = []
        for index, (annotated_jpeg, raw_jpeg) in enumerate(frame_pairs, start=1):
            photos.extend(
                (
                    (f"frame-{index}-annotated.jpg", annotated_jpeg),
                    (f"frame-{index}-raw.jpg", raw_jpeg),
                )
            )
        with self._send_lock:
            recipients = self.store.active_chat_ids()
            if not recipients:
                LOG.warning("Нет зарегистрированных получателей; событие сохранено только локально")
                return 0
            sent = 0
            messages: list[tuple[int, int]] = []
            for chat_id in recipients:
                try:
                    message_ids = self._send_api.send_media_group(chat_id, photos, caption)
                    if isinstance(message_ids, list):
                        messages.extend(
                            (chat_id, message_id)
                            for message_id in message_ids
                            if isinstance(message_id, int) and not isinstance(message_id, bool)
                        )
                    sent += 1
                except TelegramAPIError as exc:
                    LOG.error("Не удалось отправить альбом chat_id=%s: %s", chat_id, exc)
                    if exc.status_code in {400, 403}:
                        self.store.deactivate(chat_id)
            if sent == 0:
                raise TelegramAPIError("Не удалось доставить альбом ни одному получателю")
            self._remember_bot_group(messages)
            return sent

    def __enter__(self) -> "TelegramService":
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
