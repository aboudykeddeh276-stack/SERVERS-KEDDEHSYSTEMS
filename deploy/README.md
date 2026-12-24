# SERVERS-KEDDEHSYSTEMS Deployment Surface

A deployment record is valid only when an identified server runtime is progressed into a declared host/environment and read back from the relevant vantage.

Required fields: service/revision, host identity, bind/interface/port, transport, startup result, external or local vantage as appropriate, restart/recovery behaviour, rollback path, evidence receipt, owning-sector contract, and next route.

Packaging, a local process start, or repository publication alone is not deployment qualification.

## Native dual ServerSpace DNS ingress

Use the existing registrar and backbone as the authoritative service. The
ServerSpace edge is a transport-only projection, not another DNS database.
Each edge receives UDP/TCP 53 and forwards unchanged DNS frames over its own
WireGuard link to the native listener on UDP/TCP 5353. The relay binds the
specific ingress and tunnel source addresses. This replaces the proposed
global nftables flush, DNAT and masquerade without changing unrelated routes,
firewall rules or existing name/web/mail services.

For each role create an owner-bound JSON profile with these exact keys:
`role` (ns1 or ns2), `public_ipv4` (actual global ingress IP),
`listen_ipv4` (actual local address receiving DNS),
`edge_tunnel_ipv4`, `authority_tunnel_ipv4` (unique private/shared transport
addresses on that peer pair), `edge_public_key`, `workstation_public_key`.
The profile validator rejects documentation addresses, wildcard/loopback binds,
public tunnel targets, or duplicate peer identity. Do not publish the profile
until actual addresses and keys have been observed. The profile has no secrets.
The roles use wg10/UDP 51820 and wg20/UDP 51821 respectively.

- `python3 deploy/keddeh_dns_edge.py PROFILE check` validates and returns role-specific ports.
- On each actual participant, generate WireGuard keys locally if none exist.
  Exchange only public keys. For each role, use
  `python3 deploy/keddeh_dns_edge.py PROFILE wireguard edge --private-key-file LOCAL_KEY --output NEW_CONFIG`
  on the edge or `wireguard workstation` on the authority. Output is exclusive
  mode 0600; it does not overwrite a live configuration. Bind the generated
  file to the identified WireGuard interface after reviewing the existing
  interface configuration. The existing edge firewall must allow its own
  role-specific WireGuard UDP port and DNS UDP/TCP 53; the workstation firewall
  must allow UDP/TCP 5353 from the authenticated peer addresses only.
- On the workstation use the existing backbone install/activation entry
  points. Set `KEX_DNS_BIND` to its first real tunnel IP,
  `KEX_DNS_ADDITIONAL_BINDS` to the second, and `KEX_DNS_PORT=5353`;
  preserve its existing registrar DB, seed and mesh identity.
- On each edge run `deploy/install_keddeh_dns_edge.sh PROFILE --check`.
  On the identified host with the matching authenticated tunnel active,
  `--apply` installs the isolated transport service. It does not configure
  firewall policy, replace the host resolver, or change parent delegation.
- Run an external DNS readback against each edge separately, matching SOA
  serials and RRsets to the native authority. Verify both UDP and TCP and stop
  one edge to qualify ingress survival, then restore it. Do not promote
  public delegation from local test evidence or from a process-start receipt.

Two edge transports to one authority give ingress redundancy only. Independent
authority recovery still requires distinct nodes serving the same committed
KEX zone-state root, with the original seed/ToT continuity and native transfer
evidence. Do not describe the shared-workstation architecture as independently
redundant authority. Preserve the existing public delegation until external
readback and owner-approved cutover close.
