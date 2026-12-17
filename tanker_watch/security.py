from __future__ import annotations

from collections import OrderedDict, deque
import hmac
import hashlib
import ipaddress
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Iterable


class SlidingWindowRateLimiter:
    """Thread-safe bounded sliding-window limiter for untrusted identities."""

    def __init__(self, limit: int, window_seconds: float, *, max_keys: int = 4096) -> None:
        if limit < 1 or window_seconds <= 0 or max_keys < 1:
            raise ValueError("invalid rate limiter bounds")
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._events: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: object, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        normalized_key = str(key)[:160]
        cutoff = current - self.window_seconds
        with self._lock:
            events = self._events.get(normalized_key)
            if events is None:
                if len(self._events) >= self.max_keys:
                    self._events.popitem(last=False)
                events = deque()
                self._events[normalized_key] = events
            else:
                self._events.move_to_end(normalized_key)
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= self.limit:
                return False
            events.append(current)
            return True


def parse_allowed_networks(values: Iterable[str]) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    networks = []
    for value in values:
        text = value.strip()
        if text:
            networks.append(ipaddress.ip_network(text, strict=False))
    if not networks:
        raise ValueError("at least one allowed network is required")
    return tuple(networks)


def client_is_allowed(
    address: str,
    networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> bool:
    try:
        client = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(client, ipaddress.IPv6Address) and client.ipv4_mapped is not None:
        client = client.ipv4_mapped
    return any(client.version == network.version and client in network for network in networks)


def load_or_create_secret(path: Path, *, minimum_length: int = 32) -> str:
    """Load a local access secret, atomically creating one when absent."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        secret = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        secret = secrets.token_urlsafe(32)
        try:
            with path.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(secret + "\n")
        except FileExistsError:
            secret = path.read_text(encoding="utf-8").strip()
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    if len(secret) < minimum_length:
        raise ValueError(f"secret in {path} must contain at least {minimum_length} characters")
    return secret


def constant_time_secret_matches(candidate: str, expected_digest: bytes) -> bool:
    candidate_digest = hashlib.sha256(candidate.encode("utf-8")).digest()
    return hmac.compare_digest(candidate_digest, expected_digest)


def verify_file_sha256(path: Path, expected_sha256: str) -> None:
    """Reject a missing or modified model file before a loader can parse it."""
    expected = expected_sha256.strip().casefold()
    if not expected:
        return
    if len(expected) != 64 or any(character not in "0123456789abcdef" for character in expected):
        raise ValueError("expected SHA-256 must contain exactly 64 hexadecimal characters")
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise RuntimeError(f"verified model file is unavailable: {path}") from exc
    if not hmac.compare_digest(digest.hexdigest(), expected):
        raise RuntimeError(f"model integrity check failed: {path}")
