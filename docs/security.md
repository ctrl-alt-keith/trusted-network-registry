# Security

Registry payloads are sensitive operational access data. A CIDR registry can
expose where administrative access is expected to originate, so generated
IPv4 and IPv6 payloads should be private by default.

## Public-Safe Rules

- Examples use only documentation IP ranges, including `2001:db8::/32` for
  IPv6.
- The local check parses the listed JSON examples and sanitized fixtures, and
  the checked operator TOML examples. It examines whole trimmed string values
  for IPv6 addresses and CIDRs, including `::`, and rejects values outside
  `2001:db8::/32` or with an invalid numeric prefix length. A string that also
  represents another identifier can therefore be rejected if it parses as IPv6.
  IPv6 embedded in prose, URLs, slash-separated values, or other arbitrary
  text is outside this check's IPv6 guarantee. Other public-safety checks may
  still reject those strings. This check does not cover every repository file.
- Example URLs may use only the literal hosts `example.com` or `localhost`;
  look-alike suffixes and userinfo do not qualify.
- Do not commit real home IPs, provider identifiers, private URLs, internal
  DNS names, device labels, bucket names, or secrets.
- Keep Meraki source references generic and operator-controlled. Registry
  entries may use only `wan1`, `wan2`, or `cellular` for live Meraki uplinks.
- Keep generated registry JSON and generated tfvars JSON out of Git.
- Keep local operator config and env files under ignored `operator/` paths.
- Keep Object Storage objects private unless a later, explicit operational
  decision documents a different access model.

## Credential Handling

Credential names may appear in docs and examples as environment variables:

- `MERAKI_DASHBOARD_API_KEY`
- `LINODE_TOKEN`
- `LINODE_OBJ_ACCESS_KEY`
- `LINODE_OBJ_SECRET_KEY`

Do not put credential values in config files, example files, Terraform
variables committed to Git, logs, or PR notes.

The publisher reads Object Storage upload credentials only from
`LINODE_OBJ_ACCESS_KEY` and `LINODE_OBJ_SECRET_KEY`. It does not support
profiles, credential files, committed access keys, or provider-specific secret
blocks in publisher config.

For live Meraki discovery, keep the organization selector in a private local
publisher config and grant the API key the narrow read scope needed for uplink
telemetry. Do not commit Meraki organization IDs, network IDs, serials, device
names, ISP names, or topology labels, and do not paste them into PR notes.

## Terraform State

Terraform state can store sensitive values even when variables are marked
sensitive. Keep state private, encrypted where practical, and excluded from
Git. This repo's Terraform manages bucket infrastructure only; it intentionally
does not manage generated registry object contents.

Object Storage bucket labels, endpoint URLs, and object keys can reveal private
deployment details. Keep real values out of committed examples, PR notes, and
routine logs.

## Expiration

Every registry includes `valid_until`. Consumers should reject stale registries
instead of continuing to trust old CIDR data silently.
