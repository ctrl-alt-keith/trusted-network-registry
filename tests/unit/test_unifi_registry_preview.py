from copy import deepcopy
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address
from pathlib import Path
import json
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from trusted_network_registry.discovery.unifi import (
    WAN2_CONTINUOUS_WINDOW, WAN_OBSERVATION_WINDOW, UniFiWANAssignment, UniFiWANSource,
)
from trusted_network_registry.schema import SchemaError, validate_registry_document
from trusted_network_registry.unifi_observation import ObservationError, ObservationIneligible
from trusted_network_registry.unifi_registry_preview import preview_unifi_registry, project_wan2, read_wan2_projection


MODULE = "trusted_network_registry.unifi_registry_preview"
STARTED = datetime(2026, 1, 1, 0, 0, 0, 123456, tzinfo=timezone.utc)
PIN = UniFiWANSource("0.0.0", "example", "02:00:00:00:00:01", "WAN2", 2)
ASSIGNMENT = UniFiWANAssignment(PIN, STARTED, IPv4Address("192.0.2.12"), True)


class WAN2RegistryPreviewTests(unittest.TestCase):
    def test_fresh_assignment_preserves_exact_acquisition_window(self):
        with (patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True),
              patch("trusted_network_registry.schema._is_public_unicast", return_value=True)):
            preview = project_wan2(ASSIGNMENT, STARTED + timedelta(seconds=1))
            (entry,) = preview["entries"]
            self.assertEqual(entry["source_type"], "unifi_wan_assignment")
            self.assertEqual(entry["source_ref"], "wan2")
            self.assertEqual(entry["observed_at"], "2026-01-01T00:00:00.123456Z")
            self.assertEqual(entry["expires_at"], "2026-01-01T00:05:00.123456Z")
            self.assertEqual(preview["registry"]["valid_until"], entry["expires_at"])
            longer = deepcopy(preview)
            longer["registry"]["valid_until"] = "2026-01-01T00:05:01Z"
            with self.assertRaisesRegex(SchemaError, "bound the registry validity window"):
                validate_registry_document(longer)
            mixed = deepcopy(preview)
            mixed["entries"].append({**entry, "id": "legacy", "source_type": "meraki_uplink_addresses"})
            with self.assertRaisesRegex(SchemaError, "cannot share a registry"):
                validate_registry_document(mixed)

    def test_expiry_withdraws_slot_and_cgnat_never_enters_it(self):
        with patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True):
            self.assertEqual(project_wan2(ASSIGNMENT, ASSIGNMENT.expires_at)["entries"], [])
        shared = UniFiWANAssignment(PIN, STARTED, IPv4Address("100.64.0.1"), True)
        self.assertEqual(project_wan2(shared, STARTED + timedelta(seconds=1))["entries"], [])

    def test_local_preview_explicitly_empty_and_transport_error_never_writes(self):
        with tempfile.TemporaryDirectory() as folder, patch(
            f"{MODULE}.load_observation_config", return_value=SimpleNamespace(max_observation_age=WAN_OBSERVATION_WINDOW),
        ):
            config, output = Path(folder, "input.toml"), Path(folder, "private.json")
            with patch(f"{MODULE}.read_current_observation", side_effect=ObservationError("unavailable")):
                with self.assertRaises(ObservationError):
                    preview_unifi_registry(config, output)
            self.assertFalse(output.exists())
            with patch(f"{MODULE}.read_current_observation", side_effect=ObservationIneligible("expired")):
                self.assertEqual(preview_unifi_registry(config, output), 0)
            self.assertEqual(json.loads(output.read_text())["entries"], [])
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            with self.assertRaisesRegex(ValueError, "new output file"):
                preview_unifi_registry(config, output)

    def test_read_projection_uses_only_supplied_credentials_and_post_read_clock(self):
        expires = STARTED + WAN2_CONTINUOUS_WINDOW
        supplied = {"UNIFI_OBSERVATION_ACCESS_KEY": "fixture-key"}
        with (
            patch(
                f"{MODULE}.load_observation_config",
                return_value=SimpleNamespace(max_observation_age=WAN2_CONTINUOUS_WINDOW),
            ) as load_config,
            patch(f"{MODULE}.read_current_observation", return_value=ASSIGNMENT) as read,
            patch(f"{MODULE}.datetime") as clock,
            patch("trusted_network_registry.discovery.unifi._is_public_unicast", return_value=True),
            patch("trusted_network_registry.schema._is_public_unicast", return_value=True),
        ):
            clock.now.return_value = STARTED + timedelta(minutes=15)
            document = read_wan2_projection(Path("ingress.toml"), environ=supplied)
            self.assertEqual(document["registry"]["valid_until"], "2026-01-01T00:20:00.123456Z")
            self.assertEqual(len(document["entries"]), 1)
            read.assert_called_once_with(load_config.return_value, supplied, max_age=WAN2_CONTINUOUS_WINDOW)
            with self.assertRaises(SchemaError):
                validate_registry_document(document)
            validate_registry_document(document, wan2_max_age=WAN2_CONTINUOUS_WINDOW)

            clock.now.return_value = expires
            self.assertEqual(read_wan2_projection(Path("ingress.toml"), environ=supplied)["entries"], [])
