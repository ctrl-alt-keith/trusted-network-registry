# UniFi WAN observation on Synology

Pin the gateway's SNMP engine ID and the verified WAN2 interface name in
private config. The other source fields
bind that management poll to the separately qualified UniFi WAN identity.
Use the model-compatible Container Manager or Docker package for the installed
DSM. Build the observer image with `docker build --build-arg NAS_OBSERVER=1
-t trusted-network-nas-observer:local .` on the intended architecture. Copy
the observer examples from `deploy/synology` to a private project directory.
Set `[poll].gateway_ipv4` on the NAS only. Give the non-root container read
access to just that config. Place the SNMPv3
and observation upload credentials in its private runtime environment file.

The poller requires SHA and AES-128 SNMPv3 `authPriv` on one private management
IPv4 and UDP 161. It walks only the IF-MIB name column and the IP-MIB IPv4
interface-index subtree. Each has a 64-row limit and the poll has a ten-second
deadline. It resolves the expected name on every poll and confirms the
selected address, interface association, link state, and address status in an
exact GET. A timeout, incomplete table, ambiguous assignment, or ineligible
IPv4 produces no ingress write. Requalify the logical WAN binding after a
port remap or gateway replacement. [UniFi SNMP](https://help.ui.com/hc/en-us/articles/33502980942615-SNMP-Monitoring-in-UniFi-Network) · [IF-MIB](https://www.rfc-editor.org/rfc/rfc2863) · [IP-MIB](https://www.rfc-editor.org/rfc/rfc4293)

Use one private observation bucket with a NAS key limited to that bucket.
The NAS issues one HTTPS PUT of `wan2-observation.json`. Keep it separate
from the authoritative registry bucket and its credentials. The Cloud
reader runs `trusted-network-registry verify-unifi-observation --config
<private-reader-config>` using the same source pin, no `[poll]` section, and
a separate read-only key for the observation bucket. It reads one bounded
object and checks the pin, IPv4 eligibility, acquisition duration, and the
five-minute window from the original UTC poll start. Keep both clocks
synchronized. GET time and overwrites
cannot refresh the observation. Neither observation command publishes a
registry or writes an ACL. [Object Storage access keys](https://techdocs.akamai.com/cloud-computing/docs/manage-access-keys)

## Observation object encryption

[Akamai's endpoint matrix](https://techdocs.akamai.com/cloud-computing/docs/endpoint-types)
documents default SSE-S3 for E2/E3 and per-object SSE-C for E0 through E3.
For SSE-C, set `ingress.sse_c_key_file` on both the NAS and Cloud verifier to
an absolute path to a runtime-owned, mode-0400 regular file. Each file holds
the same canonical Base64 representation of a randomly generated 32-byte
AES key, with an optional final LF. Supply it through approved protected
runtime file delivery, separate from the bucket access keys. Keep HTTP/SDK
debug logging off and use the exact provider HTTPS endpoint. TLS and the
private bucket ACL protect transport and access respectively.

Confirm both runtime configurations include the key-file setting before an
encrypted capture. A configuration without that setting requests ordinary
S3 transport.

The capture and verifier require the provider to echo AES256 and the key
checksum for their respective requests. Treat an unconfirmed PUT as
uncertain and reconcile before any repeat. Verify one authorized GET with the
intended key and issue a separate read-only GET without the SSE-C headers to
the same object with the same reader authorization. Inspect only the HTTP
status and whether the provider's error identifies missing SSE-C headers.
A generic denial or absence does not establish key enforcement. Keep the
original five-minute observation clock during qualification. Retain the key
through verification and destroy its runtime copies when the temporary
observation is removed.

## Staffed qualification

1. Read the exact DSM and package versions, storage headroom, and current
   private ingress policy. Determine which adopted devices would receive
   site-level SNMP settings. Verify how to restrict effective UDP 161 reachability
   to the approved NAS and gateway before enabling SNMP. Stop if scope cannot
   be confined, including same-segment access.
2. Under separate approval, send an `authPriv` exact GET to the independently
   identified management target for the `IP-MIB::ipAddressIfIndex` entry of the
   current dashboard WAN2 IPv4. Some gateways omit
   `SNMP-FRAMEWORK-MIB::snmpEngineID.0`. Take the engine ID from
   `msgAuthoritativeEngineID` in the authenticated USM response. This is
   trust on first use for the engine ID. Require the expected endpoint,
   user, security level, and exact response bindings. Pin that engine for
   a second exact GET and verify the address mapping, interface name, link
   up, and unicast/preferred status. Keep the pin in protected task custody,
   out of logs and the repository. For the no-upload poll, use a reviewed
   one-shot runner in the exact observer image that calls
   `trusted_network_registry.discovery.unifi_snmp.observe_wan()` directly.
   Supply the verified source, interface, management IPv4, engine pin, and
   SNMPv3 credentials through protected runtime inputs. Give this runner no
   observation bucket configuration, storage credentials, or SSE-C key.
   The shipped `observe-unifi` command uploads after a successful poll.
   Reserve that command and the example Compose service for step 3.
   The original dashboard reading
   must be less than five minutes old when each check begins and returns.
   Never re-stamp an earlier reading. Verify exactly one eligible WAN2 IPv4
   and WAN1 exclusion. Stop on a mismatch, stale reading, missing required
   MIB row, or unexpected listener. Restore the prior SNMP state when the
   canary ends, regardless of result.
3. With separately approved ingress-only credentials, test one Put/Get pair.
   Verify the NAS key lacks authoritative registry access and the reader cannot
   write ingress. Test expiry and failed reads. Verify the combined no-write
   [preservation preview](https://github.com/ctrl-alt-keith/linode-image-lab/blob/main/docs/trusted-registry-acl-sync.md#previewing-route-preservation)
   against the fresh provider baseline before proposing registry publication or
   ACL execution.

For the no-write comparison, run `trusted-network-registry preview-unifi-registry
--config <reader-config> --output <private-new-file>` with the ingress reader.
A qualified observation yields one WAN2 host; an expired or ineligible matching
observation yields an empty dynamic set. This command writes only the local
preview. An ingress, identity, or format error exits unsuccessfully. Use only
the output from that exact successful invocation in the preservation preview.

For a fifteen-minute NAS schedule, explicitly set
`ingress.max_observation_age_seconds = 1200` on the projection reader and
configure the guarded WAN2 consumer to enforce the same hard limit. Omission
keeps the five-minute projection default. The uploader and
`verify-unifi-observation` still require an observation under five minutes old.
The continuous projection expires twenty minutes after the original poll start,
including when a scheduled poll is missed. Reading the object again does not
advance that deadline. Run the writer's expiry tick every minute, even during
storage outages, and retain its durable replay watermark.

Keep the [trusted-network publisher and writers](https://github.com/ctrl-alt-keith/lke-image-lab/blob/main/docs/trusted-network-operations.md)
held. A production consumer must retire an expired owned route even when no
new registry object arrives, while retaining independently owned routes.
