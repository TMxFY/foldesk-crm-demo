"""Per-account adaptive rate limiter with bounded concurrency & jittered exponential backoff."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict

_RATE_LIMIT_SIGNAL_TOKENS = (
    "429",
    "rate limit",
    "rate-limit",
    "too many requests",
    "daily limit",
    "limit exceeded",
    "limit for sending direct messages",
    "slow down",
    "try again in a few minutes",
)


def is_rate_limit_signal(text: str | None = None, status_code: int | None = None) -> bool:
    """Return True when an HTTP status code or X UI/driver message indicates rate limiting."""
    if status_code == 429:
        return True
    low = str(text or "").casefold()
    if not low:
        return False
    return any(tok in low for tok in _RATE_LIMIT_SIGNAL_TOKENS)


class RateLimitSnapshot(BaseModel):
    """Immutable telemetry snapshot of adaptive concurrency & backoff state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    current_limit: int
    min_concurrency: int
    max_concurrency: int
    in_flight: int
    consecutive_429: int
    cooldown_remaining_sec: float
    account_id: str | None = None


@dataclass
class _AccountRateState:
    current_limit: int
    in_flight: int = 0
    consecutive_429: int = 0
    success_streak: int = 0
    cooldown_until: float = 0.0


class AdaptiveRateLimiter:
    """Per-account & global bounded async gate with 429 halving and jittered exponential backoff."""

    def __init__(
        self,
        *,
        initial_concurrency: int = 3,
        min_concurrency: int = 1,
        max_concurrency: int = 6,
        per_account_concurrency: int = 1,
        recover_after_successes: int = 8,
        base_backoff_sec: float = 2.0,
        max_backoff_sec: float = 60.0,
        clock: Callable[[], float] | None = None,
        jitter: Callable[[float, float], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        if not (1 <= min_concurrency <= initial_concurrency <= max_concurrency <= 12):
            raise ValueError(
                "Concurrency bounds must satisfy 1 <= min <= initial <= max <= 12"
            )
        if not (1 <= per_account_concurrency <= max_concurrency):
            raise ValueError(
                "per_account_concurrency must satisfy 1 <= per_account <= max_concurrency"
            )
        if recover_after_successes < 1:
            raise ValueError("recover_after_successes must be >= 1")
        if base_backoff_sec < 0.0 or max_backoff_sec < base_backoff_sec:
            raise ValueError("Invalid backoff bounds")

        self._min_concurrency = min_concurrency
        self._max_concurrency = max_concurrency
        self._current_limit = initial_concurrency
        self._per_account_max = per_account_concurrency
        self._recover_after = recover_after_successes
        self._base_backoff_sec = base_backoff_sec
        self._max_backoff_sec = max_backoff_sec
        self._clock = clock or time.monotonic
        self._jitter = jitter or random.uniform
        self._sleep = sleep or asyncio.sleep

        self._cond = asyncio.Condition()
        self._in_flight = 0
        self._consecutive_429 = 0
        self._success_streak = 0
        self._cooldown_until = 0.0
        self._accounts: dict[str, _AccountRateState] = {}

    @staticmethod
    def _normalize_account_id(account_id: str | None) -> str | None:
        if account_id is None:
            return None
        clean = str(account_id).strip()
        return clean or None

    def _get_or_create_bucket(self, account_id: str) -> _AccountRateState:
        bucket = self._accounts.get(account_id)
        if bucket is None:
            bucket = _AccountRateState(current_limit=self._per_account_max)
            self._accounts[account_id] = bucket
        return bucket

    @property
    def current_limit(self) -> int:
        return self._current_limit

    @property
    def in_flight(self) -> int:
        return self._in_flight

    def cooldown_remaining(self, account_id: str | None = None) -> float:
        """Return remaining cooldown seconds (max of global and optional per-account cooldown)."""
        now = self._clock()
        rem = max(0.0, self._cooldown_until - now)
        key = self._normalize_account_id(account_id)
        if key is not None:
            bucket = self._accounts.get(key)
            if bucket is not None:
                rem = max(rem, max(0.0, bucket.cooldown_until - now))
        return round(rem, 3)

    def _compute_backoff(self, consecutive_hits: int, retry_after_sec: float | None) -> float:
        exp_backoff = min(
            self._max_backoff_sec,
            self._base_backoff_sec * float(2 ** min(5, max(0, consecutive_hits - 1))),
        )
        requested = max(0.0, float(retry_after_sec)) if retry_after_sec is not None else 0.0
        base = max(requested, exp_backoff)
        jitter_add = (
            max(0.0, float(self._jitter(0.1 * base, 0.4 * base))) if base > 0 else 0.0
        )
        return float(min(self._max_backoff_sec, base + jitter_add))

    async def acquire(self, account_id: str | None = None) -> None:
        """Wait for cooldown expiration and an available global + per-account concurrency slot."""
        key = self._normalize_account_id(account_id)
        while True:
            wait_sec = 0.0
            async with self._cond:
                now = self._clock()
                bucket = self._get_or_create_bucket(key) if key is not None else None
                global_wait = max(0.0, self._cooldown_until - now)
                acct_wait = (
                    max(0.0, bucket.cooldown_until - now) if bucket is not None else 0.0
                )
                wait_sec = max(global_wait, acct_wait)

                if wait_sec > 0.0:
                    pass
                elif self._in_flight >= self._current_limit:
                    await self._cond.wait()
                    continue
                elif bucket is not None and bucket.in_flight >= bucket.current_limit:
                    await self._cond.wait()
                    continue
                else:
                    self._in_flight += 1
                    if bucket is not None:
                        bucket.in_flight += 1
                    return
            if wait_sec > 0.0:
                await self._sleep(wait_sec)

    async def release(self, account_id: str | None = None) -> None:
        """Release an acquired concurrency slot and wake waiting callers."""
        key = self._normalize_account_id(account_id)
        async with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            if key is not None:
                bucket = self._accounts.get(key)
                if bucket is not None:
                    bucket.in_flight = max(0, bucket.in_flight - 1)
            self._cond.notify_all()

    @asynccontextmanager
    async def slot(self, account_id: str | None = None) -> AsyncIterator[None]:
        """Acquire one bounded execution slot (optionally scoped to `account_id`)."""
        await self.acquire(account_id)
        try:
            yield
        finally:
            await self.release(account_id)

    async def on_rate_limited(
        self,
        account_id: str | None = None,
        retry_after_sec: float | None = None,
    ) -> float:
        """Halve concurrency limit and arm jittered exponential backoff after HTTP 429 / X limit."""
        key = self._normalize_account_id(account_id)
        async with self._cond:
            now = self._clock()
            if key is not None:
                bucket = self._get_or_create_bucket(key)
                bucket.consecutive_429 += 1
                bucket.success_streak = 0
                bucket.current_limit = max(1, bucket.current_limit // 2)
                delay = self._compute_backoff(bucket.consecutive_429, retry_after_sec)
                bucket.cooldown_until = max(bucket.cooldown_until, now + delay)
            else:
                self._consecutive_429 += 1
                self._success_streak = 0
                self._current_limit = max(self._min_concurrency, self._current_limit // 2)
                delay = self._compute_backoff(self._consecutive_429, retry_after_sec)
                self._cooldown_until = max(self._cooldown_until, now + delay)
            self._cond.notify_all()
            return delay

    async def on_success(self, account_id: str | None = None) -> None:
        """Reset 429 streak and gradually restore concurrency up to configured max."""
        key = self._normalize_account_id(account_id)
        async with self._cond:
            if key is not None:
                bucket = self._get_or_create_bucket(key)
                bucket.consecutive_429 = 0
                bucket.success_streak += 1
                if (
                    bucket.current_limit < self._per_account_max
                    and bucket.success_streak >= self._recover_after
                ):
                    bucket.current_limit = min(
                        self._per_account_max, bucket.current_limit + 1
                    )
                    bucket.success_streak = 0
                    self._cond.notify_all()

            self._consecutive_429 = 0
            self._success_streak += 1
            if (
                self._current_limit < self._max_concurrency
                and self._success_streak >= self._recover_after
            ):
                self._current_limit = min(self._max_concurrency, self._current_limit + 1)
                self._success_streak = 0
                self._cond.notify_all()

    def snapshot(self, account_id: str | None = None) -> RateLimitSnapshot:
        """Return an immutable snapshot of global or per-account concurrency and cooldown state."""
        now = self._clock()
        key = self._normalize_account_id(account_id)
        if key is not None:
            bucket = self._accounts.get(key)
            if bucket is None:
                return RateLimitSnapshot(
                    account_id=key,
                    current_limit=self._per_account_max,
                    min_concurrency=1,
                    max_concurrency=self._per_account_max,
                    in_flight=0,
                    consecutive_429=0,
                    cooldown_remaining_sec=0.0,
                )
            remaining = max(0.0, bucket.cooldown_until - now)
            return RateLimitSnapshot(
                account_id=key,
                current_limit=bucket.current_limit,
                min_concurrency=1,
                max_concurrency=self._per_account_max,
                in_flight=bucket.in_flight,
                consecutive_429=bucket.consecutive_429,
                cooldown_remaining_sec=round(remaining, 3),
            )

        remaining = max(0.0, self._cooldown_until - now)
        return RateLimitSnapshot(
            account_id=None,
            current_limit=self._current_limit,
            min_concurrency=self._min_concurrency,
            max_concurrency=self._max_concurrency,
            in_flight=self._in_flight,
            consecutive_429=self._consecutive_429,
            cooldown_remaining_sec=round(remaining, 3),
        )

    def all_snapshots(self) -> dict[str, RateLimitSnapshot]:
        """Return immutable snapshots for all tracked accounts."""
        return {acc: self.snapshot(acc) for acc in sorted(self._accounts)}
