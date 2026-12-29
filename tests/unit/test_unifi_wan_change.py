from dataclasses import replace
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address
from pathlib import Path
import unittest
from unittest.mock import patch

from trusted_network_registry.discovery.unifi import (
    WAN_EVENT_CLOCK_SKEW,
    WAN_OBSERVATION_WINDOW,
    UniFiWANAssignment,
    UniFiWANEventError,
    UniFiWANSource,
    current_wan_assignment,
    parse_wan_change,
)
from trusted_network_registry.redaction import assert_public_safe_text


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/sanitized/unifi-wan-change.example.cef"
EVENT = FIXTURE.read_text(encoding="utf-8")
OBSERVED = datetime(2026, 5, 17, 0, 0, 0, 148000, tzinfo=timezone.utc)
SOURCE = UniFiWANSource("11.1.65", "Example Site", "02:00:00:00:00:01", "WAN2", 12)


class UniFiWANChangeTests(unittest.TestCase):
    def test_parses_only_the_two_hosts_and_observation_time(self) -> None:
        assert_public_safe_text(EVENT)
        change = parse_wan_change(EVENT, source=SOURCE, now=OBSERVED + timedelta(seconds=20))
        self.assertEqual(change.observed_at, OBSERVED)
        self.assertEqual(change.prior_ipv4, IPv4Address("203.0.113.5"))
        self.assertEqual(change.current_ipv4, IPv4Address("198.51.100.5"))

    def test_ignores_message_and_never_uses_subnet_for_the_host(self) -> None:
        line = EVENT.replace("198.51.100.5/30", "198.51.100.0/24")
        line = line.partition(" msg=")[0] + " msg=UNIFIwanIp=192.0.2.9 UNIFIwanId=WAN1"
        change = parse_wan_change(line, source=SOURCE, now=OBSERVED)
        self.assertEqual(change.current_ipv4, IPv4Address("198.51.100.5"))

    def test_message_cannot_fill_in_a_missing_evidence_field(self) -> None:
        line = EVENT.replace(" UNIFIwanIp=198.51.100.5", "")
        line = line.partition(" msg=")[0] + " msg=UNIFIwanIp=198.51.100.5"
        with self.assertRaisesRegex(UniFiWANEventError, "missing or invalid"):
            parse_wan_change(line, source=SOURCE, now=OBSERVED)

    def test_valid_cef_escape_does_not_look_like_a_field(self) -> None:
        line = EVENT.replace("Example Site", r"Example Site\=Lab")
        source = replace(SOURCE, site="Example Site=Lab")
        self.assertEqual(parse_wan_change(line, source=source, now=OBSERVED).observed_at, OBSERVED)

    def test_rejects_events_for_other_headers_or_sources(self) -> None:
        for old, new in (
            ("|120|", "|121|"),
            ("|11.1.65|", "|11.1.61|"),
            ("Example Site", "Other Site"),
            ("02:00:00:00:00:01", "02:00:00:00:00:02"),
            ("UNIFIwanId=WAN2", "UNIFIwanId=WAN1"),
            ("UNIFIwanPort=12", "UNIFIwanPort=6"),
        ):
            with self.subTest(field=old), self.assertRaises(UniFiWANEventError):
                parse_wan_change(EVENT.replace(old, new), source=SOURCE, now=OBSERVED)

    def test_rejects_duplicates_and_invalid_hosts_without_echoing_values(self) -> None:
        for line, reason in (
            (EVENT.replace(" msg=", " UNIFIwanIp=192.0.2.9 msg="), "duplicate"),
            (EVENT.replace("UNIFIwanIp=198.51.100.5", "UNIFIwanIp=198.51.100.5/30"), "invalid"),
            (EVENT.replace("UNIFIpriorWanIp=203.0.113.5", "UNIFIpriorWanIp=198.51.100.5"), "identical"),
            (EVENT.replace("00.148Z", "00.148"), "invalid"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(UniFiWANEventError, reason):
                parse_wan_change(line, source=SOURCE, now=OBSERVED)

    def test_detects_shared_carrier_assignment_without_proposing_it_for_access(self) -> None:
        line = EVENT.replace("198.51.100.5", "100.64.0.5")
        change = parse_wan_change(line, source=SOURCE, now=OBSERVED)
        self.assertEqual(change.current_ipv4, IPv4Address("100.64.0.5"))
        assignment = UniFiWANAssignment(SOURCE, OBSERVED, change.current_ipv4, True)
        self.assertIsNone(current_wan_assignment(assignment, source=SOURCE, now=OBSERVED))

    def test_rejects_future_and_stale_replayed_events(self) -> None:
        for current_time in (
            OBSERVED - WAN_EVENT_CLOCK_SKEW - timedelta(milliseconds=1),
            OBSERVED + WAN_OBSERVATION_WINDOW,
            OBSERVED + timedelta(days=1),
            OBSERVED.replace(tzinfo=None),
        ):
            with self.subTest(current_time=current_time), self.assertRaisesRegex(
                UniFiWANEventError, "outside its observation window"
            ):
                parse_wan_change(EVENT, source=SOURCE, now=current_time)


class UniFiWANAssignmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.change = parse_wan_change(EVENT, source=SOURCE, now=OBSERVED)
        self.assignment = UniFiWANAssignment(SOURCE, OBSERVED, self.change.current_ipv4, True)

    def test_cold_start_and_replayed_events_without_current_state_are_ineligible(self) -> None:
        for events in ([], [self.change], [self.change, self.change]):
            with self.subTest(event_count=len(events)):
                self.assertIsNone(current_wan_assignment(None, source=SOURCE, now=OBSERVED, changes=events))

    @patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True)
    def test_quiet_or_missed_events_do_not_refresh_a_previous_assignment(self, _public_unicast) -> None:
        near_expiry = self.assignment.expires_at - timedelta(milliseconds=1)
        self.assertIs(current_wan_assignment(self.assignment, source=SOURCE, now=near_expiry), self.assignment)
        self.assertIsNone(current_wan_assignment(
            self.assignment, source=SOURCE, now=self.assignment.expires_at,
        ))
        current = replace(self.assignment, ipv4=self.change.prior_ipv4, observed_at=self.assignment.expires_at)
        self.assertIs(current_wan_assignment(current, source=SOURCE, now=current.observed_at), current)

    @patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True)
    def test_newer_event_invalidates_old_assignment_regardless_of_order_or_duplicates(self, _public_unicast) -> None:
        newer = replace(self.change, observed_at=OBSERVED + timedelta(seconds=10))
        now = OBSERVED + timedelta(seconds=20)
        for events in ([newer, self.change, newer], [self.change, newer], [self.change]):
            with self.subTest(events=len(events)):
                self.assertIsNone(current_wan_assignment(self.assignment, source=SOURCE, now=now, changes=events))

        current = replace(self.assignment, observed_at=now)
        accepted = current_wan_assignment(current, source=SOURCE, now=now, changes=[newer, self.change])
        self.assertIs(accepted, current)
        self.assertEqual(accepted.expires_at, now + WAN_OBSERVATION_WINDOW)

    @patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True)
    def test_small_clock_offsets_conservatively_invalidate_the_assignment(self, _public_unicast) -> None:
        for delta in (-WAN_EVENT_CLOCK_SKEW, WAN_EVENT_CLOCK_SKEW):
            with self.subTest(delta=delta):
                read_at = OBSERVED + delta
                assignment = replace(self.assignment, observed_at=read_at)
                change = parse_wan_change(EVENT, source=SOURCE, now=read_at)
                self.assertIsNone(current_wan_assignment(assignment, source=SOURCE, now=read_at, changes=[change]))

    @patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True)
    def test_rejects_wrong_wan_offline_and_future_current_state(self, _public_unicast) -> None:
        wan1 = replace(SOURCE, wan_id="WAN1")
        for assignment in (
            replace(self.assignment, source=wan1),
            replace(self.assignment, online=False),
            replace(self.assignment, observed_at=OBSERVED + timedelta(seconds=1)),
        ):
            self.assertIsNone(current_wan_assignment(assignment, source=SOURCE, now=OBSERVED))
