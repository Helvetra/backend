"""
Usage without an account is also counted on wider IPv6 networks and against a
daily ceiling for everyone, so rotating addresses cannot multiply the free
budget (helvetra/backend#146).
"""

from unittest.mock import patch

from app.services import usage_tracker
from app.services.usage_tracker import wider_networks


class RecordingScript:
    """Stand-in for the Redis script: records the call and answers as told."""

    def __init__(self, outcome):
        self.outcome = outcome
        self.keys = None
        self.args = None

    async def __call__(self, keys, args):
        self.keys, self.args = keys, args
        return self.outcome


def tracker_with(outcome):
    tracker = usage_tracker.AnonymousUsageTracker()
    tracker.client = object()
    tracker._check_and_incr = RecordingScript(outcome)
    return tracker


class TestWiderNetworks:
    def test_ipv6_identity_has_two_wider_networks(self):
        assert wider_networks("2001:db8:aaaa:bb01::/64") == [
            ("2001:db8:aaaa:bb00::/56", 4),
            ("2001:db8:aaaa::/48", 16),
        ]

    def test_neighbouring_networks_share_the_wider_ones(self):
        first = wider_networks("2001:db8:aaaa:bb01::/64")
        second = wider_networks("2001:db8:aaaa:bbff::/64")
        other_56 = wider_networks("2001:db8:aaaa:cc01::/64")
        assert first == second
        assert first[0] != other_56[0] and first[1] == other_56[1]

    def test_ipv4_and_unknown_have_none(self):
        assert wider_networks("203.0.113.7") == []
        assert wider_networks("unknown") == []


class TestCountersSentToRedis:
    async def test_ipv6_visitor_is_counted_on_four_counters(self):
        tracker = tracker_with([1, 300, 0])
        with patch.object(usage_tracker, "get_week_key", return_value="2026-W52"):
            result = await tracker.check_and_record_usage("2001:db8:aaaa:bb01::/64", 300)

        keys, args = tracker._check_and_incr.keys, tracker._check_and_incr.args
        assert keys[0] == "usage:anon:2001:db8:aaaa:bb01::/64:2026-W52"
        assert keys[1] == "usage:anon:2001:db8:aaaa:bb00::/56:2026-W52"
        assert keys[2] == "usage:anon:2001:db8:aaaa::/48:2026-W52"
        assert keys[3].startswith("usage:no-account-everyone:")
        limits = args[1::2]
        assert limits == [1_000, 4_000, 16_000, usage_tracker.settings.no_account_daily_characters]
        assert result.allowed is True and result.characters_limit == 1_000

    async def test_web_and_app_share_the_daily_ceiling(self):
        web, ios = tracker_with([1, 1, 0]), tracker_with([1, 1, 0])
        await web.check_and_record_usage("203.0.113.7", 1)
        await ios.check_and_record_ios_usage("203.0.113.7", 1)
        assert web._check_and_incr.keys[-1] == ios._check_and_incr.keys[-1]

    async def test_full_shared_counter_refuses_and_reports_own_usage(self, caplog):
        # counter 3 (the /48) is full; the visitor's own counter stands at 120
        tracker = tracker_with([0, 120, 3])
        result = await tracker.check_and_record_usage("2001:db8:aaaa:bb01::/64", 300)

        assert result.allowed is False
        assert result.characters_used == 120
        assert result.characters_limit == 1_000
        assert "Shared usage limit reached" in caplog.text
        assert "2001:db8:aaaa::/48" in caplog.text

    async def test_signed_in_partial_input_has_no_shared_counters(self):
        tracker = tracker_with([1, 200, 0])
        await tracker.check_and_record_partial_input("user:42", 200, 50_000)
        assert len(tracker._check_and_incr.keys) == 1

    async def test_partial_input_without_account_shares_counters(self):
        tracker = tracker_with([1, 200, 0])
        await tracker.check_and_record_partial_input("ip:2001:db8:aaaa:bb01::/64", 200, 20_000)
        keys = tracker._check_and_incr.keys
        assert len(keys) == 4
        assert keys[-1].startswith("usage:partial-input:no-account-everyone:")
