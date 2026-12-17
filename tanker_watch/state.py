from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Iterable


@dataclass
class PresenceGate:
    """Turns noisy frame detections into one event per vehicle visit."""

    required_hits: int
    clear_misses: int
    cooldown_seconds: float
    _hit_streak: int = field(default=0, init=False)
    _miss_streak: int = field(default=0, init=False)
    _active: bool = field(default=False, init=False)
    _last_alert_at: float = field(default=-math.inf, init=False)
    _retry_not_before: float = field(default=-math.inf, init=False)

    @property
    def active(self) -> bool:
        return self._active

    @property
    def hit_streak(self) -> int:
        return self._hit_streak

    @property
    def miss_streak(self) -> int:
        return self._miss_streak

    def observe(self, present: bool, now: float) -> bool:
        """Return True exactly when a notification should be emitted."""
        if present:
            self._miss_streak = 0
            self._hit_streak += 1
            ready = self._hit_streak >= self.required_hits
            cooldown_over = now - self._last_alert_at >= self.cooldown_seconds
            retry_ready = now >= self._retry_not_before
            if not self._active and ready and cooldown_over and retry_ready:
                self._active = True
                self._last_alert_at = now
                self._retry_not_before = -math.inf
                return True
            return False

        self._hit_streak = 0
        if self._active:
            self._miss_streak += 1
            if self._miss_streak >= self.clear_misses:
                self._active = False
                self._miss_streak = 0
        return False

    def delivery_failed(self, now: float, retry_seconds: float = 10.0) -> None:
        """Re-arm an event after a failed notification without waiting for full cooldown."""
        self._active = False
        self._hit_streak = 0
        self._miss_streak = 0
        self._last_alert_at = -math.inf
        self._retry_not_before = now + retry_seconds


@dataclass
class MatchingClassGate:
    """Confirm the same class on two distinct frames within a time window."""

    window_seconds: float
    clear_misses: int
    cooldown_seconds: float
    min_gap_seconds: float = 0.0
    _pending: dict[str, tuple[int, float]] = field(default_factory=dict, init=False)
    _miss_streak: int = field(default=0, init=False)
    _active: bool = field(default=False, init=False)
    _last_alert_at: float = field(default=-math.inf, init=False)
    _retry_not_before: float = field(default=-math.inf, init=False)

    @property
    def active(self) -> bool:
        return self._active

    @property
    def hit_streak(self) -> int:
        if self._active:
            return 2
        return 1 if self._pending else 0

    @property
    def pending_sequences(self) -> frozenset[int]:
        """Frame sequences that still need to be retained for confirmation."""
        return frozenset(sequence for sequence, _ in self._pending.values())

    def _expire(self, now: float) -> None:
        self._pending = {
            label: value
            for label, value in self._pending.items()
            if now - value[1] <= self.window_seconds
        }

    def observe(
        self,
        labels: Iterable[str],
        sequence: int,
        now: float,
    ) -> tuple[str, int] | None:
        """Return the normalized class and first frame sequence when confirmed."""
        self._expire(now)
        normalized_labels = sorted({label.casefold() for label in labels if label})
        if not normalized_labels:
            if self._active:
                self._miss_streak += 1
                if self._miss_streak >= self.clear_misses:
                    self._active = False
                    self._miss_streak = 0
            # Empty frames do not remove still-valid first detections.
            return None

        self._miss_streak = 0
        if self._active:
            return None

        cooldown_over = now - self._last_alert_at >= self.cooldown_seconds
        retry_ready = now >= self._retry_not_before
        for label in normalized_labels:
            previous = self._pending.get(label)
            if (
                previous is not None
                and previous[0] != sequence
                and now - previous[1] >= self.min_gap_seconds
                and now - previous[1] <= self.window_seconds
                and cooldown_over
                and retry_ready
            ):
                first_sequence = previous[0]
                self._pending.clear()
                self._active = True
                self._last_alert_at = now
                self._retry_not_before = -math.inf
                return label, first_sequence
            if previous is None:
                self._pending[label] = (sequence, now)
        return None

    def reject_confirmation(self, label: str, sequence: int, now: float) -> None:
        """Keep the latest frame as a fresh candidate after pair-quality rejection."""
        self._pending = {label.casefold(): (sequence, now)}
        self._active = False
        self._miss_streak = 0
        self._last_alert_at = -math.inf
        self._retry_not_before = -math.inf

    def delivery_failed(self, now: float, retry_seconds: float = 10.0) -> None:
        self._pending.clear()
        self._active = False
        self._miss_streak = 0
        self._last_alert_at = -math.inf
        self._retry_not_before = now + retry_seconds
