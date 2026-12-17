from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Iterator, Sequence
import unicodedata


MAX_BROADCAST_HISTORY = 1000
BROADCAST_EDIT_WINDOW = timedelta(hours=24)
MAX_BOT_MESSAGE_HISTORY = 20_000
BOT_DELETE_WINDOW = timedelta(hours=47)
MAX_SECURITY_IDENTITIES = 10_000
MAX_SUBSCRIBERS = 1000
MAX_INVITE_CODES = 1000
MAX_PENDING_INVITE_CODES = 100
INVITE_CODE_LIFETIME = timedelta(days=7)
INVITE_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
OWNER_CHAT_ID_STATE_KEY = "telegram_owner_chat_id"


class SubscriberCapacityError(RuntimeError):
    """Raised when a leaked access code is used to exhaust subscriber storage."""


class SubscriberBlockedError(RuntimeError):
    """Raised when a manually blocked subscriber tries to register again."""


ADMIN_KEY_PATTERN = re.compile(r"[A-F0-9]{8}")
USERNAME_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")


def _safe_profile_text(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    cleaned = "".join(
        character
        for character in str(value)
        if unicodedata.category(character) not in {"Cc", "Cf", "Cs"}
    ).strip()
    return cleaned[:limit] or None


class SubscriberStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA busy_timeout=10000")
            yield connection
            connection.commit()
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS subscribers (
                    chat_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    registered_at TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    blocked INTEGER NOT NULL DEFAULT 0,
                    blocked_at TEXT,
                    admin_key TEXT
                )
                """
            )
            columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(subscribers)").fetchall()
            }
            if "blocked" not in columns:
                connection.execute(
                    "ALTER TABLE subscribers ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0"
                )
            if "blocked_at" not in columns:
                connection.execute("ALTER TABLE subscribers ADD COLUMN blocked_at TEXT")
            if "admin_key" not in columns:
                connection.execute("ALTER TABLE subscribers ADD COLUMN admin_key TEXT")
            for row in connection.execute(
                "SELECT chat_id FROM subscribers WHERE admin_key IS NULL OR admin_key = ''"
            ).fetchall():
                chat_id = int(row[0])
                while True:
                    admin_key = secrets.token_hex(4).upper()
                    duplicate = connection.execute(
                        "SELECT 1 FROM subscribers WHERE admin_key = ?",
                        (admin_key,),
                    ).fetchone()
                    if duplicate is None:
                        break
                connection.execute(
                    "UPDATE subscribers SET admin_key = ? WHERE chat_id = ?",
                    (admin_key, chat_id),
                )
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS subscribers_admin_key ON subscribers(admin_key)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS registration_failures (
                    chat_id INTEGER PRIMARY KEY,
                    window_started_at REAL NOT NULL,
                    failure_count INTEGER NOT NULL,
                    blocked_until REAL NOT NULL DEFAULT 0
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS service_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS broadcast_messages (
                    source_chat_id INTEGER NOT NULL,
                    source_message_id INTEGER NOT NULL,
                    copies_json TEXT NOT NULL,
                    content_kind TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (source_chat_id, source_message_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_message_groups (
                    group_token TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS bot_message_groups_token
                ON bot_message_groups(group_token)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS invitation_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code_hash TEXT NOT NULL UNIQUE,
                    code_hint TEXT NOT NULL,
                    label TEXT,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used_at TEXT,
                    used_by_chat_id INTEGER,
                    revoked_at TEXT
                )
                """
            )

    def register(self, chat_id: int, username: str | None, first_name: str | None) -> None:
        if isinstance(chat_id, bool) or not 0 < chat_id < 2**63:
            raise ValueError("invalid private Telegram chat ID")
        username = _safe_profile_text(username, 64)
        first_name = _safe_profile_text(first_name, 128)
        registered_at = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT blocked FROM subscribers WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            if existing is not None and bool(existing[0]):
                raise SubscriberBlockedError("subscriber is manually blocked")
            if existing is None:
                total = connection.execute("SELECT COUNT(*) FROM subscribers").fetchone()
                if total and int(total[0]) >= MAX_SUBSCRIBERS:
                    raise SubscriberCapacityError("subscriber capacity reached")
            admin_key = self._new_admin_key(connection)
            connection.execute(
                """
                INSERT INTO subscribers (
                    chat_id, username, first_name, registered_at, active, admin_key
                )
                VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    username = excluded.username,
                    first_name = excluded.first_name,
                    active = 1
                """,
                (chat_id, username, first_name, registered_at, admin_key),
            )

    @staticmethod
    def _invite_digest(code: str) -> str:
        normalized = "".join(character for character in str(code).upper() if character.isalnum())
        return hashlib.sha256(normalized.encode("ascii", errors="ignore")).hexdigest()

    def create_invitation_code(self, label: str | None = None) -> dict[str, object]:
        """Create a seven-day, single-use registration code and return it once."""
        safe_label = _safe_profile_text(label, 80)
        now = datetime.now(timezone.utc)
        created_at = now.isoformat()
        expires_at = (now + INVITE_CODE_LIFETIME).isoformat()
        with self._connect() as connection:
            pending = connection.execute(
                """
                SELECT COUNT(*) FROM invitation_codes
                WHERE used_at IS NULL AND revoked_at IS NULL AND expires_at > ?
                """,
                (created_at,),
            ).fetchone()
            if pending and int(pending[0]) >= MAX_PENDING_INVITE_CODES:
                raise SubscriberCapacityError("too many pending invitation codes")
            while True:
                groups = [
                    "".join(secrets.choice(INVITE_CODE_ALPHABET) for _ in range(5))
                    for _ in range(3)
                ]
                code = "TW-" + "-".join(groups)
                digest = self._invite_digest(code)
                if connection.execute(
                    "SELECT 1 FROM invitation_codes WHERE code_hash = ?",
                    (digest,),
                ).fetchone() is None:
                    break
            cursor = connection.execute(
                """
                INSERT INTO invitation_codes (
                    code_hash, code_hint, label, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (digest, groups[-1], safe_label, created_at, expires_at),
            )
            connection.execute(
                """
                DELETE FROM invitation_codes
                WHERE id NOT IN (
                    SELECT id FROM invitation_codes ORDER BY created_at DESC, id DESC LIMIT ?
                ) AND (used_at IS NOT NULL OR revoked_at IS NOT NULL OR expires_at <= ?)
                """,
                (MAX_INVITE_CODES, created_at),
            )
        return {
            "id": int(cursor.lastrowid),
            "code": code,
            "label": safe_label or "",
            "created_at": created_at,
            "expires_at": expires_at,
        }

    def register_with_invitation_code(
        self,
        code: str,
        chat_id: int,
        username: str | None,
        first_name: str | None,
    ) -> bool:
        """Atomically consume one invitation code for exactly one Telegram account."""
        if isinstance(chat_id, bool) or not 0 < chat_id < 2**63:
            raise ValueError("invalid private Telegram chat ID")
        normalized = "".join(character for character in str(code).upper() if character.isalnum())
        if len(normalized) != 17 or not normalized.startswith("TW"):
            return False
        digest = self._invite_digest(code)
        username = _safe_profile_text(username, 64)
        first_name = _safe_profile_text(first_name, 128)
        used_at = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            invitation = connection.execute(
                """
                SELECT id FROM invitation_codes
                WHERE code_hash = ? AND used_at IS NULL AND revoked_at IS NULL
                  AND expires_at > ?
                """,
                (digest, used_at),
            ).fetchone()
            if invitation is None:
                return False
            existing = connection.execute(
                "SELECT blocked FROM subscribers WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            if existing is not None and bool(existing[0]):
                raise SubscriberBlockedError("subscriber is manually blocked")
            if existing is None:
                total = connection.execute("SELECT COUNT(*) FROM subscribers").fetchone()
                if total and int(total[0]) >= MAX_SUBSCRIBERS:
                    raise SubscriberCapacityError("subscriber capacity reached")
            admin_key = self._new_admin_key(connection)
            connection.execute(
                """
                INSERT INTO subscribers (
                    chat_id, username, first_name, registered_at, active, admin_key
                ) VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    username = excluded.username,
                    first_name = excluded.first_name,
                    active = 1
                """,
                (chat_id, username, first_name, used_at, admin_key),
            )
            updated = connection.execute(
                """
                UPDATE invitation_codes SET used_at = ?, used_by_chat_id = ?
                WHERE id = ? AND used_at IS NULL AND revoked_at IS NULL
                """,
                (used_at, chat_id, int(invitation[0])),
            )
            if updated.rowcount != 1:
                raise RuntimeError("invitation code was consumed concurrently")
        return True

    @staticmethod
    def _new_admin_key(connection: sqlite3.Connection) -> str:
        while True:
            admin_key = secrets.token_hex(4).upper()
            if connection.execute(
                "SELECT 1 FROM subscribers WHERE admin_key = ?",
                (admin_key,),
            ).fetchone() is None:
                return admin_key

    def invitation_codes(self, limit: int = 50) -> list[dict[str, object]]:
        safe_limit = max(1, min(int(limit), 100))
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, code_hint, COALESCE(label, ''), created_at, expires_at,
                       used_at, revoked_at
                FROM invitation_codes ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        result: list[dict[str, object]] = []
        for code_id, hint, label, created_at, expires_at, used_at, revoked_at in rows:
            status = "used" if used_at else "revoked" if revoked_at else "expired" if expires_at <= now else "pending"
            result.append(
                {
                    "id": int(code_id),
                    "hint": str(hint),
                    "label": str(label),
                    "created_at": str(created_at),
                    "expires_at": str(expires_at),
                    "status": status,
                }
            )
        return result

    def revoke_invitation_code(self, code_id: int) -> bool:
        if isinstance(code_id, bool) or not 0 < code_id < 2**63:
            raise ValueError("invalid invitation code ID")
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE invitation_codes SET revoked_at = ?
                WHERE id = ? AND used_at IS NULL AND revoked_at IS NULL
                """,
                (datetime.now(timezone.utc).isoformat(), code_id),
            )
        return cursor.rowcount == 1

    def telegram_update_offset(self) -> int | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM service_state WHERE key = 'telegram_update_offset'"
            ).fetchone()
        if row is None:
            return None
        try:
            value = int(row[0])
        except (TypeError, ValueError):
            return None
        return value if value >= 0 else None

    def advance_telegram_update_offset(self, offset: int) -> None:
        if isinstance(offset, bool) or offset < 0:
            raise ValueError("Telegram update offset cannot be negative")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM service_state WHERE key = 'telegram_update_offset'"
            ).fetchone()
            previous = int(row[0]) if row and str(row[0]).isdecimal() else -1
            if offset <= previous:
                return
            connection.execute(
                """
                INSERT INTO service_state (key, value)
                VALUES ('telegram_update_offset', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(offset),),
            )

    def registration_is_blocked(self, chat_id: int, now: float | None = None) -> bool:
        current = time.time() if now is None else now
        with self._connect() as connection:
            row = connection.execute(
                "SELECT blocked_until FROM registration_failures WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        return bool(row and float(row[0]) > current)

    def record_registration_failure(
        self,
        chat_id: int,
        *,
        max_attempts: int,
        window_seconds: float,
        block_seconds: float,
        now: float | None = None,
    ) -> bool:
        current = time.time() if now is None else now
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT window_started_at, failure_count, blocked_until
                FROM registration_failures WHERE chat_id = ?
                """,
                (chat_id,),
            ).fetchone()
            if row is None or current - float(row[0]) > window_seconds:
                window_started_at, failure_count, blocked_until = current, 0, 0.0
            else:
                window_started_at = float(row[0])
                failure_count = int(row[1])
                blocked_until = float(row[2])
            if blocked_until > current:
                return True
            failure_count += 1
            blocked_until = current + block_seconds if failure_count >= max_attempts else 0.0
            connection.execute(
                """
                INSERT INTO registration_failures (
                    chat_id, window_started_at, failure_count, blocked_until
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    window_started_at = excluded.window_started_at,
                    failure_count = excluded.failure_count,
                    blocked_until = excluded.blocked_until
                """,
                (chat_id, window_started_at, failure_count, blocked_until),
            )
            connection.execute(
                "DELETE FROM registration_failures WHERE blocked_until < ? AND window_started_at < ?",
                (current, current - max(window_seconds, block_seconds) * 2),
            )
            connection.execute(
                """
                DELETE FROM registration_failures
                WHERE chat_id NOT IN (
                    SELECT chat_id FROM registration_failures
                    ORDER BY MAX(window_started_at, blocked_until) DESC
                    LIMIT ?
                )
                """,
                (MAX_SECURITY_IDENTITIES,),
            )
        return blocked_until > current

    def clear_registration_failures(self, chat_id: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM registration_failures WHERE chat_id = ?",
                (chat_id,),
            )

    def deactivate(self, chat_id: int) -> None:
        with self._connect() as connection:
            connection.execute("UPDATE subscribers SET active = 0 WHERE chat_id = ?", (chat_id,))

    def is_active(self, chat_id: int) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT active, blocked FROM subscribers WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        return bool(row and row[0] and not row[1])

    def is_blocked(self, chat_id: int) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT blocked FROM subscribers WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        return bool(row and row[0])

    def active_chat_ids(self) -> list[int]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT chat_id FROM subscribers
                WHERE active = 1 AND blocked = 0
                ORDER BY registered_at, rowid
                """
            ).fetchall()
        return [int(row[0]) for row in rows]

    def active_count(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM subscribers WHERE active = 1 AND blocked = 0"
            ).fetchone()
        return int(row[0]) if row else 0

    def first_active_chat_id(self) -> int | None:
        """Return the configured owner when that account is active."""
        with self._connect() as connection:
            owner_chat_id = self._owner_chat_id_connection(connection)
            if owner_chat_id is None:
                return None
            row = connection.execute(
                """
                SELECT chat_id
                FROM subscribers
                WHERE chat_id = ? AND active = 1 AND blocked = 0
                """,
                (owner_chat_id,),
            ).fetchone()
        return int(row[0]) if row else None

    def first_registered_chat_id(self) -> int | None:
        """Return the permanent owner, defaulting to the earliest registration."""
        with self._connect() as connection:
            return self._owner_chat_id_connection(connection)

    @staticmethod
    def _owner_chat_id_connection(connection: sqlite3.Connection) -> int | None:
        state = connection.execute(
            "SELECT value FROM service_state WHERE key = ?",
            (OWNER_CHAT_ID_STATE_KEY,),
        ).fetchone()
        if state is not None:
            try:
                configured = int(state[0])
            except (TypeError, ValueError):
                configured = 0
            if configured > 0 and connection.execute(
                "SELECT 1 FROM subscribers WHERE chat_id = ?",
                (configured,),
            ).fetchone() is not None:
                return configured
        row = connection.execute(
            """
            SELECT chat_id FROM subscribers
            ORDER BY registered_at, rowid LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None
        owner_chat_id = int(row[0])
        connection.execute(
            """
            INSERT INTO service_state (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (OWNER_CHAT_ID_STATE_KEY, str(owner_chat_id)),
        )
        return owner_chat_id

    def set_owner_by_username(self, username: str) -> bool:
        """Pin the owner to an existing subscriber without exposing their chat ID."""
        normalized = str(username).strip().removeprefix("@")
        if USERNAME_PATTERN.fullmatch(normalized) is None:
            raise ValueError("invalid Telegram owner username")
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT chat_id FROM subscribers
                WHERE username = ? COLLATE NOCASE
                ORDER BY registered_at, rowid LIMIT 1
                """,
                (normalized,),
            ).fetchone()
            if row is None:
                return False
            connection.execute(
                """
                INSERT INTO service_state (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (OWNER_CHAT_ID_STATE_KEY, str(int(row[0]))),
            )
        return True

    def find_users(self, target: str) -> list[tuple[int, str, str, str, bool]]:
        """Resolve a safe admin key or username without exposing Telegram chat IDs."""
        normalized = str(target).strip()
        if len(normalized) > 80:
            return []
        with self._connect() as connection:
            if normalized.startswith("#"):
                admin_key = normalized[1:].upper()
                if ADMIN_KEY_PATTERN.fullmatch(admin_key) is None:
                    return []
                rows = connection.execute(
                    """
                    SELECT chat_id, COALESCE(username, ''), COALESCE(first_name, ''),
                           admin_key, blocked
                    FROM subscribers WHERE admin_key = ?
                    """,
                    (admin_key,),
                ).fetchall()
            else:
                username = normalized.removeprefix("@")
                if USERNAME_PATTERN.fullmatch(username) is None:
                    return []
                rows = connection.execute(
                    """
                    SELECT chat_id, COALESCE(username, ''), COALESCE(first_name, ''),
                           admin_key, blocked
                    FROM subscribers WHERE username = ? COLLATE NOCASE
                    ORDER BY registered_at, rowid
                    """,
                    (username,),
                ).fetchall()
        return [
            (int(chat_id), str(username), str(first_name), str(admin_key), bool(blocked))
            for chat_id, username, first_name, admin_key, blocked in rows
        ]

    def set_blocked(self, chat_id: int, blocked: bool) -> bool:
        """Set the persistent manual block flag and report whether it changed."""
        if isinstance(chat_id, bool) or not 0 < chat_id < 2**63:
            raise ValueError("invalid private Telegram chat ID")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT blocked FROM subscribers WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            if row is None:
                raise KeyError(chat_id)
            owner_chat_id = self._owner_chat_id_connection(connection)
            if blocked and owner_chat_id == chat_id:
                raise ValueError("the permanent owner cannot be blocked")
            if bool(row[0]) == blocked:
                return False
            connection.execute(
                "UPDATE subscribers SET blocked = ?, blocked_at = ? WHERE chat_id = ?",
                (
                    int(blocked),
                    datetime.now(timezone.utc).isoformat() if blocked else None,
                    chat_id,
                ),
            )
        return True

    def export_users(self) -> list[tuple[str, str, str, str, bool, bool]]:
        """Return a registration-ordered export without Telegram chat IDs."""
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT admin_key, COALESCE(username, ''), COALESCE(first_name, ''),
                       registered_at, active AND NOT blocked, blocked
                FROM subscribers
                ORDER BY registered_at, rowid
                """
            ).fetchall()
        return [
            (
                f"#{admin_key}",
                str(username),
                str(first_name),
                str(registered_at),
                bool(active),
                bool(blocked),
            )
            for admin_key, username, first_name, registered_at, active, blocked in rows
        ]

    def admin_users(self) -> list[dict[str, object]]:
        """Return dashboard-safe user records with no Telegram chat IDs."""
        with self._connect() as connection:
            owner_chat_id = self._owner_chat_id_connection(connection)
            rows = connection.execute(
                """
                SELECT chat_id, admin_key, COALESCE(username, ''), COALESCE(first_name, ''),
                       registered_at, active, blocked
                FROM subscribers ORDER BY registered_at, rowid
                """
            ).fetchall()
        return [
            {
                "user_key": f"#{admin_key}",
                "username": str(username),
                "first_name": str(first_name),
                "registered_at": str(registered_at),
                "active": bool(active and not blocked),
                "blocked": bool(blocked),
                "owner": int(chat_id) == owner_chat_id,
            }
            for chat_id, admin_key, username, first_name, registered_at, active, blocked
            in rows
        ]

    def save_broadcast_copies(
        self,
        source_chat_id: int,
        source_message_id: int,
        copies: dict[int, int],
        content_kind: str,
    ) -> None:
        """Persist a bounded map used to apply later Telegram edits to every copy."""
        if content_kind not in {"text", "caption", "none"}:
            raise ValueError("unsupported broadcast content kind")
        serialized = json.dumps(
            {str(chat_id): message_id for chat_id, message_id in copies.items()},
            separators=(",", ":"),
        )
        created_at = datetime.now(timezone.utc).isoformat()
        expires_before = (datetime.now(timezone.utc) - BROADCAST_EDIT_WINDOW).isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO broadcast_messages (
                    source_chat_id, source_message_id, copies_json, content_kind, created_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(source_chat_id, source_message_id) DO UPDATE SET
                    copies_json = excluded.copies_json,
                    content_kind = excluded.content_kind
                """,
                (source_chat_id, source_message_id, serialized, content_kind, created_at),
            )
            connection.execute(
                "DELETE FROM broadcast_messages WHERE created_at < ?",
                (expires_before,),
            )
            connection.execute(
                """
                DELETE FROM broadcast_messages
                WHERE rowid NOT IN (
                    SELECT rowid FROM broadcast_messages
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                )
                """,
                (MAX_BROADCAST_HISTORY,),
            )

    def broadcast_copies(
        self,
        source_chat_id: int,
        source_message_id: int,
    ) -> tuple[dict[int, int], str] | None:
        expires_before = (datetime.now(timezone.utc) - BROADCAST_EDIT_WINDOW).isoformat()
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM broadcast_messages WHERE created_at < ?",
                (expires_before,),
            )
            row = connection.execute(
                """
                SELECT copies_json, content_kind
                FROM broadcast_messages
                WHERE source_chat_id = ? AND source_message_id = ?
                """,
                (source_chat_id, source_message_id),
            ).fetchone()
        if row is None:
            return None
        raw_copies = json.loads(str(row[0]))
        copies = {int(chat_id): int(message_id) for chat_id, message_id in raw_copies.items()}
        return copies, str(row[1])

    @staticmethod
    def _validate_message_reference(chat_id: int, message_id: int) -> None:
        if (
            isinstance(chat_id, bool)
            or isinstance(message_id, bool)
            or not 0 < chat_id < 2**63
            or not 0 < message_id < 2**63
        ):
            raise ValueError("invalid Telegram message reference")

    def save_bot_message_group(self, messages: Sequence[tuple[int, int]]) -> None:
        """Remember one logical bot message so the owner can remove every copy."""
        normalized_set: set[tuple[int, int]] = set()
        for chat_id, message_id in messages:
            self._validate_message_reference(chat_id, message_id)
            normalized_set.add((chat_id, message_id))
        normalized = sorted(normalized_set)
        if not normalized:
            return
        group_token = secrets.token_hex(16)
        created_at = datetime.now(timezone.utc).isoformat()
        expires_before = (datetime.now(timezone.utc) - BOT_DELETE_WINDOW).isoformat()
        for attempt in range(3):
            try:
                with self._connect() as connection:
                    connection.executemany(
                        """
                        INSERT INTO bot_message_groups (group_token, chat_id, message_id, created_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(chat_id, message_id) DO UPDATE SET
                            group_token = excluded.group_token,
                            created_at = excluded.created_at
                        """,
                        (
                            (group_token, chat_id, message_id, created_at)
                            for chat_id, message_id in normalized
                        ),
                    )
                    connection.execute(
                        "DELETE FROM bot_message_groups WHERE created_at < ?",
                        (expires_before,),
                    )
                    connection.execute(
                        """
                        DELETE FROM bot_message_groups
                        WHERE rowid NOT IN (
                            SELECT rowid FROM bot_message_groups
                            ORDER BY created_at DESC, rowid DESC
                            LIMIT ?
                        )
                        """,
                        (MAX_BOT_MESSAGE_HISTORY,),
                    )
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).casefold() or attempt == 2:
                    raise
                time.sleep(0.2 * (attempt + 1))

    def bot_message_group(self, chat_id: int, message_id: int) -> list[tuple[int, int]]:
        """Resolve any copy or album item to all messages in the logical group."""
        self._validate_message_reference(chat_id, message_id)
        expires_before = (datetime.now(timezone.utc) - BOT_DELETE_WINDOW).isoformat()
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM bot_message_groups WHERE created_at < ?",
                (expires_before,),
            )
            row = connection.execute(
                """
                SELECT group_token FROM bot_message_groups
                WHERE chat_id = ? AND message_id = ?
                """,
                (chat_id, message_id),
            ).fetchone()
            if row is None:
                return []
            rows = connection.execute(
                """
                SELECT chat_id, message_id FROM bot_message_groups
                WHERE group_token = ? ORDER BY chat_id, message_id
                """,
                (str(row[0]),),
            ).fetchall()
        return [(int(target_chat_id), int(target_message_id)) for target_chat_id, target_message_id in rows]

    def forget_bot_message_group(self, chat_id: int, message_id: int) -> None:
        """Forget a logical group after a best-effort Telegram deletion pass."""
        self._validate_message_reference(chat_id, message_id)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT group_token FROM bot_message_groups
                WHERE chat_id = ? AND message_id = ?
                """,
                (chat_id, message_id),
            ).fetchone()
            if row is not None:
                connection.execute(
                    "DELETE FROM bot_message_groups WHERE group_token = ?",
                    (str(row[0]),),
                )
