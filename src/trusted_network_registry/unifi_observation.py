"""Send or verify a single UniFi observation in a private ingress bucket."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import hashlib
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import stat
import tomllib
from typing import Any
from urllib.parse import urlsplit

from .discovery.unifi import (
    WAN2_CONTINUOUS_WINDOW, WAN_OBSERVATION_WINDOW, UniFiWANAssignment, UniFiWANSource,
    current_wan_assignment,
)
from .discovery.unifi_snmp import POLL_SECONDS, SNMPObservation, is_management_ipv4, observe_wan
from .object_storage import create_s3_client
from .registry import parse_timestamp


INGRESS_KEY = "wan2-observation.json"
MAX_BODY_BYTES = 4096
SOURCE_FIELDS = {"network_version", "site", "device_mac", "wan_id", "wan_port"}
PIN_FIELDS = SOURCE_FIELDS | {"interface_name", "engine_id"}
BUCKET_PATTERN = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")


class ObservationError(ValueError):
    """The observation could not be collected, transported, or verified."""


class ObservationIneligible(ObservationError):
    """A well-formed, matching observation cannot supply a usable route."""


@dataclass(frozen=True, repr=False)
class ObservationConfig:
    source: UniFiWANSource
    interface_name: str
    engine_id: bytes
    bucket: str
    endpoint: str
    region: str
    gateway: IPv4Address | None
    sse_c_key_file: Path | None = None
    max_observation_age: timedelta = WAN_OBSERVATION_WINDOW

    def pin(self) -> dict[str, Any]:
        return {**asdict(self.source), "interface_name": self.interface_name, "engine_id": self.engine_id.hex()}


def _keys(value: Any, required: set[str], optional: frozenset[str] = frozenset()) -> dict[str, Any]:
    if not isinstance(value, dict) or required - value.keys() or value.keys() - (required | optional):
        raise ObservationError("unexpected observation fields")
    return value


def load_observation_config(path: Path) -> ObservationConfig:
    try:
        config = _keys(tomllib.loads(path.read_text(encoding="utf-8")), {"source", "ingress"}, frozenset({"poll"}))
        pin = _keys(config["source"], PIN_FIELDS)
        if (
            any(not isinstance(pin[k], str) or not pin[k].strip() or len(pin[k]) > 96 for k in PIN_FIELDS - {"wan_port"})
            or type(pin["wan_port"]) is not int or not 1 <= pin["wan_port"] <= 65535
            or pin["wan_id"] != "WAN2"
            or not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", pin["device_mac"])
            or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,40}", pin["interface_name"])
            or not re.fullmatch(r"(?:[a-fA-F0-9]{2}){5,32}", pin["engine_id"])
        ):
            raise ObservationError("invalid UniFi source pin")
        source = UniFiWANSource(**{key: pin[key] for key in SOURCE_FIELDS})

        ingress = _keys(config["ingress"], {"endpoint_url", "region", "bucket", "authoritative_bucket"},
                        frozenset({"sse_c_key_file", "max_observation_age_seconds"}))
        max_age_seconds = ingress.get("max_observation_age_seconds", 300)
        if type(max_age_seconds) is not int or max_age_seconds not in (300, WAN2_CONTINUOUS_WINDOW.total_seconds()):
            raise ObservationError("observation maximum age must be 300 or 1200 seconds")
        if any(not isinstance(value, str) for key, value in ingress.items() if key != "max_observation_age_seconds"):
            raise ObservationError("invalid observation ingress settings")
        endpoint = urlsplit(ingress["endpoint_url"])
        if (
            endpoint.scheme != "https" or not endpoint.hostname or endpoint.port not in (None, 443)
            or endpoint.username is not None or endpoint.password is not None
            or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment
            or not re.fullmatch(r"[A-Za-z0-9.-]+(?::443)?/?", ingress["endpoint_url"].removeprefix("https://"))
            or not re.fullmatch(r"[a-z0-9-]{1,64}", ingress["region"])
            or not all(BUCKET_PATTERN.fullmatch(ingress[key]) for key in ("bucket", "authoritative_bucket"))
            or ingress["bucket"] == ingress["authoritative_bucket"]
        ):
            raise ObservationError("observation bucket must be separate at a valid HTTPS endpoint")

        key_file = None
        if "sse_c_key_file" in ingress:
            key_file = Path(ingress["sse_c_key_file"])
            if not key_file.is_absolute():
                raise ObservationError("observation SSE-C key file must use an absolute path")

        gateway = None
        if "poll" in config:
            poll = _keys(config["poll"], {"gateway_ipv4"})
            if not isinstance(poll["gateway_ipv4"], str):
                raise ObservationError("invalid gateway management IPv4")
            gateway = IPv4Address(poll["gateway_ipv4"])
            if not is_management_ipv4(gateway):
                raise ObservationError("gateway must be a private management IPv4")

        return ObservationConfig(source, pin["interface_name"], bytes.fromhex(pin["engine_id"]),
                                 ingress["bucket"], ingress["endpoint_url"], ingress["region"], gateway, key_file,
                                 timedelta(seconds=max_age_seconds))
    except ObservationError:
        raise
    except (OSError, TypeError, ValueError):
        raise ObservationError("cannot load observation config") from None


def _timestamp(value: datetime) -> str:
    if value.utcoffset() != timedelta(0):
        raise ObservationError("observation timestamp must be UTC")
    return value.isoformat().replace("+00:00", "Z")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ObservationError("duplicate observation field")
    return result


def verify_observation(
    body: bytes, config: ObservationConfig, now: datetime, *, max_age: timedelta = WAN_OBSERVATION_WINDOW,
) -> UniFiWANAssignment:
    """Validate the exact pin and original clock of a single ingress object."""
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_BODY_BYTES:
        raise ObservationError("observation body must be bounded")
    try:
        document = _keys(json.loads(body, object_pairs_hook=_no_duplicate_keys),
                         {"schema_version", "source", "read_started_at", "read_completed_at", "ipv4"})
        pin = _keys(document["source"], PIN_FIELDS)
        if (type(document["schema_version"]) is not int or document["schema_version"] != 1
            or type(pin["wan_port"]) is not int or pin != config.pin()):
            raise ObservationError("observation source pin or version mismatch")
        if any(not isinstance(document[key], str) for key in ("read_started_at", "read_completed_at", "ipv4")):
            raise ObservationError("invalid observation values")
        started = parse_timestamp(document["read_started_at"])
        completed = parse_timestamp(document["read_completed_at"])
        if (now.utcoffset() != timedelta(0) or not started <= completed <= now
            or completed - started > timedelta(seconds=POLL_SECONDS)):
            raise ObservationError("invalid observation clock or duration")
        assignment = UniFiWANAssignment(config.source, started, IPv4Address(document["ipv4"]), True)
    except ObservationError:
        raise
    except (ValueError, TypeError, RecursionError):
        raise ObservationError("malformed observation JSON") from None
    if current_wan_assignment(assignment, source=config.source, now=now, max_age=max_age) is None:
        raise ObservationIneligible("observation is stale or IPv4 is ineligible")
    return assignment


def _value(environ: Mapping[str, str], name: str) -> str:
    result = environ.get(name)
    if not result or not result.strip():
        raise ObservationError(f"missing required environment variable: {name}")
    return result


def _ingress_client(config: ObservationConfig, environ: Mapping[str, str], method: str) -> Any:
    access_key = _value(environ, "UNIFI_OBSERVATION_ACCESS_KEY")
    secret_key = _value(environ, "UNIFI_OBSERVATION_SECRET_KEY")
    try:
        client = create_s3_client(access_key, secret_key, config.endpoint, config.region, bounded=True)
        if config.sse_c_key_file is not None:
            expected_url = f"{config.endpoint.rstrip('/')}/{config.bucket}/{INGRESS_KEY}"
            sent = False

            def require_pinned_url(request: Any, **_: Any) -> None:
                nonlocal sent
                if sent or request.method != method or request.url != expected_url:
                    raise ObservationError("observation SSE-C request must be one send to the configured object URL")
                sent = True

            client.meta.events.register("before-send.s3", require_pinned_url)
        return client
    except Exception:
        raise ObservationError("cannot configure the observation ingress client") from None


def _sse_c_parameters(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            metadata = os.fstat(fd)
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                    or stat.S_IMODE(metadata.st_mode) != 0o400):
                raise ObservationError("observation SSE-C key file must be runtime-owned with mode 0400")
            with os.fdopen(fd, "rb", closefd=False) as key_file:
                encoded = key_file.read(46).removesuffix(b"\n")
        finally:
            os.close(fd)
        key = base64.b64decode(encoded, validate=True)
        if len(key) != 32 or base64.b64encode(key) != encoded:
            raise ValueError
    except ObservationError:
        raise
    except (OSError, ValueError):
        raise ObservationError("cannot load a 256-bit observation SSE-C key") from None
    checksum = hashlib.md5(key, usedforsecurity=False).digest()
    return {
        "SSECustomerAlgorithm": "AES256",
        "SSECustomerKey": encoded.decode("ascii"),
        "SSECustomerKeyMD5": base64.b64encode(checksum).decode("ascii"),
    }


def _sse_c_confirmed(reply: Mapping[str, Any], params: Mapping[str, str]) -> bool:
    return not params or (
        reply.get("SSECustomerAlgorithm") == params["SSECustomerAlgorithm"]
        and reply.get("SSECustomerKeyMD5") == params["SSECustomerKeyMD5"]
    )


def submit_observation(config: ObservationConfig, environ: Mapping[str, str] = os.environ) -> None:
    """Collect a fresh poll and put one observation, never a registry document."""
    if config.gateway is None:
        raise ObservationError("poll.gateway_ipv4 is required for NAS capture")
    sse_c = _sse_c_parameters(config.sse_c_key_file)
    user = _value(environ, "UNIFI_SNMP_USER")
    auth = _value(environ, "UNIFI_SNMP_AUTH_KEY")
    privacy = _value(environ, "UNIFI_SNMP_PRIV_KEY")
    if not 1 <= len(user.encode()) <= 32 or min(len(auth.encode()), len(privacy.encode())) < 8:
        raise ObservationError("invalid SNMPv3 authPriv credential lengths")
    client = _ingress_client(config, environ, "PUT")
    result: SNMPObservation = asyncio.run(observe_wan(
        source=config.source, interface_name=config.interface_name, gateway=config.gateway,
        engine_id=config.engine_id, username=user, auth_key=auth, privacy_key=privacy,
    ))
    assignment = result.assignment
    if assignment.source != config.source or assignment.online is not True:
        raise ObservationError("poll returned the wrong source or interface state")
    payload = json.dumps({"schema_version": 1, "source": config.pin(),
                          "read_started_at": _timestamp(assignment.observed_at),
                          "read_completed_at": _timestamp(result.completed_at),
                          "ipv4": str(assignment.ipv4)}, separators=(",", ":")).encode()
    verify_observation(payload, config, datetime.now(timezone.utc))
    try:
        reply = client.put_object(Bucket=config.bucket, Key=INGRESS_KEY, Body=payload,
                                  ContentType="application/json", **sse_c)
        if not _sse_c_confirmed(reply, sse_c):
            raise ObservationError("observation ingress PUT did not attest to SSE-C")
    except Exception:
        raise ObservationError("observation ingress PUT failed; outcome unverified") from None


def read_current_observation(
    config: ObservationConfig, environ: Mapping[str, str] = os.environ, *,
    max_age: timedelta = WAN_OBSERVATION_WINDOW,
) -> UniFiWANAssignment:
    """Read one configured ingress object. This reader has no registry write path."""
    sse_c = _sse_c_parameters(config.sse_c_key_file)
    client = _ingress_client(config, environ, "GET")
    try:
        reply = client.get_object(Bucket=config.bucket, Key=INGRESS_KEY, **sse_c)
        stream = reply["Body"]
        try:
            if not _sse_c_confirmed(reply, sse_c):
                raise ObservationError("observation ingress GET did not attest to SSE-C")
            length = reply.get("ContentLength")
            if type(length) is not int or not 0 < length <= MAX_BODY_BYTES:
                raise ObservationError("observation body must be bounded")
            payload = stream.read(MAX_BODY_BYTES + 1)
            if len(payload) != length:
                raise ObservationError("observation length mismatch")
        finally:
            stream.close()
    except ObservationError:
        raise
    except Exception:
        raise ObservationError("observation ingress GET failed") from None
    return verify_observation(payload, config, datetime.now(timezone.utc), max_age=max_age)
