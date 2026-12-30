"""Parse one UniFi public WAN change event received over a trusted path."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address
import re
from typing import Iterable

from ..registry import parse_timestamp


WAN_OBSERVATION_WINDOW = timedelta(minutes=5)
WAN2_CONTINUOUS_WINDOW = timedelta(minutes=20)
WAN_EVENT_CLOCK_SKEW = timedelta(seconds=5)
_FIELD = re.compile(r"(?:^| )([A-Za-z][A-Za-z0-9]*)=")
_ESCAPED_VALUE = re.compile(r"(\\[\\=nr])")
_ESCAPES = {r"\\": "\\", r"\=": "=", r"\n": "\n", r"\r": "\r"}
_MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", re.IGNORECASE)


class UniFiWANEventError(ValueError):
    """A record could not be attributed to a fresh, expected WAN change."""


@dataclass(frozen=True, repr=False)
class UniFiWANSource:
    network_version: str
    site: str
    device_mac: str
    wan_id: str
    wan_port: int


@dataclass(frozen=True, repr=False)
class UniFiWANChange:
    source: UniFiWANSource
    observed_at: datetime
    prior_ipv4: IPv4Address
    current_ipv4: IPv4Address


@dataclass(frozen=True, repr=False)
class UniFiWANAssignment:
    """A separate current-state read attributed to the pinned controller and WAN."""

    source: UniFiWANSource
    observed_at: datetime
    ipv4: IPv4Address
    online: bool

    @property
    def expires_at(self) -> datetime:
        return self.observed_at + WAN_OBSERVATION_WINDOW


def current_wan_assignment(
    assignment: UniFiWANAssignment | None,
    *,
    source: UniFiWANSource,
    changes: Iterable[UniFiWANChange] = (),
    now: datetime | None = None,
    max_age: timedelta = WAN_OBSERVATION_WINDOW,
) -> UniFiWANAssignment | None:
    """Accept a current read only; change events can invalidate it without extending it."""
    timestamp = now if now is not None else datetime.now(timezone.utc)
    if (
        assignment is None
        or assignment.source != source
        or assignment.online is not True
        or not isinstance(assignment.ipv4, IPv4Address)
        or not _is_public_unicast(assignment.ipv4)
        or not _within_window(assignment.observed_at, timestamp, max_age)
    ):
        return None
    if any(
        event.source == source and assignment.observed_at - event.observed_at <= WAN_EVENT_CLOCK_SKEW
        for event in changes
    ):
        return None
    return assignment


def parse_wan_change(
    line: str, *, source: UniFiWANSource, now: datetime | None = None,
) -> UniFiWANChange:
    """Read change evidence, without authenticating transport or proving the current assignment."""
    line = line.removesuffix("\n").removesuffix("\r")
    if len(line) > 8192 or any(ord(character) < 32 or ord(character) == 127 for character in line):
        raise UniFiWANEventError("invalid UniFi CEF record framing")

    fields = line.split("|", 7)
    expected_header = ["CEF:0", "Ubiquiti", "UniFi Network", source.network_version, "120", "Public IP Changed", "3"]
    if len(fields) != 8 or fields[:7] != expected_header:
        raise UniFiWANEventError("unexpected UniFi WAN change event header")

    extensions = _extensions(fields[7])
    expected = {
        "UNIFIcategory": "Internet and WAN",
        "UNIFIsite": source.site,
        "UNIFIwanId": source.wan_id,
        "UNIFIwanPort": str(source.wan_port),
    }
    device_mac = extensions.get("UNIFIdeviceMac", "")
    if (
        any(extensions.get(key) != value for key, value in expected.items())
        or not _MAC.fullmatch(device_mac)
        or device_mac.lower() != source.device_mac.lower()
    ):
        raise UniFiWANEventError("unexpected UniFi WAN change event source")

    try:
        observed_at = parse_timestamp(extensions["UNIFIutcTime"])
        prior = IPv4Address(extensions["UNIFIpriorWanIp"])
        current = IPv4Address(extensions["UNIFIwanIp"])
    except (KeyError, ValueError):
        raise UniFiWANEventError("missing or invalid UniFi WAN change values") from None

    timestamp = now if now is not None else datetime.now(timezone.utc)
    if (
        timestamp.utcoffset() is None
        or not -WAN_EVENT_CLOCK_SKEW <= timestamp - observed_at < WAN_OBSERVATION_WINDOW
    ):
        raise UniFiWANEventError("UniFi WAN change event is outside its observation window")
    if current == prior:
        raise UniFiWANEventError("UniFi WAN change event contains identical addresses")
    return UniFiWANChange(source, observed_at, prior, current)


def _within_window(observed_at: datetime, now: datetime, max_age: timedelta) -> bool:
    return (
        observed_at.utcoffset() is not None
        and now.utcoffset() is not None
        and timedelta(0) <= now - observed_at < max_age
    )


def _is_public_unicast(address: IPv4Address) -> bool:
    return address.is_global and not address.is_multicast and not address.is_reserved


def _extensions(extension: str) -> dict[str, str]:
    # The observed producer puts free-form prose at the end. Treat it as opaque
    # so text resembling a CEF field cannot supply or override source evidence.
    extension = extension.partition(" msg=")[0]
    matches = list(_FIELD.finditer(extension))
    if not matches or matches[0].start() != 0:
        raise UniFiWANEventError("malformed UniFi CEF extensions")

    values = {}
    for index, match in enumerate(matches):
        key = match[1]
        end = matches[index + 1].start() if index + 1 < len(matches) else len(extension)
        parts = _ESCAPED_VALUE.split(extension[match.end():end])
        if key in values or any("=" in part or "\\" in part for part in parts[::2]):
            raise UniFiWANEventError("malformed or duplicate UniFi CEF extension")
        values[key] = "".join(_ESCAPES.get(part, part) for part in parts)
    return values
