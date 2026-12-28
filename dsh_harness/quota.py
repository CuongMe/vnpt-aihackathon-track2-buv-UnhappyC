"""Process-wide async quota coordinator for VNPT Track 2 (20 RPM & 200K TPM shared, PDF 3.8)."""

from __future__ import annotations

import asyncio
import random
import time
import weakref
from collections import deque
from dataclasses import dataclass


class DeadlineExceededError(RuntimeError):
    """Raised when waiting for quota or API would exceed the 10-minute task deadline."""


@dataclass
class QuotaReservation:
    timestamp: float
    model_short: str
    tokens: int


class GlobalQuotaLimiter:
    """Coordinates shared team RPM & TPM limits across concurrent trials in Harbor's process."""

    def __init__(
        self,
        *,
        rpm_limit: int = 18,
        tpm_limit: int = 185_000,
        window_sec: float = 60.0,
        per_model_tpm: dict[str, int] | None = None,
    ) -> None:
        self.rpm_limit = rpm_limit
        self.tpm_limit = tpm_limit
        self.window_sec = window_sec
        self.per_model_tpm = per_model_tpm or {
            "v-flash": 80_000,
            "v-swift": 66_700,
            "v-pro": 53_300,
        }
        self._lock = asyncio.Lock()
        self._history: deque[QuotaReservation] = deque()
        self._global_cooldown_until: float = 0.0
        self._model_cooldown_until: dict[str, float] = {}

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_sec
        while self._history and self._history[0].timestamp <= cutoff:
            self._history.popleft()

    def _current_usage(self, now: float) -> tuple[int, int, dict[str, int]]:
        self._prune(now)
        rpm = len(self._history)
        total_tpm = 0
        by_model: dict[str, int] = {}
        for item in self._history:
            total_tpm += item.tokens
            by_model[item.model_short] = by_model.get(item.model_short, 0) + item.tokens
        return rpm, total_tpm, by_model

    def is_model_hot(self, model_short: str, threshold_ratio: float = 0.85) -> bool:
        now = time.monotonic()
        if self._model_cooldown_until.get(model_short, 0.0) > now:
            return True
        _, _, by_model = self._current_usage(now)
        limit = self.per_model_tpm.get(model_short, 53_300)
        return by_model.get(model_short, 0) >= int(limit * threshold_ratio)

    async def on_rate_limit_429(
        self,
        model_short: str | None = None,
        retry_after_sec: float | None = None,
        *,
        scope_global: bool = True,
    ) -> float:
        now_wall = time.time()
        now_mono = time.monotonic()
        if retry_after_sec is not None and retry_after_sec > 0:
            wait_sec = float(retry_after_sec)
        else:
            secs_to_next_minute = 60.0 - (now_wall % 60.0)
            wait_sec = max(5.0, secs_to_next_minute + random.uniform(1.0, 2.5))

        target = now_mono + wait_sec
        async with self._lock:
            if scope_global:
                self._global_cooldown_until = max(self._global_cooldown_until, target)
            if model_short:
                self._model_cooldown_until[model_short] = max(
                    self._model_cooldown_until.get(model_short, 0.0),
                    target,
                )
        return wait_sec

    async def acquire(
        self,
        model_short: str,
        estimated_tokens: int,
        *,
        deadline_monotonic: float | None = None,
    ) -> QuotaReservation:
        est = max(1, min(int(estimated_tokens), self.tpm_limit))
        while True:
            wait_sec = 0.0
            async with self._lock:
                now = time.monotonic()
                rpm, total_tpm, by_model = self._current_usage(now)
                cooldown_until = max(
                    self._global_cooldown_until,
                    self._model_cooldown_until.get(model_short, 0.0),
                )
                if cooldown_until > now:
                    wait_sec = cooldown_until - now
                elif rpm >= self.rpm_limit:
                    wait_sec = max(0.2, (self._history[0].timestamp + self.window_sec) - now + 0.1)
                elif total_tpm + est > self.tpm_limit and self._history:
                    wait_sec = max(0.2, (self._history[0].timestamp + self.window_sec) - now + 0.1)
                else:
                    model_cap = self.per_model_tpm.get(model_short, self.tpm_limit)
                    model_used = by_model.get(model_short, 0)
                    if model_used + est > model_cap and self._history:
                        model_entries = [x for x in self._history if x.model_short == model_short]
                        if model_entries:
                            wait_sec = max(
                                0.2,
                                (model_entries[0].timestamp + self.window_sec) - now + 0.1,
                            )

                if wait_sec <= 0.0:
                    reservation = QuotaReservation(
                        timestamp=now,
                        model_short=model_short,
                        tokens=est,
                    )
                    self._history.append(reservation)
                    return reservation

            if deadline_monotonic is not None:
                remaining = deadline_monotonic - time.monotonic()
                if remaining <= 1.0 or wait_sec >= remaining:
                    raise DeadlineExceededError(
                        f"Quota wait ({wait_sec:.1f}s) exceeds remaining budget ({remaining:.1f}s)."
                    )
                wait_sec = min(wait_sec, max(0.1, remaining - 0.5))

            await asyncio.sleep(min(wait_sec, 5.0))

    async def record_actual_usage(
        self,
        reservation: QuotaReservation,
        actual_total_tokens: int,
    ) -> None:
        if actual_total_tokens <= 0:
            return
        async with self._lock:
            reservation.tokens = int(actual_total_tokens)


_LOOP_LIMITERS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, GlobalQuotaLimiter] = (
    weakref.WeakKeyDictionary()
)


def get_global_quota_limiter(
    *,
    rpm_limit: int = 18,
    tpm_limit: int = 185_000,
    window_sec: float = 60.0,
) -> GlobalQuotaLimiter:
    loop = asyncio.get_running_loop()
    limiter = _LOOP_LIMITERS.get(loop)
    if limiter is None:
        limiter = GlobalQuotaLimiter(
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            window_sec=window_sec,
        )
        _LOOP_LIMITERS[loop] = limiter
    return limiter
