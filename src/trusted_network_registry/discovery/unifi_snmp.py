"""Read one pinned gateway interface through bounded SNMPv3 authPriv queries."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address, IPv4Network
from typing import Any

from .unifi import UniFiWANAssignment, UniFiWANSource, current_wan_assignment


IF_NAME = (1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 1)
IF_OPER_STATUS = (1, 3, 6, 1, 2, 1, 2, 2, 1, 8)
IP_ADDRESS_ENTRY = (1, 3, 6, 1, 2, 1, 4, 34, 1)
IPV4_IF_INDEX = IP_ADDRESS_ENTRY + (3, 1, 4)
ROW_LIMIT = 64
POLL_SECONDS = 10
MANAGEMENT_NETWORKS = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
OID = tuple[int, ...]
VarBind = tuple[OID, int | bytes | None]
Query = Callable[[tuple[OID, ...]], Awaitable[tuple[VarBind, ...]]]


class UniFiSNMPError(ValueError):
    """The exact gateway did not supply an eligible, coherent observation."""


@dataclass(frozen=True, repr=False)
class SNMPObservation:
    assignment: UniFiWANAssignment
    completed_at: datetime


def is_management_ipv4(gateway: IPv4Address) -> bool:
    return any(gateway in network for network in MANAGEMENT_NETWORKS)


def _load_snmp() -> tuple[Any, type, type, type]:
    try:
        from pysnmp.hlapi.v3arch import asyncio as sdk
        from pysnmp.proto.rfc1902 import Integer32, OctetString
        from pysnmp.proto.rfc1905 import EndOfMibView
    except ImportError:
        raise UniFiSNMPError("install the nas-observer extra to poll SNMP") from None
    return sdk, Integer32, OctetString, EndOfMibView


async def _column(next_query: Query, prefix: OID, suffix_length: int) -> list[VarBind]:
    rows = []
    cursor = prefix
    for _ in range(ROW_LIMIT + 1):
        ((oid, value),) = await next_query((cursor,))
        if value is None:
            return rows
        if oid <= cursor:
            raise UniFiSNMPError("SNMP column did not advance")
        if oid[:len(prefix)] != prefix:
            return rows
        if len(oid) != len(prefix) + suffix_length or len(rows) == ROW_LIMIT:
            raise UniFiSNMPError("SNMP column is malformed or exceeds its row limit")
        rows.append((oid[len(prefix):], value))
        cursor = oid
    raise UniFiSNMPError("SNMP column did not terminate")


async def _read_assignment(next_query: Query, get_query: Query, interface_name: str) -> IPv4Address:
    names = await _column(next_query, IF_NAME, 1)
    if any(not isinstance(label, bytes) or index[0] < 1 for index, label in names):
        raise UniFiSNMPError("invalid interface-name table")
    indices = [index[0] for index, label in names if label == interface_name.encode("ascii")]
    if len(indices) != 1:
        raise UniFiSNMPError("expected exactly one pinned interface")
    index = indices[0]

    addresses = await _column(next_query, IPV4_IF_INDEX, 4)
    if any(type(value) is not int or value < 1 or max(parts) > 255 or min(parts) < 0
           for parts, value in addresses):
        raise UniFiSNMPError("invalid IPv4 interface-index table")
    matches = [parts for parts, value in addresses if value == index]
    if len(matches) != 1:
        raise UniFiSNMPError("expected exactly one IPv4 on the pinned interface")
    parts = matches[0]
    address_index = (1, 4) + parts
    expected = (
        (IF_NAME + (index,), interface_name.encode("ascii")),
        (IF_OPER_STATUS + (index,), 1),
        (IPV4_IF_INDEX + parts, index),
        (IP_ADDRESS_ENTRY + (4,) + address_index, 1),  # unicast
        (IP_ADDRESS_ENTRY + (7,) + address_index, 1),  # preferred
    )
    if await get_query(tuple(oid for oid, _ in expected)) != expected:
        raise UniFiSNMPError("pinned interface or IPv4 changed or is unavailable")
    return IPv4Address(bytes(parts))


async def observe_wan(
    *, source: UniFiWANSource, interface_name: str, gateway: IPv4Address,
    engine_id: bytes, username: str, auth_key: str, privacy_key: str,
) -> SNMPObservation:
    """Poll one configured management IPv4. No probe, discovery scan, or SET."""
    if source.wan_id != "WAN2":
        raise UniFiSNMPError("only the pinned secondary WAN is eligible")
    if not 5 <= len(engine_id) <= 32:
        raise UniFiSNMPError("a pinned authoritative SNMP engine ID is required")
    if not is_management_ipv4(gateway):
        raise UniFiSNMPError("SNMP endpoint must use a private management IPv4")
    snmp, Integer32, OctetString, EndOfMibView = _load_snmp()

    engine = snmp.SnmpEngine()
    try:
        authoritative_engine = OctetString(engine_id)
        user = snmp.UsmUserData(
            username, auth_key, privacy_key,
            authProtocol=snmp.usmHMACSHAAuthProtocol,
            privProtocol=snmp.usmAesCfb128Protocol,
            securityEngineId=authoritative_engine,
        )
        context = snmp.ContextData(contextEngineId=authoritative_engine)
        started_at = datetime.now(timezone.utc)
        async with asyncio.timeout(POLL_SECONDS):
            target = await snmp.UdpTransportTarget.create((str(gateway), 161), timeout=1, retries=0)

            async def query(command: Any, oids: tuple[OID, ...]) -> tuple[VarBind, ...]:
                error, status, _, rows = await command(
                    engine, user, target, context,
                    *(snmp.ObjectType(snmp.ObjectIdentity(oid)) for oid in oids), lookupMib=False,
                )
                if error or status or len(rows) != len(oids):
                    raise UniFiSNMPError("SNMPv3 query failed")
                decoded = []
                for oid, value in rows:
                    if isinstance(value, Integer32):
                        decoded_value = int(value)
                    elif isinstance(value, OctetString):
                        decoded_value = value.asOctets()
                    elif isinstance(value, EndOfMibView):
                        decoded_value = None
                    else:
                        # Leave the bounded column before interpreting the next
                        # object type outside it, which need not match this column.
                        if command is not snmp.next_cmd or _inside_column(tuple(oid)):
                            raise UniFiSNMPError("unsupported SNMP value")
                        decoded_value = None
                    decoded.append((tuple(oid), decoded_value))
                return tuple(decoded)

            async def next_query(oids: tuple[OID, ...]) -> tuple[VarBind, ...]:
                return await query(snmp.next_cmd, oids)

            async def get_query(oids: tuple[OID, ...]) -> tuple[VarBind, ...]:
                return await query(snmp.get_cmd, oids)

            address = await _read_assignment(next_query, get_query, interface_name)
        completed_at = datetime.now(timezone.utc)
    except UniFiSNMPError:
        raise
    except Exception:
        raise UniFiSNMPError("SNMPv3 poll failed") from None
    finally:
        engine.close_dispatcher()

    assignment = UniFiWANAssignment(source, started_at, address, True)
    if not started_at <= completed_at <= started_at + timedelta(seconds=POLL_SECONDS):
        raise UniFiSNMPError("SNMP observation clock or duration is invalid")
    if current_wan_assignment(assignment, source=source, now=completed_at) is None:
        raise UniFiSNMPError("SNMP poll did not yield a current public IPv4")
    return SNMPObservation(assignment, completed_at)


def _inside_column(oid: OID) -> bool:
    return any(oid[:len(prefix)] == prefix for prefix in (IF_NAME, IPV4_IF_INDEX))
