# 0010. Dial-a-Sermon is a stateless static-manifest Lambda companion

**Status:** Accepted

**Provenance:** owner-approved, 2026-12-26, Xan's Dial-a-Sermon companion implementation assignment.

## Context

Churches migrating from older telephone service-listening lines need a replacement that remains available for shut-in callers at all hours. Georg's reference deployment intentionally stops its EC2 instance when idle; waking that host for every phone call would undermine cost and operational goals. The static sermon archive already keeps public audio available independently of the EC2 host. The phone line needs only a small current catalog, not database access or editorial state.

Cross-product decisions DEC-001 through DEC-004 deliberately keep standalone Georg Media independent of hosted control planes. A phone companion must not create a new cross-product runtime dependency, require Georg Platform, or mutate the Media database schema.

## Decision

1. Dial-a-Sermon is an optional, Media-local companion implemented in `georg.dial_a_sermon` and deployed separately as an AWS Lambda Function URL.
2. Its only catalog input is the public static archive's `phone/manifest.json`. The manifest lists newest-first items and may reference sermon audio, full-service audio, or both, either as one backwards-compatible URL or as an ordered list of chunk URLs. The companion never connects to Georg's database, job queue, web layer, pipeline, or EC2 instance.
3. The webhook is stateless. DTMF position is carried in callback query parameters, so no session store, cookie, cache service, or warm Lambda state is required.
4. The package uses only the Python 3.12 standard library so it can be zipped and deployed directly to Lambda without external wheels.
5. Twilio, Plivo, and Telnyx are supported through provider-specific XML/TeXML and webhook signature verification. The Function URL is publicly reachable (`AuthType: NONE`) because the telephony provider cannot supply AWS IAM credentials; every request must instead present a valid provider signature; Twilio and Plivo HMAC comparisons are constant-time, while Telnyx uses strict Ed25519 public-key verification. Missing or invalid signatures are rejected with HTTP 403.
6. `MANIFEST_URL` must use HTTPS. Greeting and media URLs are accepted only when their scheme and host exactly match the manifest URL origin. This origin lock prevents a compromised or malformed manifest from turning the phone line into an open redirect or arbitrary audio playback oracle.
7. A caller who does not press a key at the main menu is automatically transferred to the latest available sermon, or to the latest service when no sermon track exists. This preserves access for callers who cannot use a keypad.
8. Multi-part tracks are represented as ordered URL lists. When a plural URL list is present and non-empty it is authoritative; otherwise the singular URL remains the backwards-compatible one-chunk fallback; an explicitly empty list makes the track unavailable rather than mixing representations. If any chunk in a track is missing, malformed, or off-origin, the entire track is unavailable rather than partially played. Archive chunks should normally be about five minutes, which keeps every chunk below provider limits and makes telephone seeking useful.
9. Playback serves one chunk per stateless callback and automatically redirects to the next chunk when it finishes. During playback, `4` moves back one chunk, `6` moves forward one chunk, `5` restarts the current chunk, and `0` returns to the main menu. This gives callers coarse seeking through 80-90 minute services without re-listening from the beginning.
10. Operators deploy the companion with `deploy/aws/dial-a-sermon.yaml` and operate it according to `docs/dial-a-sermon.md`. Production deployment and rollout remain owner-approved operational actions.

## Alternatives considered

- **Run the phone webhook in the Georg web process.** Rejected: it would either keep the EC2 host awake or make the phone line unavailable whenever the instance is stopped.
- **Wake Georg for each inbound call.** Rejected: telephone interaction needs immediate, predictable response times and would convert an inexpensive static-audio feature into a repeated cold-start orchestration problem.
- **Read the SQLite database or replicate it to Lambda.** Rejected: it expands the trust boundary, adds schema coupling, and conflicts with the rule that only Georg core owns persistence.
- **Build a shared cross-product telephony service.** Rejected: no other Georg product currently needs this contract, and DEC-002/DEC-003 preserve standalone operation; a Media-local companion is smaller and independently deployable.
- **Store phone-line state in DynamoDB or another session service.** Rejected: the menu is small enough to encode in callback URLs, and statelessness removes a datastore, consistency edge cases, cost, and recovery burden.
- **Play long services as one object.** Rejected: hour-long services can exceed both Twilio's documented 40-minute single-file risk threshold and Plivo's 10 MB per-`<Play>` maximum. Chunked publication keeps playback provider-compatible without requiring Lambda media processing.
- **Emit all chunks inside one uninterrupted gather.** Rejected: providers treat consecutive media as one long listening position, so a caller who hangs up or wants to skip must start over; one stateless callback per approximately five-minute chunk enables backward, forward, and restart controls.

