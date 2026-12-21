import json
from pathlib import Path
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

    def test_rejects_non_documentation_ipv6_in_examples(self) -> None:
        for cidr in ("2606:4700:4700::1111/128", "fd00::1/128", "2001:db8::1/16"):
            with self.subTest(cidr=cidr):
                with self.assertRaisesRegex(PublicSafetyError, "IPv6 outside documentation ranges"):
                    assert_public_safe_document({"cidr": cidr})
                with self.assertRaisesRegex(PublicSafetyError, "IPv6 outside documentation ranges"):
                    assert_public_safe_text(f'cidr = "{cidr}"')

        assert_public_safe_document({"cidr": "2001:db8:100::/64"})
        assert_public_safe_text('cidr = "2001:db8::10/128"')

    def test_rejects_ipv6_embedded_in_ordinary_example_text(self) -> None:
        for text in (
            "dns:2606:4700::1111",
            "ipv6:fd00::1",
            "Resolver is 2606:4700:4700::1111.",
            "2606:4700::1111: ok",
            "2606:4700:4700::192.0.2.1",
            "[2606:4700::1111]:443",
            "2606:4700:4700:0:0:0:0:1111/128",
            "1:2:3:4:5:6:7::",
            "::2:3:4:5:6:7:8",
            "host.2606:4700:4700:1:2:3:4:5",
            "2606:4700::1111.Next",
            "::/0",
            "2606:4700::1111/129",
            # Eight colon-separated octets are also a valid IPv6 literal.
            "00:11:22:33:44:55:66:77",
        ):
            with self.subTest(text=text):
                with self.assertRaisesRegex(PublicSafetyError, "IPv6 outside documentation ranges"):
                    assert_public_safe_text(text)
                with self.assertRaisesRegex(PublicSafetyError, "IPv6 outside documentation ranges"):
                    assert_public_safe_document({"note": text})

        for text in (
            "10:30:00",
            "00:11:22:33:44:55",
            "See 2001:db8::1.",
            "[2001:db8::1]:443",
            "2001:db8::192.0.2.1",
            "foo :: Int",
        ):
            with self.subTest(text=text):
                assert_public_safe_text(text)
                assert_public_safe_document({"note": text})

    def test_operator_example_text_files_are_public_safe(self) -> None:
        for path in [
            ROOT / "examples/publisher-config.example.toml",
            ROOT / "deploy/synology/config.example.toml",
            ROOT / "deploy/synology/docker-compose.example.yml",
            ROOT / "deploy/synology/publisher.env.example",
        ]:
            with self.subTest(path=path.name):
                assert_public_safe_text(path.read_text(encoding="utf-8"), label=str(path))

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
