# KEX native DNS lineage — Architect A. Keddeh
This is the POSIX native-host lane of the owner-provided Node/MJS design, not
a browser V86 guest or a second registrar. The Python native registrar remains
its own SQLite-backed authority with atomic snapshot admission. The modules
here are for a separately confirmed native BIND authority on a Linux VM.
No guest instance, live deployment, owner key or public listener is implied.

## Persisted transitions
A per-authority kernel flock serializes writers. Stage and fsync the candidate;
verify full SHA-256, length, pinned P-256 owner receipt, zone, expected prior
revision, RFC 1982 serial, native offline validation and required RRset
membership. Store immutable full-digest revision and receipt; atomically
persist STAGED event, atomically replace active symlink, reload, probe exact
SOA owner/serial/AA/no-RA on UDP and TCP; then append COMMITTED. A failure
restores and probes the previous committed revision; retain ABORTED event.
A first-load failure withdraws the scoped service; a damaged prior artifact
fails closed rather than guessing the latest file. Cold boot reconciles the
committed head before binding sockets. All rollback operations create a new
monotonic revision from exact historical bytes with only the canonical SOA
serial replaced, and require an owner-signed receipt for the resulting bytes.

The receipt is not merely an actor label. The host must supply the genuine
owner P-256 verification key from the existing authority contract. Canonical
JSON is UTF-8; sign every receipt field except signature with ECDSA SHA-256,
DER signature encoded as base64. Schemas describe serialized structures;
runtime checks enforce lineage, authority and digest relationships.

The paired-peer envelope checks sender, receiver, timestamp and HMAC, and
delegates mutation authorization to the same signed receipt/lineage guard.
Persisted operation IDs prevent replay after process restart and stale
reapplication. It is an adapter for KEX Wire delivery, not proof of a live
Wire R2 binding or a native TSIG transfer. Real peer keys must be injected by
the existing owner admission; no default secret is present. No private keys
or certificate material are accepted through this public-zone adapter.

## Native adapters and acceptance
BIND named-checkzone canonical output is parsed into actual records, not line
count or substring checks; supply the retained NS identities and exact required
RR data as owner-host configuration. Do not substitute example domains or
addresses. The daemon adapter issues bounded rndc reload and independent
loopback UDP/TCP SOA probes. Withdraw must be a separately scoped service
operation configured by the host; it never deletes a retained revision.
The current module has no configured production BIND process, owner key, or
live peer endpoint. Complete source-level tests:
`node --test runtime/domain_authority/node/zone-lineage.test.mjs`.
The tests use ephemeral test signing keys, isolated POSIX storage, actual flock
and failure-injected daemon hooks. They do not assert production BIND readiness,
DNSSEC validity, external DNS or encrypted transport.

Production stage order: exact retained zone / two reachable authoritative
endpoints; authenticated peer replication; DNSSEC with validated rollover;
ADoT and mail controls only after external acceptance. Never transfer a
private signing key as plaintext inside an HMAC envelope; no mail-policy
enforcement until actual reporting and MX/TLS policy are independently verified.
