"""Small runtime validators for registry and publisher config documents."""

from __future__ import annotations

from datetime import datetime, timedelta
import ipaddress
from urllib.parse import urlparse
from typing import Any

from .discovery.unifi import WAN2_CONTINUOUS_WINDOW, WAN_OBSERVATION_WINDOW, _is_public_unicast


class SchemaError(ValueError):
    """Raised when a registry or publisher config document is invalid."""


REGISTRY_REQUIRED = {"schema_version", "registry", "entries", "summary"}
REGISTRY_META_REQUIRED = {"name", "generated_at", "valid_until", "publisher_version"}
ENTRY_REQUIRED = {
    "id",
    "cidr",
    "address_family",
    "kind",
    "source_type",
    "source_ref",
    "status",
}
ADDRESS_FAMILIES = {"ipv4", "ipv6"}
ENTRY_KINDS = {"static", "discovered"}
UNIFI_SOURCE = "unifi_wan_assignment"
UNIFI_ENTRY_ID = "unifi-wan2"
SOURCE_TYPES = {"config", "meraki_uplink_addresses", UNIFI_SOURCE}
ENTRY_STATUSES = {"active", "inactive"}
PUBLISH_TARGETS = {"local_file", "object_storage"}
UNIVERSAL_CIDRS = {"0.0.0.0/0", "::/0"}
PUBLISHER_CONFIG_KEYS = {"registry", "static_entries", "meraki", "publish"}
REGISTRY_CONFIG_KEYS = {"name", "ttl_seconds"}
STATIC_ENTRY_CONFIG_KEYS = {"id", "cidr", "source_ref", "status"}
MERAKI_CONFIG_KEYS = {"enabled", "organization_id", "fixture_path"}
PUBLISH_CONFIG_KEYS = {
    "target",
    "local_path",
    "tfvars_path",
    "object_key",
    "bucket",
    "endpoint_url",
    "region",
}