## Consequences

The phone companion can serve calls while Georg is stopped and has no access to private editorial data. It depends on the availability and correctness of the public archive manifest and media objects. Because callbacks encode menu state in URLs, providers must be configured to use the exact deployed callback endpoint and signature validation must account for the full request URL. Manifest publication remains a static-archive responsibility; this companion tolerates missing or malformed catalogs by speaking a graceful unavailable message rather than exposing internal errors.

No cross-product interface changes were made. DEC-001 through DEC-004, `georg.core.contracts`, and the database schema are unchanged.

## Addendum: optional multi-tenant ECS PCM streamer (2026-12-26)

**Provenance:** owner-approved, 2026-12-26, Xan's optional multi-tenant ECS 16 kHz PCM WebSocket streamer assignment.

The original zero-marginal-cost Lambda tier remains the default and is not replaced. An archive that wants tape-deck seeking and Plivo HD Voice may additionally opt in to `phone_stream_pcm` in the static archive. The default is `false`, so Lambda-only deployments publish no PCM objects and pay no additional storage cost. When enabled, every newly published or legacy-imported phone track also receives an immutable content-addressed 16 kHz mono signed 16-bit little-endian PCM object below `assets/media/`, and schema-1 `phone/manifest.json` gains backwards-compatible nullable `sermon_pcm_url` and `service_pcm_url` fields. Existing schema-1 consumers can ignore those fields.

The optional streamer is a separate always-on ECS Fargate service implemented entirely with the Python standard library in `georg.dial_a_sermon.stream_server`. One small task can serve multiple churches: tenant configuration maps a public church slug to that tenant's manifest, provider, and auth token, while the original single-tenant environment variables remain supported. The service verifies the same provider webhook signatures as Lambda. When playback reaches a track with an origin-locked PCM URL and `STREAM_PUBLIC_BASE_URL` is configured, it emits a provider media-streaming XML element; tracks without PCM transparently continue through the established five-minute `<Play>` chunk flow.

WebSocket upgrade URLs carry a short-lived HMAC-SHA256 token and expiry derived from the tenant auth token; invalid or expired upgrades are rejected before the WebSocket handshake. The streamer progressively reads bounded HTTP byte ranges rather than downloading whole recordings, sends paced 20 ms frames, converts PCM to G.711 μ-law in pure Python for Twilio, sends native 16 kHz linear PCM for Plivo HD Voice, and handles stream DTMF as tape-deck controls: `4`/`6` seek 30 seconds backward/forward, `1`/`3` seek 5 minutes backward/forward, `5` pauses or resumes, and `0` stops playback so the call returns to the menu.

This addendum preserves the original security and isolation boundaries: no database, job queue, web-layer, or cross-product runtime dependency; no new Python runtime dependency; no schema-v1 incompatibility; and no production deployment without owner approval.

## Addendum: PCM availability fallback and option-aware backfill (2026-12-26)

**Provenance:** owner-approved, 2026-12-26, Xan's resolution of open questions Q-004 and Q-005.

Before the streamer chooses WebSocket XML for a track, it probes the candidate PCM object with a one-byte HTTP range request through the same redirect-rejecting, origin-locked fetcher used for playback. Positive and negative results are cached in memory for 60 seconds in a bounded map. A missing object, error status, redirect, network failure, or range-support failure therefore falls back to the established five-minute MP3 `<Play>` flow instead of emitting a stream URL that cannot play. The probe remains inside the standard-library implementation and adds no external dependency.

Changing `static_archive` media-generation options must not silently defeat republication. Outputs may expose the additive `publication_is_current` capability without changing `georg.core.contracts` or the database schema; core publishing keeps its ordinary same-revision skip when the capability is absent or reports current, and otherwise re-enters the output's normal idempotent `publish()` path. `static_archive` records separate hashes of source-rendition selection options (`rendition` and phone rendition selection) and archive-reconcilable PCM generation options (`phone_stream_pcm`) in its own core publication state. Archive rebuild may advance only the PCM generation fingerprint after actually reconciling media; source-selection changes still require the normal publish path so retained artifacts can be used when available. Enabling PCM after sermons were already published is also handled by archive rebuild: the output reads the immutable ordered phone MP3 chunks already hosted in the archive, verifies their recorded sizes and SHA-256 hashes, transcodes the ordered chunks independently, concatenates the resulting PCM frames, writes the immutable `.pcm` object, updates the publication state, and regenerates the manifest. Local retention cleanup therefore does not prevent PCM backfill. Disabling PCM removes state references during reconciliation while immutable objects are retained under the archive's existing no-garbage-collection media policy.

