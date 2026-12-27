"""
Anonymous usage tracking service.
Tracks character usage by IP address: weekly limits for anonymous users, and a
monthly budget for unverified iOS app requests. Also tracks how long an IP has
been using Helvetra without an account.
"""

import ipaddress
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import redis.asyncio as redis

from app.config import get_settings
from app.core.tiers import Tier, get_tier_config

settings = get_settings()
logger = logging.getLogger(__name__)


@dataclass
class UsageResult:
    """Result of usage check."""

    allowed: bool
    characters_used: int
    characters_limit: int
    characters_remaining: int
    reset_at: int  # Unix timestamp


def get_week_key() -> str:
    """Get the current ISO week identifier (YYYY-WW)."""
    now = datetime.now(timezone.utc)
    return now.strftime("%G-W%V")


# How long a visitor may translate without an account, counted from their
# first anonymous translation. After that an account is required.
ANONYMOUS_TRIAL_DAYS = 28
# How long the first-use date is remembered. An IP seen again after this
# starts a new trial, which keeps the stored data bounded.
_FIRST_SEEN_TTL_SECONDS = 365 * 24 * 60 * 60


def get_month_key() -> str:
    """Get the current month identifier (YYYY-MM)."""
    return datetime.now(timezone.utc).strftime("%Y-%m")


def next_month_start() -> int:
    """Unix timestamp of the first day of next month, 00:00 UTC."""
    now = datetime.now(timezone.utc)
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp())


# Atomic check-and-increment in Redis over several counters at once: the
# request is recorded only if it fits under every limit, and then on all of
# them. Lua scripts run as a single Redis command, so two concurrent requests
# cannot both pass at limit-ε (helvetra/backend#99), and a request refused by
# one counter does not use up the others (helvetra/backend#146).
# KEYS: the counters, the caller's own first. ARGV: cost, then limit and TTL
# per counter. Returns {allowed, own counter value, index of the full counter}.
_CHECK_AND_INCR_LUA = """
local cost = tonumber(ARGV[1])
for i = 1, #KEYS do
    local current = tonumber(redis.call("GET", KEYS[i]) or "0")
    if current + cost > tonumber(ARGV[2 * i]) then
        return {0, tonumber(redis.call("GET", KEYS[1]) or "0"), i}
    end
end
local own = 0
for i = 1, #KEYS do
    local new = redis.call("INCRBY", KEYS[i], cost)
    redis.call("EXPIRE", KEYS[i], tonumber(ARGV[2 * i + 1]))
    if i == 1 then
        own = new
    end
end
return {1, own, 0}
"""

# An IPv6 user controls far more than one /64: home lines get a /56, tunnel
# brokers and hosting providers hand out a /48 with 65,536 of them. Usage is
# therefore also counted on these wider networks, with limits a few times the
# per-/64 one. Measured in December 2026, no /48 held more than two users, so
# these only stop someone rotating through a block.
_WIDER_IPV6_NETWORKS = ((56, 4), (48, 16))


def wider_networks(identity: str) -> list[tuple[str, int]]:
    """
    For an IPv6 /64 identity, return the wider networks that contain it, each
    with the factor by which its limit exceeds the per-/64 limit. Empty for
    IPv4 and for anything that is not a network.
    """
    try:
        network = ipaddress.ip_network(identity, strict=False)
    except ValueError:
        return []
    if network.version != 6:
        return []
    return [
        (str(network.supernet(new_prefix=prefix)), factor)
        for prefix, factor in _WIDER_IPV6_NETWORKS
        if prefix < network.prefixlen
    ]


# Daily counters shared by everyone who translates without an account. Web
# visitors and unverified app requests draw on the same one.
_EVERYONE_CHARACTERS_KEY = "usage:no-account-everyone"
_EVERYONE_PARTIAL_INPUT_KEY = "usage:partial-input:no-account-everyone"


@dataclass(frozen=True)
class _Counter:
    """One Redis counter a request must fit under."""

    key: str
    limit: int
    scope: str  # what the counter covers, for the log line when it is full
    ttl_seconds: int | None = None  # own lifetime; the caller's when unset


