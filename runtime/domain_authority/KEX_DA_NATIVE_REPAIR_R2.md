# KEX Domain Authority native repair R2

Architectural authority: A. Keddeh / KEDDEH Systems. Base source commit: `5aebebc67504cfe843f22f870b7a098b7c554001`. Existing registrar SQLite schema, native DNS listener, backbone integration, module identities and activation policies retained.

## Source corrections
- Native registrar row identity is `rrtype`; the DNS encoder previously read `type`. Use the actual contract and retain the existing registrar API.
- Explicit selected-zone lookups and parent-side zone cuts preserve child authority. A delegation emits an NS referral and in-zone A/AAAA glue with AA cleared; a locally authoritative child is selected by longest match; DS at a cut is handled by the parent. Out-of-authority queries are refused and empty nonterminals return NODATA instead of false NXDOMAIN.
- Long TXT values are encoded into RFC 1035 character strings of at most 255 bytes without altering the concatenated value. DNS replies respect the classic 512-byte UDP limit and use TC for TCP retry. This repair does not add EDNS negotiation, DNSSEC signing or full DNS server conformance.
- UDP/TCP binding shares the actual bound port and cleans up on partial bind failure. `DNS_LISTENING` receipt includes the actual socket addresses, port and process identity; public ingress remains explicitly unverified.

## Fresh tests
- Before repair: seven focused tests failed (three assertion failures, four errors) in the original source path. The registrar-to-DNS mismatch produced KeyError 'type'; the native UDP path timed out while attempting the invalid record lookup.
- After repair: nine focused tests passed, including native separate-process backbone launch with an isolated SQLite registrar and identical authoritative UDP/TCP answers from the actual bound loopback endpoint.
- Native backbone self-test: PASS. Packaging index and worktree primitives: six tests passed. Git diff whitespace check passed.
- Native port 53 start attempt: socket bind denied with PermissionError (errno 13) in the isolated execution environment. High-port native process binding verified. This is an environment-specific result, not a claim about the owner's hosts.
- The original JavaScript KDA listener/guest source was not in this checkout. No production deployment, public ingress, parent delegation, TLS changes, external host claim or release promotion was performed. This change repairs the existing native Domain Authority layer and backbone entry point; it does not claim to modify the unidentified JavaScript guest.

Reproduce:
```sh
python -m unittest discover -s runtime/domain_authority/tests -v
python -m unittest discover -s packaging/tests -v
python -m unittest discover -s worktrees/tests -v
```
