from ipaddress import IPv4Address
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from trusted_network_registry.discovery import unifi_snmp as snmp
from trusted_network_registry.discovery.unifi import UniFiWANSource


SOURCE = UniFiWANSource("0.0.0", "example", "02:00:00:00:00:01", "WAN2", 2)
ADDRESS = IPv4Address("198.51.100.27")
PARTS = tuple(ADDRESS.packed)


def final_rows(index):
    return (
        (snmp.IF_NAME + (index,), b"secondary"),
        (snmp.IF_OPER_STATUS + (index,), 1),
        (snmp.IPV4_IF_INDEX + PARTS, index),
        (snmp.IP_ADDRESS_ENTRY + (4, 1, 4) + PARTS, 1),
        (snmp.IP_ADDRESS_ENTRY + (7, 1, 4) + PARTS, 1),
    )


def fixture(index, addresses=None):
    rows = [(snmp.IF_NAME + (7,), b"primary"), (snmp.IF_NAME + (index,), b"secondary")]
    rows.extend(addresses if addresses is not None else [(snmp.IPV4_IF_INDEX + PARTS, index)])

    async def next_query(oids):
        return (next(((oid, value) for oid, value in sorted(rows) if oid > oids[0]), (oids[0], None)),)

    return next_query


class SNMPSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_name_resolves_fresh_index_and_checks_exact_rows(self):
        for index in (9, 41):
            expected = final_rows(index)
            get_query = AsyncMock(return_value=expected)
            self.assertEqual(await snmp._read_assignment(fixture(index), get_query, "secondary"), ADDRESS)
            get_query.assert_awaited_once_with(tuple(oid for oid, _ in expected))

    async def test_rejects_missing_multiple_or_stale_rows(self):
        for addresses in ([], [(snmp.IPV4_IF_INDEX + PARTS, 9), (snmp.IPV4_IF_INDEX + (203, 0, 113, 1), 9)]):
            get_query = AsyncMock()
            with self.assertRaises(snmp.UniFiSNMPError):
                await snmp._read_assignment(fixture(9, addresses), get_query, "secondary")
            get_query.assert_not_called()
        for offset in (0, 1, 2, 3, 4):
            rows = list(final_rows(9))
            rows[offset] = (rows[offset][0], 2)
            with self.assertRaises(snmp.UniFiSNMPError):
                await snmp._read_assignment(fixture(9), AsyncMock(return_value=tuple(rows)), "secondary")

    async def test_column_stops_on_cutoff_or_nonadvancing_reply(self):
        for repeats in (True, False):
            async def next_query(oids):
                cursor = oids[0]
                index = 1 if repeats or cursor == snmp.IF_NAME else cursor[-1] + 1
                return ((snmp.IF_NAME + (index,), b"other"),)
            get_query = AsyncMock()
            with self.assertRaises(snmp.UniFiSNMPError):
                await snmp._read_assignment(next_query, get_query, "secondary")
            get_query.assert_not_called()

    async def test_column_allows_exact_row_limit_with_terminal_response(self):
        async def next_query(oids):
            cursor = oids[0]
            index = 1 if cursor == snmp.IF_NAME else cursor[-1] + 1
            if index > snmp.ROW_LIMIT:
                return ((cursor, None),)
            return ((snmp.IF_NAME + (index,), b"other"),)

        self.assertEqual(len(await snmp._column(next_query, snmp.IF_NAME, 1)), snmp.ROW_LIMIT)

    async def test_sdk_auth_priv_pins_engine_and_only_uses_gets(self):
        class Octets(bytes):
            def asOctets(self):
                return bytes(self)

        engine_id = bytes.fromhex("8000000001")
        index = 9
        expected = final_rows(index)

        def varbinds(rows):
            return tuple((oid, Octets(value) if isinstance(value, bytes) else value) for oid, value in rows)

        outside = (((1, 3, 6, 1, 6, 3), 1),)
        next_results = [
            (None, 0, 0, varbinds([(snmp.IF_NAME + (index,), b"secondary")])),
            (None, 0, 0, outside),
            (None, 0, 0, varbinds([(snmp.IPV4_IF_INDEX + PARTS, index)])),
            (None, 0, 0, outside),
        ]
        sdk = SimpleNamespace(
            SnmpEngine=Mock(), UsmUserData=Mock(), ContextData=Mock(), ObjectType=tuple, ObjectIdentity=tuple,
            UdpTransportTarget=SimpleNamespace(create=AsyncMock()),
            next_cmd=AsyncMock(side_effect=next_results),
            get_cmd=AsyncMock(return_value=(None, 0, 0, varbinds(expected))),
            usmHMACSHAAuthProtocol=(1, 3, 6, 1, 6, 3, 10, 1, 1, 3),
            usmAesCfb128Protocol=(1, 3, 6, 1, 6, 3, 10, 1, 2, 4),
        )
        with (
            patch.object(snmp, "_load_snmp", return_value=(sdk, int, Octets, type(None))),
            patch.object(snmp, "current_wan_assignment", side_effect=lambda value, **_: value),
        ):
            gateway = IPv4Address(0x0A000001)  # synthetic local target; SDK transport is mocked
            observed = await snmp.observe_wan(source=SOURCE, interface_name="secondary", gateway=gateway,
                                              engine_id=engine_id, username="example", auth_key="fixture-auth",
                                              privacy_key="fixture-privacy")
        self.assertEqual(observed.assignment.ipv4, ADDRESS)
        sdk.UdpTransportTarget.create.assert_awaited_once_with((str(gateway), 161), timeout=1, retries=0)
        sdk.UsmUserData.assert_called_once_with("example", "fixture-auth", "fixture-privacy",
                                               authProtocol=sdk.usmHMACSHAAuthProtocol,
                                               privProtocol=sdk.usmAesCfb128Protocol,
                                               securityEngineId=Octets(engine_id))
        sdk.ContextData.assert_called_once_with(contextEngineId=Octets(engine_id))
        self.assertEqual(sdk.next_cmd.await_count, 4)
        sdk.get_cmd.assert_awaited_once()
        self.assertEqual(sdk.get_cmd.await_args.args[4:], tuple(oid for oid, _ in expected))
        sdk.SnmpEngine.return_value.close_dispatcher.assert_called_once()

    async def test_sdk_engine_rejection_stops_poll_and_closes_dispatcher(self):
        plausible_row = ((snmp.IF_NAME + (9,), b"secondary"),)
        sdk = SimpleNamespace(
            SnmpEngine=Mock(), UsmUserData=Mock(), ContextData=Mock(), ObjectType=tuple, ObjectIdentity=tuple,
            UdpTransportTarget=SimpleNamespace(create=AsyncMock()),
            next_cmd=AsyncMock(return_value=(object(), 0, 0, plausible_row)), get_cmd=AsyncMock(),
            usmHMACSHAAuthProtocol=object(), usmAesCfb128Protocol=object(),
        )
        with (
            patch.object(snmp, "_load_snmp", return_value=(sdk, int, bytes, type(None))),
            patch.object(snmp, "current_wan_assignment") as qualify,
        ):
            with self.assertRaisesRegex(snmp.UniFiSNMPError, "^SNMPv3 query failed$"):
                await snmp.observe_wan(
                    source=SOURCE, interface_name="secondary", gateway=IPv4Address(0x0A000001),
                    engine_id=bytes.fromhex("8000000001"), username="example", auth_key="fixture-auth",
                    privacy_key="fixture-privacy",
                )

        sdk.next_cmd.assert_awaited_once()
        sdk.get_cmd.assert_not_called()
        qualify.assert_not_called()
        sdk.SnmpEngine.return_value.close_dispatcher.assert_called_once()
