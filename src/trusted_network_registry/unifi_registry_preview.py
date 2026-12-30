"""Project a single UniFi ingress observation into a local-only WAN2 preview."""

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .discovery.unifi import WAN_OBSERVATION_WINDOW, UniFiWANAssignment, current_wan_assignment
from .publish import _write_json
from .registry import render_registry
from .schema import UNIFI_ENTRY_ID, UNIFI_SOURCE, validate_registry_document
from .unifi_observation import ObservationIneligible, load_observation_config, read_current_observation


def _utc(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def project_wan2(
    assignment: UniFiWANAssignment | None, now: datetime, *, max_age: timedelta = WAN_OBSERVATION_WINDOW,
) -> dict[str, Any]:
    if now.utcoffset() != timedelta(0):
        raise ValueError("WAN2 preview requires UTC")
    entries = []
    deadline = now + timedelta(minutes=5)
    if (assignment is not None and assignment.source.wan_id == "WAN2"
        and current_wan_assignment(assignment, source=assignment.source, now=now, max_age=max_age) is not None):
        deadline = assignment.observed_at + max_age
        entries.append({
            "id": UNIFI_ENTRY_ID, "cidr": f"{assignment.ipv4}/32", "address_family": "ipv4",
            "kind": "discovered", "source_type": UNIFI_SOURCE, "source_ref": "wan2",
            "status": "active", "observed_at": _utc(assignment.observed_at), "expires_at": _utc(deadline),
        })
    document = render_registry(entries, generated_at=now)
    document["registry"].update(generated_at=_utc(now), valid_until=_utc(deadline))
    validate_registry_document(document, wan2_max_age=max_age)
    return document


def read_wan2_projection(
    ingress_config: Path, *, environ: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Read one observation and return its projection without writing a registry."""
    config = load_observation_config(ingress_config)
    try:
        assignment = read_current_observation(config, environ, max_age=config.max_observation_age)
    except ObservationIneligible:
        assignment = None
    return project_wan2(assignment, datetime.now(timezone.utc), max_age=config.max_observation_age)


def preview_unifi_registry(ingress_config: Path, output: Path) -> int:
    if output.exists() or output.is_symlink():
        raise ValueError("WAN2 preview requires a new output file")
    document = read_wan2_projection(ingress_config)
    with TemporaryDirectory(dir=output.parent) as directory:
        staged = Path(directory, "preview.json")
        _write_json(staged, document)
        os.link(staged, output)
    return len(document["entries"])
