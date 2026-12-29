from datetime import datetime, timedelta, timezone
from dataclasses import replace
from io import BytesIO, StringIO
from contextlib import redirect_stdout
from ipaddress import IPv4Address
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from trusted_network_registry.cli import main
from trusted_network_registry.discovery.unifi import UniFiWANAssignment
from trusted_network_registry.discovery.unifi_snmp import SNMPObservation, UniFiSNMPError
from trusted_network_registry.unifi_observation import (
    INGRESS_KEY, MAX_BODY_BYTES, ObservationError, load_observation_config,
    read_current_observation, submit_observation, verify_observation,
)


MODULE = "trusted_network_registry.unifi_observation"
EXAMPLE = Path(__file__).resolve().parents[2] / "deploy/synology/observation-config.example.toml"
EXAMPLE_IPV4 = "198.51.100.27"
STORAGE_ENV = {"UNIFI_OBSERVATION_ACCESS_KEY": "fixture-id", "UNIFI_OBSERVATION_SECRET_KEY": "fixture-key"}
POLL_ENV = {**STORAGE_ENV, "UNIFI_SNMP_USER": "fixture-user", "UNIFI_SNMP_AUTH_KEY": "fixture-auth",
            "UNIFI_SNMP_PRIV_KEY": "fixture-privacy"}


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.config = replace(load_observation_config(EXAMPLE), gateway=IPv4Address(0x0A000001))
        self.started = datetime.now(timezone.utc) - timedelta(seconds=2)
        self.completed = self.started + timedelta(seconds=1)
        self.record = {"schema_version": 1, "source": self.config.pin(), "ipv4": EXAMPLE_IPV4,
                       "read_started_at": self.started.isoformat().replace("+00:00", "Z"),
                       "read_completed_at": self.completed.isoformat().replace("+00:00", "Z")}

    def body(self, **changes):
        return json.dumps({**self.record, **changes}).encode()

    def test_fresh_observation_keeps_original_expiry(self):
        with patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True):
            accepted = verify_observation(self.body(), self.config, self.started + timedelta(minutes=4))
            self.assertEqual(accepted.observed_at, self.started)
            self.assertEqual(accepted.expires_at, self.started + timedelta(minutes=5))
            with self.assertRaises(ObservationError):
                verify_observation(self.body(), self.config, accepted.expires_at)

    def test_rejects_source_clock_and_address_mismatches(self):
        bodies = [self.body(source={**self.config.pin(), field: value})
                  for field, value in (("engine_id", "8000000002"), ("wan_id", "WAN1"), ("interface_name", "other"))]
        bodies.extend((self.body(ipv4=19851), self.body(schema_version=True),
                       self.body(read_completed_at=self.record["read_started_at"][:-1]),
                       self.body(read_completed_at="2099-01-01T00:00:00Z"),
                       self.body(read_started_at="2099-01-01T00:00:00Z"),
                       self.body(extra="unsupported")))
        with patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True):
            for body in bodies:
                with self.assertRaises(ObservationError):
                    verify_observation(body, self.config, self.completed)
        with self.assertRaises(ObservationError):
            verify_observation(self.body(ipv4="100.64.0.1"), self.config, self.completed)

    def test_duplicate_key_and_deep_json_fail_with_sanitized_errors(self):
        with patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True):
            otherwise_valid = self.body()[:-1] + b', "ipv4": "198.51.100.27"}'
            with self.assertRaisesRegex(ObservationError, "duplicate observation field"):
                verify_observation(otherwise_valid, self.config, self.completed)
        nested = b"[" * 2048 + b"]" * 2048
        with self.assertRaisesRegex(ObservationError, "malformed observation JSON|unexpected observation fields"):
            verify_observation(nested, self.config, self.completed)
        with patch(f"{MODULE}.json.loads", side_effect=RecursionError):
            with self.assertRaisesRegex(ObservationError, "malformed observation JSON"):
                verify_observation(nested, self.config, self.completed)

    def test_observation_config_rejects_same_bucket_and_unsafe_endpoint(self):
        config_text = EXAMPLE.read_text()
        for changed in (config_text.replace("example-registry", "example-observations"),
                        config_text.replace("https://example.com", "https://user@example.com"),
                        config_text.replace('wan_id = "WAN2"', 'wan_id = "WAN1"'),
                        config_text + '\n[poll]\ngateway_ipv4 = "192.0.2.1"\n'):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "config.toml"
                path.write_text(changed)
                with self.assertRaises(ObservationError):
                    load_observation_config(path)

    def test_submit_puts_only_observation_bucket_and_never_on_poll_failure(self):
        client = Mock()
        assignment = UniFiWANAssignment(self.config.source, self.started, IPv4Address(EXAMPLE_IPV4), True)
        fixture = SNMPObservation(assignment, self.completed)
        with (
            patch(f"{MODULE}.create_s3_client", return_value=client) as factory,
            patch(f"{MODULE}.observe_wan", new_callable=AsyncMock, return_value=fixture) as poll,
            patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True),
        ):
            submit_observation(self.config, POLL_ENV)
            poll.side_effect = UniFiSNMPError("fixture failure")
            with self.assertRaises(UniFiSNMPError):
                submit_observation(self.config, POLL_ENV)
        client.put_object.assert_called_once_with(Bucket=self.config.bucket, Key=INGRESS_KEY,
                                                 Body=client.put_object.call_args.kwargs["Body"],
                                                 ContentType="application/json")
        self.assertEqual(json.loads(client.put_object.call_args.kwargs["Body"]), self.record)
        self.assertFalse(client.get_object.called)
        self.assertEqual(factory.call_args.args[:2], ("fixture-id", "fixture-key"))
        self.assertIs(factory.call_args.kwargs["bounded"], True)

    def test_missing_credentials_and_failed_put_do_not_retry(self):
        client = Mock()
        client.put_object.side_effect = RuntimeError("private backend detail")
        assignment = UniFiWANAssignment(self.config.source, self.started, IPv4Address(EXAMPLE_IPV4), True)
        fixture = SNMPObservation(assignment, self.completed)
        with (
            patch(f"{MODULE}.create_s3_client", return_value=client) as factory,
            patch(f"{MODULE}.observe_wan", new_callable=AsyncMock, return_value=fixture) as poll,
            patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True),
        ):
            with self.assertRaisesRegex(ObservationError, "UNIFI_SNMP_USER"):
                submit_observation(self.config, STORAGE_ENV)
            factory.assert_not_called()
            poll.assert_not_called()
            with self.assertRaisesRegex(ObservationError, "outcome unverified") as raised:
                submit_observation(self.config, POLL_ENV)
        self.assertNotIn("private backend detail", str(raised.exception))
        client.put_object.assert_called_once()

    def test_reader_is_bounded_and_never_writes(self):
        client = Mock()
        body = self.body()
        stream = BytesIO(body)
        with (
            patch(f"{MODULE}.create_s3_client", return_value=client),
            patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True),
        ):
            client.get_object.return_value = {"ContentLength": len(body), "Body": stream}
            self.assertEqual(read_current_observation(self.config, STORAGE_ENV).observed_at, self.started)
            self.assertTrue(stream.closed)
            for length in (MAX_BODY_BYTES + 1, len(body) - 1, len(body) + 1, None):
                malformed = BytesIO(body)
                client.get_object.return_value = {"ContentLength": length, "Body": malformed}
                with self.assertRaises(ObservationError):
                    read_current_observation(self.config, STORAGE_ENV)
                self.assertTrue(malformed.closed)
        client.get_object.assert_called_with(Bucket=self.config.bucket, Key=INGRESS_KEY)
        client.put_object.assert_not_called()

    def test_reader_cli_emits_only_status(self):
        with patch("trusted_network_registry.cli.read_current_observation"), redirect_stdout(StringIO()) as output:
            self.assertEqual(main(["verify-unifi-observation", "--config", str(EXAMPLE)]), 0)
        self.assertEqual(json.loads(output.getvalue()), {"status": "observation_verified"})
