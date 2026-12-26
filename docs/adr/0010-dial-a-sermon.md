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
5. Twilio and Plivo are both supported through provider-specific XML and webhook signature verification. The Function URL is publicly reachable (`AuthType: NONE`) because the telephony provider cannot supply AWS IAM credentials; every request must instead present a valid constant-time-verified provider signature. Missing or invalid signatures are rejected with HTTP 403.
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
