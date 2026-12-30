import json
from pathlib import Path
import tomllib
import unittest

from trusted_network_registry.redaction import (
    PublicSafetyError,
    assert_public_safe_document,
    assert_public_safe_text,
)


ROOT = Path(__file__).resolve().parents[2]


class PublicSafetyTests(unittest.TestCase):
    def test_checked_examples_are_public_safe(self) -> None:
        for path in [
            ROOT / "examples/registry.example.json",
            ROOT / "tests/fixtures/sanitized/registry.v1.example.json",
            ROOT / "tests/fixtures/sanitized/meraki-uplinks.example.json",
        ]:
            assert_public_safe_document(json.loads(path.read_text()))

    def test_rejects_provider_identifiers(self) -> None:
        with self.assertRaises(PublicSafetyError):
            assert_public_safe_document(
                {
                    "organizationId": "example-organization",
                    "networkId": "example-network",
                    "serial": "example-serial",
                }
            )

    def test_rejects_non_documentation_ipv4_in_examples(self) -> None:
        for cidr in (
            "192.168.1.5/32",
            "192.168.1.5/33",
            "8.8.8.8/32",
            "198.51.100.42/16",
        ):
            with self.subTest(cidr=cidr):
                with self.assertRaisesRegex(PublicSafetyError, "IPv4 outside documentation ranges"):
                    assert_public_safe_document({"cidr": cidr})
                with self.assertRaisesRegex(PublicSafetyError, "IPv4 outside documentation ranges"):
                    assert_public_safe_text(f'cidr = "{cidr}"')

        assert_public_safe_document({"cidr": "198.51.100.42/32"})
        assert_public_safe_text('cidr = "203.0.113.0/24"')

    def test_ipv6_whole_structured_values(self) -> None:
        unsafe = (
            "2606:4700:4700::1111",
            "fd00::1/128",
            "fe80::1%eth0",
            "::",
            "::/0",
            "2606:4700:4700:0:0:0:0:1111",
            "2606:4700:4700::192.0.2.1",
            "2001:db8::1/16",
            "2001:db8::1/129",
            "fd00::1/129",
        )
        for value in unsafe:
            with self.subTest(value=value):
                with self.assertRaisesRegex(PublicSafetyError, "IPv6"):
                    assert_public_safe_document({"nested": [{"address": f"  {value}  "}]})

        safe = (
            "2001:db8::1",
            "2001:db8:100::/64",
            "2001:0db8:0000:0000:0000:0000:0000:0001/128",
            "2001:db8::192.0.2.1",
            "2001:db8::1%eth0",
            "10:30:00",
            "00:11:22:33:44:55",
            "foo :: Int",
            "Resolver is 2606:4700::1111.",
            "ssh://fd00::1",
            "2001:db8::1/2606:4700::1111",
        )
        for value in safe:
            with self.subTest(value=value):
                assert_public_safe_document({"nested": [{"note": f"  {value}  "}]})

    def test_ipv6_text_is_outside_structured_value_check(self) -> None:
        assert_public_safe_text('cidr = "fd00::1"')
        assert_public_safe_text('cidr = "2001:db8::1"')
        assert_public_safe_text('note = "Resolver is fd00::1."')

    def test_operator_example_text_files_are_public_safe(self) -> None:
        for path in [
            ROOT / "examples/publisher-config.example.toml",
            ROOT / "deploy/synology/config.example.toml",
            ROOT / "deploy/synology/docker-compose.example.yml",
            ROOT / "deploy/synology/publisher.env.example",
            ROOT / "deploy/synology/observation-config.example.toml",
            ROOT / "deploy/synology/docker-compose.observer.example.yml",
            ROOT / "deploy/synology/observation.env.example",
        ]:
            with self.subTest(path=path.name):
                text = path.read_text(encoding="utf-8")
                assert_public_safe_text(text, label=str(path))
                if path.suffix == ".toml":
                    assert_public_safe_document(tomllib.loads(text))

    def test_toml_example_checks_structured_ipv6_values(self) -> None:
        document = tomllib.loads('[[entries]]\ncidr = "fd00::1"\n')
        with self.assertRaisesRegex(PublicSafetyError, "IPv6"):
            assert_public_safe_document(document)

    def test_text_check_rejects_provider_identifiers_and_private_urls(self) -> None:
        with self.assertRaises(PublicSafetyError):
            assert_public_safe_text(
                'organization_id = "example-organization"\n'
                'endpoint_url = "https://private.example.invalid"\n',
                label="operator config",
            )

    def test_example_url_allowlist_rejects_lookalike_authorities(self) -> None:
        for url in (
            "https://example.com.invalid/path",
            "https://localhost.invalid/path",
            "https://example.com@not-allowed/path",
            "https://example.com:8443@not-allowed/path",
            "HTTPS://example.com.invalid/path",
        ):
            with self.subTest(url=url), self.assertRaises(PublicSafetyError):
                assert_public_safe_text(f'endpoint_url = "{url}"')

        with self.assertRaises(PublicSafetyError):
            assert_public_safe_document({"endpoint_url": "https://example.com.invalid/path"})

    def test_example_url_allowlist_keeps_literal_hosts(self) -> None:
        assert_public_safe_text('endpoint_url = "https://example.com"\n')
        assert_public_safe_text('endpoint_url = "https://example.com:8443/path"')
        assert_public_safe_text('endpoint_url = "http://localhost:8000/path"')
        assert_public_safe_text("URL=http://localhost:8000\nNEXT=1\n")
        assert_public_safe_document({"endpoint_url": "https://example.com"})

if __name__ == "__main__":
    unittest.main()