def validate_rfc3339_z(value: str, field: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise SchemaError(f"{field} must be an RFC3339 UTC timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SchemaError(f"{field} must be a valid RFC3339 timestamp") from exc
    if parsed.tzinfo is None:
        raise SchemaError(f"{field} must include a UTC time and timezone")
    return parsed


def validate_registry_document(
    document: dict[str, Any], *, wan2_max_age: timedelta = WAN_OBSERVATION_WINDOW,
) -> None:
    if wan2_max_age not in (WAN_OBSERVATION_WINDOW, WAN2_CONTINUOUS_WINDOW):
        raise SchemaError("invalid WAN2 maximum age")
    if not isinstance(document, dict):
        raise SchemaError("registry document must be an object")
    _require(document, REGISTRY_REQUIRED, "registry document")
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise SchemaError("schema_version must be 1")

    meta = document["registry"]
    if not isinstance(meta, dict):
        raise SchemaError("registry must be an object")
    _require(meta, REGISTRY_META_REQUIRED, "registry")
    generated_at = validate_rfc3339_z(meta["generated_at"], "registry.generated_at")
    valid_until = validate_rfc3339_z(meta["valid_until"], "registry.valid_until")
    if valid_until <= generated_at:
        raise SchemaError("registry.valid_until must be after registry.generated_at")

    entries = document["entries"]
    if not isinstance(entries, list):
        raise SchemaError("entries must be an array")

    ids: set[str] = set()
    static_count = 0
    discovered_count = 0
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise SchemaError(f"entries[{index}] must be an object")
        _require(entry, ENTRY_REQUIRED, f"entries[{index}]")
        entry_id = _non_empty_string(entry["id"], f"entries[{index}].id")
        if entry_id in ids:
            raise SchemaError(f"duplicate entry id: {entry_id}")
        ids.add(entry_id)

        network = _parse_network(entry["cidr"], f"entries[{index}].cidr")
        _reject_universal_cidr(network, f"entries[{index}].cidr")
        if entry["cidr"] != network.with_prefixlen:
            raise SchemaError(f"entries[{index}].cidr must be canonical")
        expected_family = "ipv4" if network.version == 4 else "ipv6"
        if (
            not isinstance(entry["address_family"], str)
            or entry["address_family"] not in ADDRESS_FAMILIES
        ):
            raise SchemaError(f"entries[{index}].address_family is not supported")
        if entry["address_family"] != expected_family:
            raise SchemaError(f"entries[{index}].address_family does not match cidr")

        kind = entry["kind"]
        if not isinstance(kind, str) or kind not in ENTRY_KINDS:
            raise SchemaError(f"entries[{index}].kind must be static or discovered")
        if kind == "static":
            static_count += 1
        else:
            discovered_count += 1
            timestamps: dict[str, datetime] = {}
            for field in ("observed_at", "expires_at"):
                if field in entry:
                    timestamps[field] = validate_rfc3339_z(
                        entry[field], f"entries[{index}].{field}"
                    )
            if (
                "observed_at" in timestamps
                and "expires_at" in timestamps
                and timestamps["expires_at"] <= timestamps["observed_at"]
            ):
                raise SchemaError(
                    f"entries[{index}].expires_at must be after observed_at"
                )

        if (
            not isinstance(entry["source_type"], str)
            or entry["source_type"] not in SOURCE_TYPES
        ):
            raise SchemaError(f"entries[{index}].source_type is not supported")
        if kind == "static" and entry["source_type"] != "config":
            raise SchemaError(
                f"entries[{index}].source_type must be config for static entries"
            )
        if kind == "discovered" and entry["source_type"] == "config":
            raise SchemaError(
                f"entries[{index}].source_type must identify a discovery source"
            )
        if entry["source_type"] == UNIFI_SOURCE:
            if (entry_id != UNIFI_ENTRY_ID or entry["source_ref"] != "wan2"
                or entry["status"] != "active" or network.version != 4 or network.prefixlen != 32
                or not _is_public_unicast(network.network_address)):
                raise SchemaError("UniFi discovery requires the active WAN2 public IPv4 host slot")
            if set(timestamps) != {"observed_at", "expires_at"}:
                raise SchemaError("UniFi discovery requires acquisition and expiry timestamps")
            observed, expires = timestamps["observed_at"], timestamps["expires_at"]
            if not (observed <= generated_at < valid_until <= expires <= observed + wan2_max_age):
                raise SchemaError("UniFi observation must bound the registry validity window")
        _non_empty_string(entry["source_ref"], f"entries[{index}].source_ref")
        if not isinstance(entry["status"], str) or entry["status"] not in ENTRY_STATUSES:
            raise SchemaError(f"entries[{index}].status must be active or inactive")

    if any(entry["source_type"] == UNIFI_SOURCE for entry in entries) and any(
        entry["kind"] == "discovered" and entry["source_type"] != UNIFI_SOURCE for entry in entries
    ):
        raise SchemaError("UniFi WAN2 and other WAN discovery sources cannot share a registry")

    summary = document["summary"]
    if not isinstance(summary, dict):
        raise SchemaError("summary must be an object")
    expected = {
        "entry_count": len(entries),
        "static_count": static_count,
        "discovered_count": discovered_count,
    }
    for key, value in expected.items():
        if isinstance(summary.get(key), bool) or summary.get(key) != value:
            raise SchemaError(f"summary.{key} must be {value}")


def validate_publisher_config(config: dict[str, Any]) -> None:
    if not isinstance(config, dict):
        raise SchemaError("publisher config must be an object")
    _reject_unknown(config, PUBLISHER_CONFIG_KEYS, "publisher config")
    registry = config.get("registry", {})
    if not isinstance(registry, dict):
        raise SchemaError("registry config must be an object")
    _reject_unknown(registry, REGISTRY_CONFIG_KEYS, "registry config")
    if "name" in registry:
        _non_empty_string(registry["name"], "registry.name")
    ttl_seconds = registry.get("ttl_seconds", 3600)
    if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool):
        raise SchemaError("registry.ttl_seconds must be an integer")
    if ttl_seconds <= 0:
        raise SchemaError("registry.ttl_seconds must be positive")

    static_entries = config.get("static_entries", [])
    if not isinstance(static_entries, list):
        raise SchemaError("static_entries must be an array")
    for index, entry in enumerate(static_entries):
        if not isinstance(entry, dict):
            raise SchemaError(f"static_entries[{index}] must be an object")
        _reject_unknown(
            entry,
            STATIC_ENTRY_CONFIG_KEYS,
            f"static_entries[{index}]",
        )
        _require(entry, {"id", "cidr", "source_ref"}, f"static_entries[{index}]")
        _non_empty_string(entry["id"], f"static_entries[{index}].id")
        network = _parse_network(entry["cidr"], f"static_entries[{index}].cidr")
        _reject_universal_cidr(network, f"static_entries[{index}].cidr")
        _non_empty_string(entry["source_ref"], f"static_entries[{index}].source_ref")
        status = entry.get("status", "active")
        if not isinstance(status, str) or status not in ENTRY_STATUSES:
            raise SchemaError(f"static_entries[{index}].status must be active or inactive")

    meraki = config.get("meraki", {})
    if not isinstance(meraki, dict):
        raise SchemaError("meraki config must be an object")
    _reject_unknown(meraki, MERAKI_CONFIG_KEYS, "meraki config")
    enabled = meraki.get("enabled", False)
    if not isinstance(enabled, bool):
        raise SchemaError("meraki.enabled must be a boolean")
    if enabled:
        has_fixture = bool(meraki.get("fixture_path"))
        has_organization = bool(meraki.get("organization_id"))
        if has_fixture == has_organization:
            raise SchemaError(
                "Meraki discovery requires exactly one of "
                "meraki.fixture_path or meraki.organization_id"
            )

    publish = config.get("publish", {})
    if not isinstance(publish, dict):
        raise SchemaError("publish config must be an object")
    _reject_unknown(publish, PUBLISH_CONFIG_KEYS, "publish config")
    target = publish.get("target", "local_file")
    if not isinstance(target, str) or target not in PUBLISH_TARGETS:
        raise SchemaError("publish.target must be local_file or object_storage")
    if target == "local_file" and not publish.get("local_path"):
        raise SchemaError("publish.local_path is required for local_file")
    if target == "object_storage":
        for field in ("bucket", "endpoint_url", "region", "object_key"):
            _non_empty_string(publish.get(field), f"publish.{field}")
        endpoint = urlparse(publish["endpoint_url"])
        if endpoint.scheme != "https" or not endpoint.netloc:
            raise SchemaError("publish.endpoint_url must be an https URL")
        if endpoint.username or endpoint.password:
            raise SchemaError("publish.endpoint_url must not include userinfo")


def _require(document: dict[str, Any], keys: set[str], label: str) -> None:
    missing = sorted(keys - set(document))
    if missing:
        raise SchemaError(f"{label} missing required keys: {', '.join(missing)}")


def _reject_unknown(document: dict[str, Any], keys: set[str], label: str) -> None:
    unknown = sorted(set(document) - keys)
    if unknown:
        raise SchemaError(f"{label} has unknown keys: {', '.join(unknown)}")


def _non_empty_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SchemaError(f"{field} must be a non-empty string")
    return value


def _parse_network(
    value: Any,
    field: str,
) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    if not isinstance(value, str):
        raise SchemaError(f"{field} must be a valid CIDR")
    try:
        return ipaddress.ip_network(value, strict=False)
    except (TypeError, ValueError) as exc:
        raise SchemaError(f"{field} must be a valid CIDR") from exc


def _reject_universal_cidr(
    network: ipaddress.IPv4Network | ipaddress.IPv6Network,
    field: str,
) -> None:
    if network.with_prefixlen in UNIVERSAL_CIDRS:
        raise SchemaError(f"{field} must not be a universal allow CIDR")
