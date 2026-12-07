from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from trusted_network_registry.config import StaticEntryConfig
from trusted_network_registry.discovery.static import render_static_entries
from trusted_network_registry.publish import publish_once, render_tfvars
from trusted_network_registry.registry import parse_timestamp, render_registry
from trusted_network_registry.schema import SchemaError, validate_registry_document


ROOT = Path(__file__).resolve().parents[2]


class RegistryTests(unittest.TestCase):
    def test_registry_rejects_naive_generation_time(self) -> None:
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            render_registry([], generated_at=datetime(2026, 5, 17))

    def test_timestamp_parser_rejects_date_only_value(self) -> None:
        with self.assertRaisesRegex(ValueError, "must include a UTC time and timezone"):
            parse_timestamp("2026-05-17Z")

    def test_static_cidr_is_canonicalized(self) -> None:
        entries = render_static_entries(
            [
                StaticEntryConfig(
                    id="admin-static-example",
                    cidr="198.51.100.42/24",
                    source_ref="static-admin",
                )
            ]
        )

        self.assertEqual(entries[0]["cidr"], "198.51.100.0/24")
        self.assertEqual(entries[0]["address_family"], "ipv4")

    def test_static_ipv6_cidr_is_canonicalized(self) -> None:
        entries = render_static_entries(
            [
                StaticEntryConfig(
                    id="admin-static-ipv6-example",
                    cidr="2001:db8:100::42/64",
                    source_ref="static-admin-ipv6",
                )
            ]
        )

        self.assertEqual(entries[0]["cidr"], "2001:db8:100::/64")
        self.assertEqual(entries[0]["address_family"], "ipv6")

    def test_example_registry_validates(self) -> None:
        document = json.loads((ROOT / "examples/registry.example.json").read_text())
        validate_registry_document(document)

    def test_registry_rejects_boolean_version_and_counts(self) -> None:
        document = json.loads((ROOT / "examples/registry.example.json").read_text())
        document["schema_version"] = True
        with self.assertRaisesRegex(SchemaError, "schema_version must be 1"):
            validate_registry_document(document)

        document["schema_version"] = 1
        document["entries"] = []
        document["summary"] = {
            "entry_count": 0,
            "static_count": 0,
            "discovered_count": 0,
        }
        for key in document["summary"]:
            with self.subTest(key=key):
                document["summary"][key] = False
                with self.assertRaisesRegex(SchemaError, f"summary.{key} must be 0"):
                    validate_registry_document(document)
                document["summary"][key] = 0

    def test_registry_accepts_integral_float_counts(self) -> None:
        document = json.loads((ROOT / "examples/registry.example.json").read_text())
        for key, value in document["summary"].items():
            with self.subTest(key=key):
                document["summary"][key] = float(value)
                validate_registry_document(document)
                document["summary"][key] = value

        document["entries"] = []
        document["summary"] = {
            "entry_count": 0.0,
            "static_count": 0.0,
            "discovered_count": 0.0,
        }
        validate_registry_document(document)

    def test_registry_rejects_integral_float_version(self) -> None:
        document = json.loads((ROOT / "examples/registry.example.json").read_text())
        document["schema_version"] = 1.0
        with self.assertRaisesRegex(SchemaError, "schema_version must be 1"):
            validate_registry_document(document)

    def test_registry_validation_accepts_ipv6_entries(self) -> None:
        document = json.loads((ROOT / "examples/registry.example.json").read_text())
        ipv6_entries = [
            entry for entry in document["entries"] if entry["address_family"] == "ipv6"
        ]

        self.assertEqual(len(ipv6_entries), 2)
        validate_registry_document(document)

    def test_noncanonical_registry_fails(self) -> None:
        document = json.loads((ROOT / "examples/registry.example.json").read_text())
        cidr = "198.51.100.42/24"
        document["entries"][0]["cidr"] = cidr

        with self.assertRaisesRegex(
            SchemaError,
            r"entries\[0\]\.cidr must be canonical",
        ) as raised:
            validate_registry_document(document)

        self.assertNotIn(cidr, str(raised.exception))
        self.assertNotIn("198.51.100.0/24", str(raised.exception))

    def test_malformed_registry_cidr_does_not_echo_value(self) -> None:
        document = json.loads((ROOT / "examples/registry.example.json").read_text())
        private_cidr = "10.23.45.67/not-a-prefix"
        document["entries"][0]["cidr"] = private_cidr

        with self.assertRaisesRegex(
            SchemaError,
            r"entries\[0\]\.cidr must be a valid CIDR",
        ) as raised:
            validate_registry_document(document)

        self.assertNotIn(private_cidr, str(raised.exception))

    def test_static_registry_entries_reject_universal_cidrs(self) -> None:
        for cidr in ("0.0.0.0/0", "::/0"):
            with self.subTest(cidr=cidr):
                document = json.loads((ROOT / "examples/registry.example.json").read_text())
                document["entries"][0]["cidr"] = cidr
                document["entries"][0]["address_family"] = (
                    "ipv4" if cidr == "0.0.0.0/0" else "ipv6"
                )

                with self.assertRaises(SchemaError) as raised:
                    validate_registry_document(document)

                self.assertIn("universal allow CIDR", str(raised.exception))

    def test_discovered_entry_expiry_must_follow_observation(self) -> None:
        for expires_at in ("2026-05-17T00:00:00Z", "2026-05-16T23:59:59Z"):
            with self.subTest(expires_at=expires_at):
                document = json.loads((ROOT / "examples/registry.example.json").read_text())
                entry = next(item for item in document["entries"] if item["kind"] == "discovered")
                entry["observed_at"] = "2026-05-17T00:00:00Z"
                entry["expires_at"] = expires_at

                with self.assertRaises(SchemaError) as raised:
                    validate_registry_document(document)

                self.assertIn("expires_at must be after observed_at", str(raised.exception))

    def test_registry_rejects_source_type_that_does_not_match_entry_kind(self) -> None:
        document = json.loads((ROOT / "examples/registry.example.json").read_text())
        document["entries"][0]["source_type"] = "meraki_uplink_addresses"

        with self.assertRaisesRegex(
            SchemaError,
            r"entries\[0\]\.source_type must be config for static entries",
        ):
            validate_registry_document(document)

        discovered_index = next(
            index
            for index, entry in enumerate(document["entries"])
            if entry["kind"] == "discovered"
        )
        document["entries"][0]["source_type"] = "config"
        document["entries"][discovered_index]["source_type"] = "config"

        with self.assertRaisesRegex(
            SchemaError,
            rf"entries\[{discovered_index}\]\.source_type must be "
            "meraki_uplink_addresses for discovered entries",
        ):
            validate_registry_document(document)

    def test_registry_rejects_date_only_utc_timestamp(self) -> None:
        document = json.loads((ROOT / "examples/registry.example.json").read_text())
        document["registry"]["generated_at"] = "2026-05-17Z"

        with self.assertRaisesRegex(SchemaError, "must include a UTC time and timezone"):
            validate_registry_document(document)

    def test_publish_once_renders_registry_and_tfvars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "registry.json"
            tfvars = Path(tmp) / "trusted-registry.auto.tfvars.json"
            registry = publish_once(
                config_path=ROOT / "examples/publisher-config.example.toml",
                output_path=output,
                tfvars_output_path=tfvars,
                generated_at_text="2026-05-17T00:00:00Z",
            )

            validate_registry_document(registry)
            self.assertTrue(output.exists())
            self.assertTrue(tfvars.exists())
            rendered_tfvars = json.loads(tfvars.read_text())
            self.assertEqual(
                rendered_tfvars["trusted_registry_valid_until"],
                "2026-05-17T01:00:00Z",
            )

    def test_publish_once_creates_missing_parent_directories_for_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "operator" / "generated" / "registry.json"
            tfvars = Path(tmp) / "operator" / "generated" / "trusted-registry.auto.tfvars.json"

            registry = publish_once(
                config_path=ROOT / "examples/publisher-config.example.toml",
                output_path=output,
                tfvars_output_path=tfvars,
                generated_at_text="2026-05-17T00:00:00Z",
            )

            self.assertTrue(output.exists())
            self.assertTrue(tfvars.exists())
            self.assertEqual(json.loads(output.read_text()), registry)
            self.assertEqual(
                json.loads(tfvars.read_text())["trusted_registry"]["registry"]["generated_at"],
                "2026-05-17T00:00:00Z",
            )

    def test_publish_once_uses_configured_relative_tfvars_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config" / "publisher-config.toml"
            config_path.parent.mkdir()
            config_path.write_text(
                _publisher_config_text(
                    local_path="generated/registry.json",
                    tfvars_path="generated/trusted-registry.auto.tfvars.json",
                ),
                encoding="utf-8",
            )

            registry = publish_once(
                config_path=config_path,
                generated_at_text="2026-05-17T00:00:00Z",
            )

            output = config_path.parent / "generated" / "registry.json"
            tfvars = config_path.parent / "generated" / "trusted-registry.auto.tfvars.json"
            self.assertEqual(json.loads(output.read_text()), registry)
            self.assertEqual(json.loads(tfvars.read_text())["trusted_registry"], registry)

    def test_publish_once_preserves_previous_output_when_atomic_replace_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "registry.json"
            previous_content = '{"status":"last-known-good"}\n'
            output.write_text(previous_content, encoding="utf-8")

            with (
                mock.patch(
                    "trusted_network_registry.publish.os.replace",
                    side_effect=OSError("simulated replace failure"),
                ),
                self.assertRaisesRegex(OSError, "simulated replace failure"),
            ):
                publish_once(
                    config_path=ROOT / "examples/publisher-config.example.toml",
                    output_path=output,
                    generated_at_text="2026-05-17T00:00:00Z",
                )

            self.assertEqual(output.read_text(encoding="utf-8"), previous_content)
            self.assertEqual([], list(output.parent.glob(f".{output.name}.*")))

    def test_publish_once_rejects_output_path_that_matches_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "publisher-config.toml"
            config_text = _publisher_config_text(local_path="publisher-config.toml")
            config_path.write_text(config_text, encoding="utf-8")

            with self.assertRaises(ValueError) as raised:
                publish_once(
                    config_path=config_path,
                    generated_at_text="2026-05-17T00:00:00Z",
                )

            self.assertIn(
                "publisher config and registry output",
                str(raised.exception),
            )
            self.assertEqual(config_path.read_text(encoding="utf-8"), config_text)

    def test_publish_once_rejects_tfvars_path_that_matches_registry_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "publisher-config.toml"
            config_path.write_text(
                _publisher_config_text(
                    local_path="generated/registry.json",
                    tfvars_path="generated/registry.json",
                ),
                encoding="utf-8",
            )

            with self.assertRaises(ValueError) as raised:
                publish_once(
                    config_path=config_path,
                    generated_at_text="2026-05-17T00:00:00Z",
                )

            self.assertIn(
                "registry output and tfvars output",
                str(raised.exception),
            )
            self.assertFalse((Path(tmp) / "generated" / "registry.json").exists())

    def test_publish_once_rejects_outputs_aliasing_through_symlinked_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "generated").mkdir()
            (root / "alias").symlink_to(root / "generated", target_is_directory=True)
            config_path = root / "publisher-config.toml"
            config_path.write_text(
                _publisher_config_text(
                    local_path="generated/registry.json",
                    tfvars_path="alias/registry.json",
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "registry output and tfvars output"):
                publish_once(
                    config_path=config_path,
                    generated_at_text="2026-05-17T00:00:00Z",
                )

            self.assertFalse((root / "generated" / "registry.json").exists())

    def test_publish_once_rejects_output_as_parent_of_other_output(self) -> None:
        for registry_is_parent in (True, False):
            with self.subTest(registry_is_parent=registry_is_parent):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    config_path = root / "publisher-config.toml"
                    config_path.write_text(
                        _publisher_config_text(local_path="unused.json"),
                        encoding="utf-8",
                    )
                    parent = root / "generated"
                    child = parent / "registry.json"
                    registry_output = parent if registry_is_parent else child
                    tfvars_output = child if registry_is_parent else parent

                    with self.assertRaisesRegex(ValueError, "publish paths must be distinct"):
                        publish_once(
                            config_path=config_path,
                            output_path=registry_output,
                            tfvars_output_path=tfvars_output,
                            generated_at_text="2026-05-17T00:00:00Z",
                        )

                    self.assertFalse(parent.exists())

    def test_publish_once_rejects_explicit_tfvars_path_that_matches_configured_output(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config" / "publisher-config.toml"
            config_path.parent.mkdir()
            config_path.write_text(
                _publisher_config_text(local_path="generated/registry.json"),
                encoding="utf-8",
            )
            output_path = config_path.parent / "generated" / "registry.json"

            with self.assertRaises(ValueError) as raised:
                publish_once(
                    config_path=config_path,
                    tfvars_output_path=output_path,
                    generated_at_text="2026-05-17T00:00:00Z",
                )

            self.assertIn(
                "registry output and tfvars output",
                str(raised.exception),
            )
            self.assertFalse(output_path.exists())

    def test_publish_once_rejects_outputs_that_match_meraki_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fixture_path = directory / "meraki-uplinks.json"
            fixture_text = '{"private-inventory": "keep"}\n'
            fixture_path.write_text(fixture_text, encoding="utf-8")
            config_path = directory / "publisher-config.toml"
            config_path.write_text(
                _publisher_config_text(local_path="registry.json")
                .replace("enabled = false", 'enabled = true\nfixture_path = "meraki-uplinks.json"'),
                encoding="utf-8",
            )

            for output_kind in ("registry", "tfvars"):
                with self.subTest(output_kind=output_kind):
                    kwargs = (
                        {"output_path": fixture_path}
                        if output_kind == "registry"
                        else {"tfvars_output_path": fixture_path}
                    )
                    with self.assertRaises(ValueError) as raised:
                        publish_once(
                            config_path=config_path,
                            generated_at_text="2026-05-17T00:00:00Z",
                            **kwargs,
                        )

                    self.assertIn("Meraki fixture", str(raised.exception))
                    self.assertEqual(fixture_path.read_text(encoding="utf-8"), fixture_text)
                    self.assertFalse((directory / "registry.json").exists())

    def test_publish_once_rejects_meraki_fixture_through_symlinked_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            source_directory = directory / "source"
            source_directory.mkdir()
            alias_directory = directory / "alias"
            alias_directory.symlink_to(source_directory, target_is_directory=True)
            fixture_path = source_directory / "meraki-uplinks.json"
            fixture_text = '{"private-inventory": "keep"}\n'
            fixture_path.write_text(fixture_text, encoding="utf-8")
            config_path = source_directory / "publisher-config.toml"
            config_path.write_text(
                _publisher_config_text(local_path="registry.json")
                .replace("enabled = false", 'enabled = true\nfixture_path = "meraki-uplinks.json"'),
                encoding="utf-8",
            )

            for output_kind in ("registry", "tfvars"):
                with self.subTest(output_kind=output_kind):
                    alias_path = alias_directory / fixture_path.name
                    kwargs = (
                        {"output_path": alias_path}
                        if output_kind == "registry"
                        else {"tfvars_output_path": alias_path}
                    )
                    with self.assertRaisesRegex(ValueError, "Meraki fixture"):
                        publish_once(
                            config_path=config_path,
                            generated_at_text="2026-05-17T00:00:00Z",
                            **kwargs,
                        )

                    self.assertEqual(fixture_path.read_text(encoding="utf-8"), fixture_text)
                    self.assertFalse((source_directory / "registry.json").exists())

    def test_render_tfvars_extracts_active_cidrs(self) -> None:
        registry = json.loads((ROOT / "examples/registry.example.json").read_text())
        tfvars = render_tfvars(registry)

        self.assertEqual(
            tfvars["trusted_admin_cidrs"],
            [
                "198.51.100.0/24",
                "2001:db8:100::/64",
                "203.0.113.10/32",
                "2001:db8::10/128",
            ],
        )


def _publisher_config_text(*, local_path: str, tfvars_path: str | None = None) -> str:
    tfvars = f'tfvars_path = "{tfvars_path}"\n' if tfvars_path else ""
    return f"""
[registry]
name = "trusted-network-registry"
ttl_seconds = 3600

[[static_entries]]
id = "admin-static-example"
cidr = "198.51.100.42/24"
source_ref = "static-admin"

[meraki]
enabled = false

[publish]
target = "local_file"
local_path = "{local_path}"
{tfvars}""".lstrip()


if __name__ == "__main__":
    unittest.main()
