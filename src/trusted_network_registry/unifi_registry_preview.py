"""Project a single UniFi ingress observation into a local-only WAN2 preview."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .discovery.unifi import UniFiWANAssignment, current_wan_assignment
from .publish import _write_json
from .registry import render_registry
from .schema import UNIFI_ENTRY_ID, UNIFI_SOURCE, validate_registry_document
from .unifi_observation import ObservationIneligible, load_observation_config, read_current_observation


def _utc(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def project_wan2(assignment: UniFiWANAssignment | None, now: datetime) -> dict[str, Any]:
    if now.utcoffset() != timedelta(0):
        raise ValueError("WAN2 preview requires UTC")
    entries = []
    deadline = now + timedelta(minutes=5)
    if (assignment is not None and assignment.source.wan_id == "WAN2"
        and current_wan_assignment(assignment, source=assignment.source, now=now) is not None):
        deadline = assignment.expires_at
        entries.append({
            "id": UNIFI_ENTRY_ID, "cidr": f"{assignment.ipv4}/32", "address_family": "ipv4",
            "kind": "discovered", "source_type": UNIFI_SOURCE, "source_ref": "wan2",
            "status": "active", "observed_at": _utc(assignment.observed_at), "expires_at": _utc(deadline),
        })
    document = render_registry(entries, generated_at=now)
    document["registry"].update(generated_at=_utc(now), valid_until=_utc(deadline))
    validate_registry_document(document)
    return document


def preview_unifi_registry(ingress_config: Path, output: Path) -> int:
    if output.exists() or output.is_symlink():
        raise ValueError("WAN2 preview requires a new output file")
    config = load_observation_config(ingress_config)
    try:
        assignment = read_current_observation(config)
    except ObservationIneligible:
        assignment = None
    document = project_wan2(assignment, datetime.now(timezone.utc))
    with TemporaryDirectory(dir=output.parent) as directory:
        staged = Path(directory, "preview.json")
        _write_json(staged, document)
        os.link(staged, output)
    return len(document["entries"])
