# ServerSpace / KEX native mail — service engineering contract
**Architect A. Keddeh | Engineering interface specification R1 | 26 December 2026**

## Outcome
A mailbox is a software service, not simply a website displaying a message. An admitted native SMTP receiver commits the original message bytes to its retained spool, projects authenticated state to a durable mailbox, and provides the authorized operator with an inbox and verified raw message. A retry after interrupted transport must not duplicate a committed message. Mail content, authorization, message identity, queue state, and delivery evidence remain separate typed objects.

`Authorized SMTP reception → durable native spool → authenticated projection → atomic mailbox state + receipt → verified owner readback`

The public site exposes the mailbox entry point; mailbox contents require proper authorization. Machine transport credentials do not confer mailbox read authority. Provider integration, native storage and public domain routing must remain separate so no dependency is disguised as a successful delivery. MX priority determines which SMTP host is preferred, not simultaneous delivery. Dual delivery requires explicit authorized routing or journaling with loop prevention and bounded retries.

## Operatives and operands
| Operative | Operand | Required output / invariant |
|---|---|---|
| RECEIVE | SMTP envelope and bounded opaque RFC 5322 message bytes | Durable spool identity, raw digest and commit receipt |
| PROJECT | Authorized issuer, authenticated exact input bytes, message identity, content and causal digests | Atomic mailbox commit and persistent readback |
| REPLAY | Stable message identity and identical input digest | Original receipt, no duplicated object |
| READ | Authenticated authorized mailbox scope, message identity | Only authorized recipient's retained data |
| ORGANISE | Authorized operation and expected current record version | Compare-and-set durable state and receipt |
| DOWNLOAD_RAW | Authorized reference to retained message | Exact original bytes, independently checked length/digest |
| SEND | Authenticated sender, validated envelope/message | Local commit or explicit external transport/delivery status |

Use cryptographic authentication of exact bytes, freshness and key scope, type/range bounds, atomic state plus durable receipt, idempotency key conflict handling and independent readback. Source and previous release remain immutable; private credentials and customer data are not repository artifacts. Fail closed on unreadable/corrupt content or unverifiable authorization.

## Evidence and boundaries
A controlled native TLS SMTP receiver-to-production mailbox test has demonstrated an actual cross-system message commit and exact raw-content readback, including replay after lost acknowledgment. The bounded test does not establish public Internet SMTP receipt or arbitrary outbound deliverability. External DNS/SMTP, receiving and sending transport, dual delivery and anti-abuse behavior require separate qualification.

## Release matrix
| ID | Pass condition |
|---|---|
| MAIL-1 | Signed exact raw message admitted once, digest and length match independently |
| MAIL-2 | Lost acknowledgment, restart and retry reproduce original receipt without duplication |
| MAIL-3 | Unregistered/revoked key, stale/tampered projection, incorrect identity and unauthorized mailbox read rejected |
| MAIL-4 | Concurrent operations, stale update and replay conflict do not corrupt state |
| MAIL-5 | Independent public SMTP/TLS exchange and intended domain routing, captured SMTP result and verified mailbox |
| MAIL-6 | Explicit dual-delivery sends both intended destinations, loop and duplication prevented |
| MAIL-7 | External sending, abuse/relay denial, rate/size bounds, queue behavior and routing rollback measured |

Only the qualified capability may be declared operational. Preserve last-good release and durable state. Before a DNS migration capture existing authoritative records and verify both target and fallback via controlled external exchange; rollback on failures and account for DNS caching. Before production promotion run source-pinned integration/adversarial tests and actual persistent readback. Private architectural details, host identity, credentials and raw evidence remain owner-controlled.
