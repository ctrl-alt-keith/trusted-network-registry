# Registry Schema

Schema v1 lives at [`../schemas/registry.schema.json`](../schemas/registry.schema.json).
It intentionally supports both IPv4 and IPv6 registry entries from the MVP.

## Contract Boundary

- Producer: `ctrl-alt-keith/trusted-network-registry`.
- Artifact: registry JSON emitted by `trusted-network-registry publish --once`.
- Schema/version: registry schema v1, identified by top-level
  `schema_version: 1` and described by
  [`../schemas/registry.schema.json`](../schemas/registry.schema.json).
- Public-safe fixture:
  [`../tests/fixtures/sanitized/registry.v1.example.json`](../tests/fixtures/sanitized/registry.v1.example.json).
- Intended consumer: `ctrl-alt-keith/linode-image-lab` `firewall-sync`.

Incompatible changes to the registry artifact require an explicit
schema/version change. Consumers must opt in to incompatible schema versions
instead of silently accepting them.

Top-level fields:

- `schema_version`: currently `1`.
- `registry`: metadata about the generated payload.
- `entries`: static and discovered CIDR entries.
- `summary`: counts derived from entries.

Each entry includes:

- `id`: stable registry-local identifier.
- `cidr`: canonical IPv4 or IPv6 CIDR string.
- `address_family`: `ipv4` or `ipv6`.
- `kind`: `static` or `discovered`.
- `source_type`: `config` for static entries. Discovered entries use
  `meraki_uplink_addresses` or `unifi_wan_assignment`.
- `source_ref`: generic operator-controlled reference.
- `status`: `active` or `inactive`.

The ordinary publisher emits UTC timestamps ending in `Z` with whole-second
precision. The local UniFi preview retains fractional seconds from acquisition.
The `publish --generated-at` value must be a UTC timestamp ending in `Z`; the
publisher rejects timestamps without a timezone and normalizes accepted values
to UTC before rendering.

Discovered entries may also include:

- `observed_at`
- `expires_at`

Consumers should read `registry.valid_until` before using entries.

The local UniFi preview provides only the `unifi-wan2` slot. A populated slot
requires provenance `unifi_wan_assignment`, `source_ref` `wan2`, one active
public IPv4 `/32`, and both timestamps. The registry expires no later than
five minutes after acquisition and cannot outlive the entry. UniFi and Meraki
discovery cannot share a document. An empty preview represents this dynamic
slot only. Consumers that validate the old v1 source enum must opt in to the
new value before any UniFi-backed registry publication.

## Runtime And Published Schemas

Runtime validation is implemented by the Python validators in
`trusted_network_registry.schema`. The checked-in JSON schemas are published
consumer contracts for downstream tooling and documentation.

The canonical local validation path parses the JSON schemas, checks that the
published enum values match the runtime validator constants, validates the
checked-in examples with the runtime validator, and checks that the public-safe
v1 fixture conforms to the published schema shape. The MVP does not add a
`jsonschema` dependency only for local validation.

Publisher configuration validation also requires `meraki.enabled` to be a TOML
boolean when the `meraki` section is present; quoted strings such as `"false"`
are rejected rather than interpreted as booleans.