States written before these fingerprints existed are treated as compatibility baselines and judged by observable media shape; they cannot prove which historical source rendition produced existing audio until a later publication records the new fingerprints. Normal publication idempotency is otherwise unchanged when options have not changed: outputs without the additive capability behave exactly as before, and a current `static_archive` publication of the same revision is still skipped.


## Addendum: Telnyx TeXML and Media Streaming provider (2026-12-30)

**Provenance:** owner-approved, 2026-12-30, Xan's Telnyx migration assignment after Plivo placed SMS behind a $1000/month pricing wall.

Telnyx is a first-class Dial-a-Sermon provider beside Twilio and Plivo; both existing providers remain supported unchanged. Telnyx webhooks are routed at `/telnyx` (or `/<slug>/telnyx` in multi-tenant streaming deployments) and configured through `PROVIDER` or tenant `provider` value `telnyx`. The initial 2026-12-30 design used the existing `AUTH_TOKEN` configuration field to carry the base64-encoded 32-byte Telnyx Ed25519 public key for this provider, avoiding a new required environment or tenant field.

Telnyx webhook authentication uses strict RFC 8032 Ed25519 verification implemented only with the Python standard library. The signed payload is `timestamp|raw-body`, carried by the `telnyx-timestamp` and `telnyx-signature-ed25519` headers. Missing or malformed values, non-canonical signatures or point encodings, incorrect keys, altered bodies, and timestamps outside a five-minute tolerance are rejected with HTTP 403. This preserves the stateless public-endpoint security model while accommodating a provider whose signature scheme is asymmetric rather than HMAC-based.

Telnyx call control uses TwiML-compatible TeXML verbs (`<Response>`, `<Say>`, `<Play>`, `<Gather>`, `<Redirect>`, and `<Hangup>`). When PCM streaming is available, the streamer emits `<Connect><Stream ... bidirectionalMode="rtp" bidirectionalCodec="PCMU" bidirectionalSamplingRate="8000"/></Connect>` because Telnyx bidirectional streaming otherwise defaults to MP3. The WebSocket protocol uses Telnyx `start`, `media`, `dtmf`, `clear`, and `stop` events; outbound audio is the same paced 20 ms G.711 μ-law encoding used for Twilio, without sending Twilio's provider-specific `streamSid` field. The initially proposed implementation retained only the existing signed, short-lived WebSocket upgrade-token boundary.

This addendum introduces no runtime dependency, database-schema change, `georg.core.contracts` change, cross-product runtime coupling, deployment, or phone-number cutover.

## Addendum: Telnyx WebSocket upgrade authentication and stream-token separation (2026-12-31)

**Provenance:** owner-approved, 2026-12-31, Xan's security-boundary approval in the Telnyx Dial-a-Sermon PR review.

Telnyx Media Streaming upgrades must verify `telnyx-signature-ed25519` and `telnyx-timestamp` before the WebSocket handshake. The signed payload is `timestamp|stream-url`, using the exact public `wss://` URL emitted in TeXML, including its path and any query string. The streamer reconstructs that URL from the configured public stream base rather than trusting the internal load-balancer host, preserving correct verification behind TLS-terminating proxies and across multi-task ECS replicas. Missing, malformed, wrong-key, wrong-URL, or expired upgrade signatures are rejected with HTTP 403. Because validation is asymmetric, knowledge of Telnyx's configured public key cannot forge an upgrade.

Tenants may additionally configure `stream_token_secret` in `TENANTS_JSON`; single-tenant deployments may use `STREAM_TOKEN_SECRET`. When present, that secret signs and verifies the short-lived HMAC stream token instead of `auth_token`. When omitted, the prior `auth_token` fallback remains for backwards compatibility. This separation is optional because Telnyx upgrades are already protected by mandatory Ed25519 verification, while it remains useful for providers whose stream tokens rely on shared-secret HMAC and for defense in depth.