class AnonymousUsageTracker:
    """Redis-based tracker for anonymous user character usage."""

    def __init__(self):
        """Initialize tracker with Redis connection."""
        self.client: redis.Redis | None = None
        self._check_and_incr = None

    async def connect(self):
        """Establish Redis connection + register Lua script."""
        if self.client is None:
            self.client = redis.from_url(settings.redis_url)
            self._check_and_incr = self.client.register_script(_CHECK_AND_INCR_LUA)

    async def close(self):
        """Close Redis connection."""
        if self.client:
            await self.client.aclose()
            self.client = None
            self._check_and_incr = None

    async def _check_and_record(
        self,
        redis_key: str,
        characters: int,
        limit: int,
        ttl_seconds: int,
        reset_at: int,
        shared: list[_Counter] | None = None,
    ) -> UsageResult:
        """
        Atomically check `characters` against `limit` for one key and record
        it. `shared` counters (wider networks, everyone without an account)
        must have room too; the result always describes the caller's own key.
        """
        await self.connect()

        counters = [_Counter(redis_key, limit, "own")] + (shared or [])
        args: list[int] = [characters]
        for counter in counters:
            args += [counter.limit, counter.ttl_seconds or ttl_seconds]
        outcome = await self._check_and_incr(keys=[c.key for c in counters], args=args)
        allowed, usage = bool(int(outcome[0])), int(outcome[1])
        full_index = int(outcome[2]) if len(outcome) > 2 else 0

        if not allowed and full_index > 1:
            full = counters[full_index - 1]
            # A shared counter filling up means volume no single visitor
            # produces: worth a look, so it is logged loudly.
            logger.error(
                "Shared usage limit reached: scope=%s limit=%d key=%s",
                full.scope, full.limit, full.key,
            )

        return UsageResult(
            allowed=allowed,
            characters_used=usage,
            characters_limit=limit,
            characters_remaining=max(0, limit - usage),
            reset_at=reset_at,
        )

    @staticmethod
    def _shared_counters(
        prefix: str,
        identity: str,
        period: str,
        limit: int,
        everyone_key: str,
        everyone_limit: int,
    ) -> list[_Counter]:
        """Counters shared with others: wider IPv6 networks, then everyone without an account."""
        counters = [
            _Counter(f"{prefix}:{network}:{period}", limit * factor, f"ipv6 {network}")
            for network, factor in wider_networks(identity)
        ]
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        counters.append(
            _Counter(
                f"{everyone_key}:{today}",
                everyone_limit,
                "everyone without an account",
                ttl_seconds=2 * 24 * 60 * 60,  # day + buffer
            )
        )
        return counters

    async def check_and_record_usage(
        self, ip_address: str, characters: int
    ) -> UsageResult:
        """
        Atomically check whether `characters` fits under the weekly limit
        for this IP and record the usage in the same Redis round-trip.
        """
        now = datetime.now(timezone.utc)
        days_until_monday = (7 - now.weekday()) % 7 or 7
        next_monday = now.replace(
            hour=0, minute=0, second=0, microsecond=0
        ) + timedelta(days=days_until_monday)

        limit = get_tier_config(Tier.ANONYMOUS).period_limit
        return await self._check_and_record(
            f"usage:anon:{ip_address}:{get_week_key()}",
            characters,
            limit,
            8 * 24 * 60 * 60,  # week + buffer
            int(next_monday.timestamp()),
            shared=self._shared_counters(
                "usage:anon", ip_address, get_week_key(), limit,
                _EVERYONE_CHARACTERS_KEY, settings.no_account_daily_characters,
            ),
        )

    async def check_and_record_ios_usage(
        self, ip_address: str, characters: int
    ) -> UsageResult:
        """
        Atomically check and record usage for an unverified iOS app request
        against the free plan's monthly budget, counted per IP.
        """
        limit = get_tier_config(Tier.FREE).period_limit
        return await self._check_and_record(
            f"usage:ios:{ip_address}:{get_month_key()}",
            characters,
            limit,
            32 * 24 * 60 * 60,  # month + buffer
            next_month_start(),
            shared=self._shared_counters(
                "usage:ios", ip_address, get_month_key(), limit,
                _EVERYONE_CHARACTERS_KEY, settings.no_account_daily_characters,
            ),
        )

    async def check_and_record_unverified_usage(
        self, user_id: str, characters: int, limit: int
    ) -> UsageResult:
        """
        Atomically check and record weekly usage for an account whose email
        verification is overdue, against the limit of a visitor without account.
        """
        now = datetime.now(timezone.utc)
        days_until_monday = (7 - now.weekday()) % 7 or 7
        next_monday = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
            days=days_until_monday
        )
        return await self._check_and_record(
            f"usage:unverified:{user_id}:{get_week_key()}",
            characters,
            limit,
            8 * 24 * 60 * 60,  # week + buffer
            int(next_monday.timestamp()),
        )

    async def check_and_record_purchase_usage(
        self, original_transaction_id: str, characters: int
    ) -> UsageResult:
        """
        Atomically check and record usage for a subscription bought in the app
        and used without an account, against that plan's monthly limit. Keyed
        by the purchase, so a transaction passed around is one shared budget,
        not one per device.
        """
        return await self._check_and_record(
            f"usage:purchase:{original_transaction_id}:{get_month_key()}",
            characters,
            get_tier_config(Tier.PRO).period_limit,
            32 * 24 * 60 * 60,  # month + buffer
            next_month_start(),
        )

    async def check_and_record_partial_input(
        self, identity: str, characters: int, limit: int
    ) -> UsageResult:
        """
        Atomically check and record how much text one account or network has
        sent to the model through partial translations today. Partial requests
        are charged by segment only, so this bounds what they can cost.
        """
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        tomorrow = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        # Requests without an account are identified as "ip:<network>" and
        # also share the wider-network and everyone counters.
        shared = None
        if identity.startswith("ip:"):
            shared = self._shared_counters(
                "usage:partial-input:ip", identity[3:], today, limit,
                _EVERYONE_PARTIAL_INPUT_KEY, settings.no_account_daily_partial_input,
            )
        return await self._check_and_record(
            f"usage:partial-input:{identity}:{today}",
            characters,
            limit,
            2 * 24 * 60 * 60,  # day + buffer
            int(tomorrow.timestamp()),
            shared=shared,
        )

    async def count_model_call(self) -> int:
        """Count one model call for today across the whole service; return today's total."""
        await self.connect()
        key = f"model-calls:{datetime.now(timezone.utc).strftime('%Y-%m-%d')}"
        total = await self.client.incr(key)
        if total == 1:
            await self.client.expire(key, 2 * 24 * 60 * 60)
        return int(total)

    async def anonymous_trial_ended(self, ip_address: str) -> bool:
        """
        Record the first anonymous use from this IP and report whether its
        free period without an account is over.
        """
        await self.connect()
        key = f"usage:anon-first-seen:{ip_address}"
        now = int(datetime.now(timezone.utc).timestamp())
        await self.client.set(key, now, nx=True, ex=_FIRST_SEEN_TTL_SECONDS)
        first_seen = int(await self.client.get(key) or now)
        return now - first_seen > ANONYMOUS_TRIAL_DAYS * 24 * 60 * 60

    async def get_usage(self, ip_address: str) -> UsageResult:
        """Get current usage without recording anything."""
        await self.connect()

        config = get_tier_config(Tier.ANONYMOUS)
        limit = config.period_limit
        week_key = get_week_key()
        redis_key = f"usage:anon:{ip_address}:{week_key}"

        current = await self.client.get(redis_key)
        current_usage = int(current or 0)

        # Calculate reset time (next Monday 00:00 UTC)
        now = datetime.now(timezone.utc)
        days_until_monday = (7 - now.weekday()) % 7 or 7
        next_monday = now.replace(
            hour=0, minute=0, second=0, microsecond=0
        ) + timedelta(days=days_until_monday)
        reset_at = int(next_monday.timestamp())

        return UsageResult(
            allowed=current_usage < limit,
            characters_used=current_usage,
            characters_limit=limit,
            characters_remaining=max(0, limit - current_usage),
            reset_at=reset_at,
        )


# Global tracker instance
anonymous_usage_tracker = AnonymousUsageTracker()
