from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
from typing import Iterator

import cv2
import numpy as np


REPORT_RETENTION = timedelta(hours=48)
MAX_REPORT_ENTRIES = 2000
MIN_SAVE_INTERVAL_SECONDS = 0.5
STATIC_HEARTBEAT_SECONDS = 30.0
MIN_HASH_DISTANCE = 6
DATABASE_LOCK_RETRY_DELAYS = (0.0, 0.05, 0.2)


LOG = logging.getLogger(__name__)


class SecondStageReportStore:
    """Bounded 48-hour audit trail for candidates evaluated by CLIP."""

    def __init__(
        self,
        path: Path,
        *,
        max_entries: int = MAX_REPORT_ENTRIES,
        min_save_interval_seconds: float = MIN_SAVE_INTERVAL_SECONDS,
        static_heartbeat_seconds: float = STATIC_HEARTBEAT_SECONDS,
        min_hash_distance: int = MIN_HASH_DISTANCE,
    ) -> None:
        self.path = path
        self.max_entries = max(1, max_entries)
        self.min_save_interval_seconds = max(0.0, min_save_interval_seconds)
        self.static_heartbeat_seconds = max(
            self.min_save_interval_seconds,
            static_heartbeat_seconds,
        )
        self.min_hash_distance = max(0, min_hash_distance)
        self._lock = threading.Lock()
        self._db_lock = threading.RLock()
        self._last: dict[tuple[str, bool], tuple[float, int]] = {}
        self._last_lock_warning_at = -float("inf")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        self.prune()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # The dashboard and detector share this store from different threads.
        # Serializing short transactions prevents them from contending with each other.
        with self._db_lock:
            connection = sqlite3.connect(self.path, timeout=2)
            try:
                connection.execute("PRAGMA busy_timeout=2000")
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS second_stage_report (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    checked_at REAL NOT NULL,
                    label TEXT NOT NULL,
                    first_confidence REAL NOT NULL,
                    box_json TEXT NOT NULL,
                    accepted INTEGER NOT NULL,
                    positive_similarity REAL NOT NULL,
                    negative_similarity REAL NOT NULL,
                    margin REAL NOT NULL,
                    image_jpeg BLOB NOT NULL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS second_stage_report_time ON second_stage_report(checked_at)"
            )

    @staticmethod
    def _is_database_locked(error: sqlite3.OperationalError) -> bool:
        message = str(error).casefold()
        return "database is locked" in message or "database table is locked" in message

    def _warn_database_locked(self, operation: str) -> None:
        now = time.monotonic()
        with self._lock:
            if now - self._last_lock_warning_at < 60:
                return
            self._last_lock_warning_at = now
        LOG.warning(
            "База отчёта второго слоя занята; операция «%s» пропущена без остановки сервиса",
            operation,
        )

    @staticmethod
    def _perceptual_hash(
        frame: np.ndarray,
        box: tuple[int, int, int, int],
    ) -> int:
        height, width = frame.shape[:2]
        x1, y1, x2, y2 = box
        x1, x2 = max(0, min(width, x1)), max(0, min(width, x2))
        y1, y2 = max(0, min(height, y1)), max(0, min(height, y2))
        crop = frame[y1:y2, x1:x2] if x2 > x1 and y2 > y1 else frame
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        resized = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
        differences = resized[:, 1:] > resized[:, :-1]
        value = 0
        for bit in differences.flatten():
            value = (value << 1) | int(bit)
        return value

    @staticmethod
    def _annotated_jpeg(
        frame: np.ndarray,
        box: tuple[int, int, int, int],
        *,
        accepted: bool,
        first_confidence: float,
        margin: float,
    ) -> bytes:
        rendered = frame.copy()
        x1, y1, x2, y2 = box
        color = (70, 210, 110) if accepted else (80, 80, 240)
        cv2.rectangle(rendered, (x1, y1), (x2, y2), color, 3)
        decision = "ACCEPTED" if accepted else "REJECTED"
        text = f"YOLO {first_confidence:.0%} -> CLIP {decision} {margin:+.1%}"
        (text_width, text_height), _ = cv2.getTextSize(
            text,
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            2,
        )
        label_top = max(0, y1 - text_height - 12)
        cv2.rectangle(
            rendered,
            (x1, label_top),
            (min(rendered.shape[1] - 1, x1 + text_width + 10), y1),
            color,
            -1,
        )
        cv2.putText(
            rendered,
            text,
            (x1 + 5, max(text_height + 2, y1 - 7)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (15, 20, 22),
            2,
            cv2.LINE_AA,
        )
        ok, encoded = cv2.imencode(
            ".jpg",
            rendered,
            [cv2.IMWRITE_JPEG_QUALITY, 84],
        )
        if not ok:
            raise RuntimeError("Не удалось закодировать кадр отчёта второго слоя")
        return encoded.tobytes()

    def record(
        self,
        frame: np.ndarray,
        *,
        label: str,
        first_confidence: float,
        box: tuple[int, int, int, int],
        accepted: bool,
        positive_similarity: float,
        negative_similarity: float,
        margin: float,
        checked_at: datetime | None = None,
    ) -> int | None:
        now_monotonic = time.monotonic()
        image_hash = self._perceptual_hash(frame, box)
        key = (label.casefold(), accepted)
        with self._lock:
            previous = self._last.get(key)
            if previous is not None:
                elapsed = now_monotonic - previous[0]
                distance = (image_hash ^ previous[1]).bit_count()
                if elapsed < self.min_save_interval_seconds:
                    return None
                if distance < self.min_hash_distance and elapsed < self.static_heartbeat_seconds:
                    return None
            self._last[key] = (now_monotonic, image_hash)

        occurred_at = checked_at or datetime.now(timezone.utc)
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        checked_epoch = occurred_at.timestamp()
        jpeg = self._annotated_jpeg(
            frame,
            box,
            accepted=accepted,
            first_confidence=first_confidence,
            margin=margin,
        )
        for delay in DATABASE_LOCK_RETRY_DELAYS:
            if delay:
                time.sleep(delay)
            try:
                with self._connect() as connection:
                    cursor = connection.execute(
                        """
                        INSERT INTO second_stage_report (
                            checked_at, label, first_confidence, box_json, accepted,
                            positive_similarity, negative_similarity, margin, image_jpeg
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            checked_epoch,
                            label,
                            first_confidence,
                            json.dumps(list(box), separators=(",", ":")),
                            int(accepted),
                            positive_similarity,
                            negative_similarity,
                            margin,
                            jpeg,
                        ),
                    )
                    self._prune_connection(connection, occurred_at)
                    return int(cursor.lastrowid)
            except sqlite3.OperationalError as exc:
                if not self._is_database_locked(exc):
                    raise
        self._warn_database_locked("запись")
        return None

    def _prune_connection(
        self,
        connection: sqlite3.Connection,
        now: datetime | None = None,
    ) -> None:
        current = now or datetime.now(timezone.utc)
        cutoff = (current - REPORT_RETENTION).timestamp()
        connection.execute("DELETE FROM second_stage_report WHERE checked_at < ?", (cutoff,))
        connection.execute(
            """
            DELETE FROM second_stage_report
            WHERE id NOT IN (
                SELECT id FROM second_stage_report ORDER BY checked_at DESC, id DESC LIMIT ?
            )
            """,
            (self.max_entries,),
        )

    def prune(self, now: datetime | None = None) -> bool:
        """Best-effort retention cleanup; a busy audit DB is never service-fatal."""
        for delay in DATABASE_LOCK_RETRY_DELAYS:
            if delay:
                time.sleep(delay)
            try:
                with self._connect() as connection:
                    self._prune_connection(connection, now)
                return True
            except sqlite3.OperationalError as exc:
                if not self._is_database_locked(exc):
                    raise
        self._warn_database_locked("очистка")
        return False

    def recent(self, limit: int = 100) -> list[dict[str, object]]:
        safe_limit = min(max(1, int(limit)), self.max_entries)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, checked_at, label, first_confidence, box_json, accepted,
                       positive_similarity, negative_similarity, margin
                FROM second_stage_report
                ORDER BY checked_at DESC, id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [
            {
                "id": int(row[0]),
                "checked_at": datetime.fromtimestamp(float(row[1]), timezone.utc).astimezone().isoformat(),
                "label": str(row[2]),
                "first_confidence": round(float(row[3]), 4),
                "box": json.loads(str(row[4])),
                "accepted": bool(row[5]),
                "positive_similarity": round(float(row[6]), 4),
                "negative_similarity": round(float(row[7]), 4),
                "margin": round(float(row[8]), 4),
                "image_url": f"/api/second-stage-report/{int(row[0])}.jpg",
            }
            for row in rows
        ]

    def image(self, report_id: int) -> bytes | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT image_jpeg FROM second_stage_report WHERE id = ?",
                (report_id,),
            ).fetchone()
        return bytes(row[0]) if row is not None else None
