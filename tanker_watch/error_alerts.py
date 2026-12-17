from __future__ import annotations

from datetime import datetime
import logging
from queue import Empty, Full, Queue
import re
import threading
import time
from typing import Callable


TELEGRAM_TOKEN_PATTERN = re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")
MAX_DETAIL_LENGTH = 300
MAX_ERROR_KEYS = 256
ERROR_QUEUE_SIZE = 100


class TelegramErrorHandler(logging.Handler):
    """Forward application warnings to Telegram without blocking the camera loop."""

    def __init__(
        self,
        send_message: Callable[[str], int],
        *,
        enabled: Callable[[], bool],
        camera_name: str,
        cooldown_seconds: float = 60.0,
    ) -> None:
        super().__init__(level=logging.WARNING)
        self._send_message = send_message
        self._enabled = enabled
        self._camera_name = camera_name
        self._cooldown_seconds = cooldown_seconds
        self._queue: Queue[str | None] = Queue(maxsize=ERROR_QUEUE_SIZE)
        self._last_sent_at: dict[tuple[str, int, str], float] = {}
        self._state_lock = threading.Lock()
        self._accepting = True
        self._worker = threading.Thread(
            target=self._run,
            name="telegram-error-alerts",
            daemon=True,
        )
        self._worker.start()

    @staticmethod
    def _is_application_record(record: logging.LogRecord) -> bool:
        # Telegram cannot report its own network failures, and trying to do so
        # would recursively generate more Telegram errors.
        return record.name.startswith("tanker_watch") and not record.name.startswith(
            "tanker_watch.telegram"
        )

    def emit(self, record: logging.LogRecord) -> None:
        if not self._is_application_record(record):
            return
        try:
            if not self._enabled():
                return
            key = (record.name, record.levelno, record.getMessage())
            now = time.monotonic()
            with self._state_lock:
                if not self._accepting:
                    return
                cutoff = now - self._cooldown_seconds
                expired = [
                    stored_key
                    for stored_key, sent_at in self._last_sent_at.items()
                    if sent_at < cutoff
                ]
                for stored_key in expired:
                    del self._last_sent_at[stored_key]
                previous = self._last_sent_at.get(key)
                if previous is not None and now - previous < self._cooldown_seconds:
                    return
                if key not in self._last_sent_at and len(self._last_sent_at) >= MAX_ERROR_KEYS:
                    oldest = min(self._last_sent_at, key=self._last_sent_at.get)
                    del self._last_sent_at[oldest]
                self._last_sent_at[key] = now
                detail = " ".join(record.getMessage().split())
                detail = TELEGRAM_TOKEN_PATTERN.sub("<telegram-token-redacted>", detail)
                if len(detail) > MAX_DETAIL_LENGTH:
                    detail = detail[: MAX_DETAIL_LENGTH - 1].rstrip() + "…"
                timestamp = datetime.fromtimestamp(record.created).astimezone().strftime(
                    "%d.%m.%Y %H:%M"
                )
                message = (
                    f"⚠️ {detail or 'Неизвестная ошибка'}\n"
                    f"{self._camera_name} · {timestamp}"
                )
                try:
                    self._queue.put_nowait(message)
                except Full:
                    # A Telegram outage must not let pending warnings consume RAM.
                    self._last_sent_at.pop(key, None)
        except Exception:
            # A logging handler must never terminate the monitoring loop.
            self.handleError(record)

    def send_notice(self, message: str) -> bool:
        """Queue a one-off operational notice without blocking the camera loop."""
        if not self._enabled():
            return False
        detail = TELEGRAM_TOKEN_PATTERN.sub(
            "<telegram-token-redacted>",
            str(message).replace("\x00", "").strip(),
        )
        if not detail:
            return False
        with self._state_lock:
            if not self._accepting:
                return False
            try:
                self._queue.put_nowait(detail[:1000])
            except Full:
                return False
        return True

    def _run(self) -> None:
        while True:
            message = self._queue.get()
            try:
                if message is None:
                    return
                if self._enabled():
                    self._send_message(message)
            except Exception:
                # Do not log here: that could recurse through this handler.
                continue
            finally:
                self._queue.task_done()

    def close(self) -> None:
        with self._state_lock:
            if not self._accepting:
                super().close()
                return
            self._accepting = False
            while True:
                try:
                    self._queue.put_nowait(None)
                    break
                except Full:
                    try:
                        self._queue.get_nowait()
                        self._queue.task_done()
                    except Empty:
                        pass
        if self._worker.is_alive():
            self._worker.join(timeout=5.0)
        super().close()
