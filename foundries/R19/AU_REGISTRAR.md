# KEX R19 Australian registry boundary
Architect A. Keddeh · KEDDEH Systems

The existing R19 registrar adapter is bound to an explicitly configured
EPP session. Local zone state and public parent authority are separate.
Protocol: auDA Registry Services Description §§7,25.3, RFC 5730–5734,
RFC 5910 and Afilias RTK 0.6.15 auext-1.3. Source:
https://files.auda.org.au/documents/auda_registry_services_description_2023_release_version_-_1_may_2023.pdf
https://sourceforge.net/projects/epp-rtk/files/afilias-rtk-addon/0.6.15/

Run read-only registry CHECK or INFO through the actual registry:
`python -m foundries.R19.au_epp DISCOVER keddeh.com.au`
`python -m foundries.R19.au_epp READBACK keddeh.com.au`

The owner supplies KEX_AU_EPP_ENDPOINT, KEX_AU_EPP_SOURCE_IP,
KEX_AU_EPP_CERT, KEX_AU_EPP_KEY, KEX_AU_EPP_USERNAME,
KEX_AU_EPP_PASSWORD_FILE and KEX_AU_EPP_DOMAINS (comma-separated
authorized names). Optional KEX_AU_EPP_CA and KEX_AU_EPP_PORT; default
port 700. Source IP and client certificate must be admitted by registry.
No secret values are placed in source; credentials are owner-only files.
The operator provides the approved endpoint and policy from registrar
technical documentation. The CLI is intentionally read-only.

To enable mutations, DOMAIN-AUTHORITY explicitly constructs
AURegistrarHandler with the authenticated EPPConfig, the exact domain
allowlist, and a trusted owner-approval callback binding capability and
complete payload. No implicit authorization, synthetic registry response,
auto-registration, or retry of an uncertain mutation is provided.
ACQUIRE assumes an existing authorized registrant contact identity.
HOST_CREATE uses public unicast glue for subordinate hosts. DELEGATE
takes explicit NS deltas, DNSSEC_UPDATE explicit DS additions. Existing
public NS and DS replacement requires separate signed-zone/parent
verification and an authorized operation. Additional registry extensions,
contact provisioning, poll reconciliation, DNSSEC removal/rollover,
operator OT&E, and independent public host bind remain separate gates.
Source-level checks:
`python -m unittest discover -s packaging/tests -v`
`python -m unittest discover -s worktrees/tests -v`
