"""
Rate limiting service using Redis.
Tracks request counts per client (IP address or signed-in account) with
configurable limits.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

import redis.asyncio as redis

from app.config import get_settings

settings = get_settings()


@dataclass
class RateLimitResult:
    """Result of rate limit check."""

    allowed: bool
    remaining: int
    reset_at: int  # Unix timestamp
    retry_after: int | None = None  # Seconds until retry


# KEYS: minute counter, day counter. ARGV: minute limit, day limit.
# Counts the request in both windows only if both have room.
# Returns {allowed, minute count, day count} after the call.
_CHECK_AND_COUNT_LUA = """
local minute = tonumber(redis.call("GET", KEYS[1]) or "0")
local day = tonumber(redis.call("GET", KEYS[2]) or "0")
if minute >= tonumber(ARGV[1]) or day >= tonumber(ARGV[2]) then
    return {0, minute, day}
end
minute = redis.call("INCR", KEYS[1])
if minute == 1 then redis.call("EXPIRE", KEYS[1], 60) end
day = redis.call("INCR", KEYS[2])
if day == 1 then redis.call("EXPIRE", KEYS[2], 86400) end
return {1, minute, day}
"""


class RateLimiter:
    """Redis-based rate limiter with sliding window."""

    def __init__(self):
        """Initialize rate limiter with Redis connection."""
        self.client: redis.Redis | None = None
        self.minute_limit = settings.rate_limit_per_minute
        self.day_limit = settings.rate_limit_per_day

    async def connect(self):
        """Establish Redis connection and register the counting script."""
        if self.client is None:
            self.client = redis.from_url(settings.redis_url)
            self._check_and_count = self.client.register_script(_CHECK_AND_COUNT_LUA)

    async def close(self):
        """Close Redis connection."""
        if self.client:
            await self.client.aclose()
            self.client = None

    async def check_rate_limit(
        self,
        client_key: str,
        minute_limit: int | None = None,
        day_limit: int | None = None,
    ) -> RateLimitResult:
        """
        Check if a client's request is within rate limits, counting it if so.
        Uses the anonymous per-IP limits unless other limits are given.
        Returns result with remaining quota and reset time.
        """
        await self.connect()
        minute_limit = minute_limit or self.minute_limit
        day_limit = day_limit or self.day_limit

        now = datetime.now()
        current_minute = now.strftime("%Y%m%d%H%M")
        current_day = now.strftime("%Y%m%d")

        minute_key = f"rate:minute:{client_key}:{current_minute}"
        day_key = f"rate:day:{client_key}:{current_day}"

        # One atomic step: check both windows, count the request only if it
        # fits. The former read-then-increment let a burst of simultaneous
        # requests all pass (helvetra/backend#152).
        allowed, minute_count, day_count = await self._check_and_count(
            keys=[minute_key, day_key], args=[minute_limit, day_limit]
        )

        if not int(allowed):
            if int(minute_count) >= minute_limit:
                seconds_until_next_minute = 60 - now.second
                return RateLimitResult(
                    allowed=False,
                    remaining=0,
                    reset_at=int(now.timestamp()) + seconds_until_next_minute,
                    retry_after=seconds_until_next_minute,
                )
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            next_midnight = midnight + timedelta(days=1)
            return RateLimitResult(
                allowed=False,
                remaining=0,
                reset_at=int(next_midnight.timestamp()),
                retry_after=int((next_midnight - now).total_seconds()),
            )

        remaining = min(minute_limit - int(minute_count), day_limit - int(day_count))

        return RateLimitResult(
            allowed=True,
            remaining=remaining,
            reset_at=int(now.timestamp()) + (60 - now.second),
        )


# Global rate limiter instance
rate_limiter = RateLimiter()
