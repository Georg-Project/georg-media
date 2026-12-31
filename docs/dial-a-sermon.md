# Dial-a-Sermon operator runbook

Dial-a-Sermon is an optional always-on telephone companion for the static sermon archive. A small AWS Lambda reads the archive's public `phone/manifest.json` and answers Twilio, Plivo, or Telnyx voice webhooks with XML. It does not wake or connect to the Georg EC2 instance, database, job queue, or web process. See [ADR 0010](adr/0010-dial-a-sermon.md) for the architectural decision.

The feature is intentionally stateless: the caller's menu position is encoded in callback query parameters. Every inbound request must carry a valid telephony-provider webhook signature.

## Deployment tiers

Dial-a-Sermon has two independent serving tiers:

1. **Lambda five-minute-chunk tier (default).** The stateless Lambda described below answers every playback request with MP3 `<Play>` chunks. It has no always-on compute cost and remains the correct choice for most deployments.
2. **Optional ECS PCM streaming tier.** An always-on Fargate service streams raw PCM over provider WebSockets. It adds tape-deck seeking within a track and Plivo 16 kHz HD Voice, while falling back to the same chunk flow whenever an item has no PCM object. It incurs always-on ECS, load-balancer, archive-storage, and outbound-transfer costs.

Do not deploy the ECS tier merely because it exists. Deploy it only after the project owner approves the always-on cost and operational expansion.

## Optional ECS PCM streaming tier

The streamer is `python -m georg.dial_a_sermon.stream_server`, a standard-library-only asyncio HTTP/1.1 and RFC 6455 WebSocket server. `deploy/aws/dial-a-sermon-ecs.yaml` creates a 0.25 vCPU / 0.5 GB Fargate service behind an application load balancer, a `/healthz` target health check, and CloudWatch logs. The container is the normal `deploy/Dockerfile` image with command override `python -m georg.dial_a_sermon.stream_server`; no separate runtime dependencies are installed.

Primary CloudFormation parameters are `ImageUri`, `VpcId`, `SubnetIds`, `StreamPublicBaseUrl`, either single-tenant `ManifestUrl`/`Provider` plus `AuthTokenSsmParameterArn`, or multi-tenant `TenantsJsonSsmParameterArn`; optional single-tenant `StreamTokenSecretSsmParameterArn` injects `STREAM_TOKEN_SECRET` from SSM SecureString. Customer-managed SecureString encryption keys are supplied as comma-separated `SecretsKmsKeyArns`. `CertificateArn` is optional only for non-production HTTP testing; when present, port 80 redirects to HTTPS. The template keeps the load balancer idle timeout at one hour so paused WebSocket calls are not dropped at the default 60 seconds.

Archive preparation:

1. Enable **Phone stream PCM** in the static archive output's advanced settings.
2. Save the output and run or wait for the queued archive rebuild. The rebuild backfills missing PCM from the archive's verified immutable phone MP3 chunks, including tracks whose local artifacts were later purged; newly published phone renditions generate PCM during publication. The first backfill can take substantial FFmpeg time on a large archive.
3. Confirm `phone/manifest.json` contains `sermon_pcm_url` or `service_pcm_url` for the expected tracks. Keys are absent when the option is disabled or when a track has no phone audio representation.
4. Confirm every PCM object is anonymously reachable over HTTPS and supports byte-range requests. The streamer probes one byte before choosing WebSocket XML and reads bounded ranges progressively; it never downloads an entire service into memory.

Single-tenant streamer configuration uses:

| Variable | Meaning |
| --- | --- |
| `MANIFEST_URL` | HTTPS URL of one tenant's `phone/manifest.json` |
| `PROVIDER` | `twilio`, `plivo`, or `telnyx` |
| `AUTH_TOKEN` | Twilio/Plivo auth token, or the base64 Telnyx Ed25519 public key, for webhook validation; it is also the backwards-compatible fallback stream-token HMAC key |
| `STREAM_TOKEN_SECRET` | Optional separate HMAC secret for signing and verifying short-lived stream-upgrade tokens |
| `STREAM_PUBLIC_BASE_URL` | Public `wss://` base URL of the stream service |
| `PORT` | Container listen port, normally `8080` |

Multi-tenant configuration uses `TENANTS_JSON` or `TENANTS_FILE`. The JSON object maps a lowercase URL-safe church slug to that tenant's configuration:

```json
{
  "example": {
    "manifest_url": "https://archive.example.org/phone/manifest.json",
    "provider": "twilio",
    "auth_token": "paste-through-approved-secret-handoff",
    "stream_token_secret": "optional-separate-stream-hmac-secret"
  }
}
```

The example is structural only; never commit real tokens, phone numbers, hostnames, or church-identifying values. The CloudFormation template injects provider credentials only from SSM SecureString parameters, so plaintext tenant secrets never appear in ECS task-definition metadata. A slug must contain only lowercase letters, digits, `-`, and `_`.

Webhook paths are `/twilio`, `/plivo`, and `/telnyx` for single-tenant mode, or `/<slug>/twilio`, `/<slug>/plivo`, and `/<slug>/telnyx` in multi-tenant mode. Configure the provider webhook to the HTTPS load-balancer or custom-domain URL with that path. `AUTH_TOKEN` verifies normal provider webhook signatures. Short-lived WebSocket upgrade URLs generated in playback XML are HMAC-signed with `stream_token_secret`/`STREAM_TOKEN_SECRET` when configured, or with `AUTH_TOKEN` when omitted for backwards compatibility. Invalid or expired stream upgrade tokens receive HTTP 403 before a WebSocket handshake.

Telnyx upgrades have a second mandatory boundary: before the handshake the streamer requires `telnyx-signature-ed25519` and `telnyx-timestamp` to verify against the exact `timestamp|wss-url` payload, where the URL is the exact public stream URL emitted in TeXML, including path and any query string. The public URL is reconstructed from configured `STREAM_PUBLIC_BASE_URL` rather than the internal load-balancer host, so TLS termination and multi-task ECS replicas verify the same value. Missing, malformed, wrong-URL, wrong-key, or expired Telnyx upgrade signatures receive HTTP 403. Because Telnyx signs with its private key, knowledge of the configured public key cannot forge an upgrade.

When a selected track has an origin-locked PCM URL:

- Twilio receives `<Connect><Stream url="wss://..."/></Connect>` and the streamer sends 20 ms G.711 μ-law `media` frames. The pure-Python encoder decimates 16 kHz PCM to 8 kHz without using deprecated `audioop`.
- Plivo receives a bidirectional `audio/x-l16;rate=16000` stream and the streamer sends 20 ms base64 linear-PCM `playAudio` frames, preserving HD Voice.
- Telnyx receives `<Connect><Stream url="wss://..." bidirectionalMode="rtp" bidirectionalCodec="PCMU" bidirectionalSamplingRate="8000"/></Connect>` and the streamer sends 20 ms G.711 μ-law `media` frames. The explicit RTP/PCMU/8000 attributes are required because Telnyx bidirectional streaming otherwise defaults to MP3 rather than real-time μ-law audio.
- The XML also contains the post-playback redirect. When the stream closes, the provider continues to the end-of-track menu.
- A track without PCM, or one whose one-byte PCM availability probe fails because the object is missing, redirected, unreachable, or does not support ranges, uses the unchanged five-minute MP3 `<Play>` callbacks. Probe results are cached for 60 seconds in a bounded in-memory map, so archives can migrate incrementally without probing on every callback.

Streaming controls during a WebSocket stream are `4` rewind 30 seconds, `6` fast-forward 30 seconds, `1` rewind 5 minutes, `3` fast-forward 5 minutes, `5` pause/resume, and `0` stop playback cleanly. Seek operations use exact PCM byte arithmetic (32,000 bytes per second), switch to a new HTTP range at the target, and clear buffered provider audio so the caller does not hear stale audio.

### ECS deployment pre-gate checklist

ECS deployment creates always-on AWS infrastructure and expands the public attack surface. Before running it, confirm:

- **Who decides:** the project owner must approve the deployment and cost.
- **Point of no return:** stack creation is reversible, but phone-number cutover is operationally hard to reverse once callers depend on it.
- **Prerequisites:** PCM manifest fields and anonymous range requests are verified; the container image URI is correct; `STREAM_PUBLIC_BASE_URL` uses the exact public `wss://` host; tenant auth tokens and optional stream-token secrets are in approved secret storage.
- **Dependencies:** subnets have outbound HTTPS access to the archive (directly or through NAT), ACM certificate validation is complete when HTTPS is used, and the telephony provider account is coordinated.
- **Alternatives:** remain on the $0 Lambda tier, or test with a spare number before cutover.
- **Consequences:** an always-on load balancer and task incur cost even with no calls; a bad tenant secret returns 403; a missing PCM object falls back to chunked MP3 playback.
- **Recovery:** keep the Lambda stack and prior provider webhook configuration until live streamed calls pass; do not delete the old service during validation.
- **Safe pre-gate check:** deploy the stack, verify `/healthz`, webhook signatures, and a test call on a spare number before changing the production number.

## Prerequisites

1. A published static archive whose `phone/manifest.json` is publicly reachable over HTTPS, for example `https://archive.example.org/phone/manifest.json`.
2. Greeting, sermon, and service audio objects served from the same HTTPS origin as that manifest. Long tracks should be published as ordered chunks of about five minutes each.
3. AWS permission to create a small deployment bucket object, IAM role, Lambda function, and Lambda Function URL.
4. A Twilio or Plivo phone number and its account auth token, or a Telnyx phone number and the account's base64 Ed25519 public key.
5. Python 3.12 and `uv` for building the package locally or in CI.

No Python runtime dependencies are packaged. The zip contains only `georg/__init__.py` and the standard-library-only `georg.dial_a_sermon` package.

## 1. Build and upload the Lambda zip

```sh
uv run python scripts/package_dial_a_sermon.py --output dist/dial-a-sermon.zip
```

Upload the zip to a deployment S3 bucket you control, using a key such as `dial-a-sermon/2026-12-26.zip`. Versioned bucket objects are recommended so rollbacks can redeploy an exact prior artifact.

Example shape (replace placeholders with operator-controlled values; do not commit them):

```sh
aws s3 cp dist/dial-a-sermon.zip s3://DEPLOYMENT_BUCKET/dial-a-sermon/VERSION.zip
```

## 2. Deploy the CloudFormation stack

Use `deploy/aws/dial-a-sermon.yaml`. Parameters:

| Parameter | Value |
| --- | --- |
| `ManifestUrl` | Public HTTPS URL of `phone/manifest.json` |
| `Provider` | `twilio`, `plivo`, or `telnyx` |
| `AuthToken` | Twilio/Plivo auth token or Telnyx Ed25519 public key; `NoEcho` hides it in CloudFormation output |
| `DeploymentBucket` | Bucket containing the uploaded zip |
| `DeploymentKey` | Object key of the uploaded zip |
| `DeploymentObjectVersion` | Optional exact S3 object version |

The safest setup path is the CloudFormation console: upload `deploy/aws/dial-a-sermon.yaml`, enter the non-secret parameters, and paste the provider token or Telnyx public key directly into the `AuthToken` field. `NoEcho` prevents CloudFormation from displaying the value afterward. Console entry avoids putting the token in a local command line, shell history, or process list.

Operators automating the deployment should inject `AuthToken` through their approved secrets manager or CI secret handoff in a way that does not expose it in command arguments. Never commit the value or paste the literal token into shell history. Operators who keep the token in SSM Parameter Store as a `SecureString` may retrieve the current value through that approved process when intentionally rotating or redeploying.

The template creates only a Lambda execution role with basic CloudWatch Logs permissions, the function, its public Function URL, and the required public invocation permission. Authentication is enforced inside the application by Twilio, Plivo, or Telnyx signature verification.

### Deployment pre-gate checklist

CloudFormation deployment changes live AWS infrastructure. Before running it, confirm:

- **Who decides:** the project owner must approve the deployment.
- **Point of no return:** creating or updating the stack is reversible, but publishing the phone number cutover is operationally hard to reverse because callers may already use it.
- **Prerequisites:** manifest URL answers HTTPS 200; media URLs play in a browser; auth token or Telnyx public key matches the provider account that owns the number.
- **Dependencies:** archive publication, the deployment zip object, DNS/CDN for the archive, and the telephony number are all controlled by the same operator or their owners are coordinated.
- **Alternatives:** test with a spare number before cutting over an existing published number.
- **Consequences:** a bad token returns 403; a malformed manifest speaks an unavailable message; a wrong media origin causes those tracks to be omitted.
- **Recovery:** keep the prior zip object/version and prior provider webhook configuration; do not delete the old service until the new one passes live test calls.
- **Safe pre-gate check:** deploy first, verify signatures with provider test traffic, then change the production number's webhook.

## 3. Configure Twilio

1. In the Twilio console, open the phone number's voice configuration.
2. Set the incoming-call webhook to the CloudFormation `FunctionUrl` output with `/twilio` appended, for example `https://lambda-id.lambda-url.example-region.on.aws/twilio`.
3. Use HTTP **POST**.
4. Save and place a test call.

The companion's callback URLs keep the `/twilio` path and add state such as `route`, `page`, `idx`, and `kind`. Twilio signs the complete callback URL, including the query string. Do not put a reverse proxy in front that rewrites the host, path, query encoding, or POST fields unless it preserves the exact externally visible request shape.

## 4. Configure Plivo

1. Create or edit a Plivo Application.
2. Set the answer URL to the CloudFormation `FunctionUrl` output with `/plivo` appended, for example `https://lambda-id.lambda-url.example-region.on.aws/plivo`.
3. Use HTTP **POST** and attach the application to the phone number.
4. Save and place a test call.

The function verifies `X-Plivo-Signature-V3` and `X-Plivo-Signature-V3-Nonce` using Plivo V3 HMAC-SHA256 validation. Comma-separated signatures are accepted so accounts with multiple active auth tokens can rotate credentials.

## 5. Configure Telnyx

1. In Telnyx Mission Control Portal, open **Keys & Credentials** and copy the account's base64-encoded **Public Key**. Use that value as `AUTH_TOKEN`/`AuthToken`; it is a verification public key, not a Telnyx API secret.
2. Create or edit a TeXML Application.
3. Set the voice webhook URL to the CloudFormation `FunctionUrl` output with `/telnyx` appended, for example `https://lambda-id.lambda-url.example-region.on.aws/telnyx`, and use HTTP **POST**.
4. Attach the TeXML Application to the phone number or SIP connection used for inbound calls.
5. Save and place a test call. For the optional streaming tier, use the corresponding `/<slug>/telnyx` or `/telnyx` webhook on the stream service; playback TeXML automatically negotiates the bidirectional RTP/PCMU WebSocket when PCM is available. `STREAM_PUBLIC_BASE_URL` must be the exact public WebSocket base URL Telnyx reaches, because upgrade signatures cover the emitted URL exactly.

The function verifies the `telnyx-signature-ed25519` and `telnyx-timestamp` headers with strict pure-Python RFC 8032 Ed25519 validation. The signed webhook payload is the exact timestamp, a pipe character, and the exact raw request body. Timestamps more than five minutes in the past or future are rejected. Do not put a reverse proxy in front that rewrites the body, because even insignificant form-encoding changes invalidate the signature. Media Streaming upgrades use the same headers over the exact timestamp, pipe, and emitted `wss://` stream URL; the streamer rejects missing, invalid, wrong-URL, or expired upgrade signatures before the WebSocket handshake.

## 6. Custom greeting MP3

`phone/manifest.json` may contain a `greeting_audio_url`. When present and origin-locked, it is played instead of the synthesized welcome. Keep it short and clearly recorded. It must:

- be an MP3 reachable without authentication;
- use HTTPS;
- have exactly the same scheme and host as `MANIFEST_URL`;
- avoid names or details the church does not want publicly indexed, because the object is public archive content.

After replacing the greeting, republish the manifest and wait up to 60 seconds for the Lambda's in-memory manifest cache to expire.

## Caller flow

- Main menu: `1` latest sermon, `2` latest full worship service, `3` older sermons and services.
- No keypress after the menu timeout: automatically plays the latest sermon, or the latest service when no sermon exists.
- Browse: `1`–`3` choose an item on the current page, `9` older, `7` newer, `0` main menu.
- Item with both recordings: `1` sermon, `2` full service, `0` main menu; timeout chooses the sermon.
- During chunked MP3 playback: `4` back one approximately five-minute chunk, `6` forward one chunk, `5` restart the current chunk, `0` main menu.
- During optional WebSocket streaming: `4`/`6` seek 30 seconds, `1`/`3` seek 5 minutes, `5` pause or resume, `0` stop playback.
- After playback: `1` replays, `2` plays the other recording when available, `0` main menu.

Items with only sermon audio or only service audio play immediately when selected.

## Multi-part audio chunks

`phone/manifest.json` schema 1 accepts optional `sermon_audio_urls` and `service_audio_urls` arrays beside the original singular URL fields. A present, non-empty array is authoritative and is played in list order. When it is absent or null, the singular `sermon_audio_url` or `service_audio_url` remains a backwards-compatible one-chunk track. An explicitly empty array means the track is unavailable rather than silently mixing representations.

Every chunk URL must use HTTPS and exactly the same scheme and host as `MANIFEST_URL`. If any chunk in a track is invalid or off-origin, that entire track is treated as unavailable; the line never plays a partial service and never follows a cross-origin URL. Twilio, Plivo, and Telnyx receive one `<Play>` per callback inside an interruptible one-digit gather. When a chunk finishes without a keypress, the webhook redirects immediately to the next chunk, so playback remains nearly continuous; because every transition is stateless, callers can use `4`, `6`, `5`, or `0` without losing the whole service position.

Publish chunks at roughly five minutes each. That sizing remains far below Twilio's documented warning that files over 40 minutes can drop calls and Plivo's 10 MB per-`<Play>` limit while giving shut-in callers practical coarse seeking through 80-90 minute services. A 90-minute service therefore normally uses 18 chunks.

## Monitoring and troubleshooting

| Symptom | Likely cause | Check |
| --- | --- | --- |
| Provider reports HTTP 403 | Wrong auth token/public key, changed provider account, URL rewritten, missing signature, or an expired Telnyx timestamp | Compare the configured credential; confirm host/path/query and the exact raw POST body are preserved |
| HTTP 405 | Provider configured for an unsupported method | Use GET or POST; POST is recommended |
| Caller hears "unavailable" | Manifest unreachable, too large, malformed, empty, or non-HTTPS | Fetch `MANIFEST_URL` anonymously and validate JSON schema 1 |
| Menu omits a track | Track URL missing or on a different origin | Confirm media URL scheme and host exactly match `MANIFEST_URL` |
| Greeting is not played | `greeting_audio_url` is null, malformed, non-HTTPS, or cross-origin | Publish it on the same archive origin and wait up to 60 seconds |
| Old sermon list persists | Lambda cache has not expired or archive publication did not update the object | Wait up to 60 seconds, then verify object content and CDN cache headers |
| A long service stops or is missing chunks | Chunks are absent, over provider limits, or one URL is off-origin | Verify ordered plural URL arrays, chunk sizes/durations, HTTPS origin, and anonymous fetch of every chunk |
| DTMF choice loops or fails | Provider callback response timing out, XML invalid, or webhook URL wrong | Inspect provider debugger and Lambda logs for the same call id |
| No audio plays | Object URL unreachable, wrong content type, or provider cannot fetch the CDN | Fetch the URL anonymously; verify CDN permissions and MP3 encoding |
| Streaming uses chunks instead of WebSockets | `phone_stream_pcm` disabled, PCM missing or failing the availability probe, PCM URL cross-origin, or `STREAM_PUBLIC_BASE_URL` unset | Inspect `*_pcm_url` in the manifest, object reachability/range support, and the streamer environment |
| Stream seek does not move immediately | Provider audio buffer was not cleared or PCM object does not support ranges | Verify clear events in logs and request a small byte range anonymously |

Lambda logs are in CloudWatch Logs under the deployed function's log group. The application intentionally does not log auth tokens or signature secrets.

## Updating or rolling back

1. Build and upload a new zip under a new object key or version.
2. Update `DeploymentKey` and preferably `DeploymentObjectVersion` through CloudFormation.
3. Place a provider test call before changing production routing.
4. To roll back, update the stack to the prior object key/version. Keep prior zip objects until the replacement has passed live testing.

Production deployments, phone-number cutovers, and rollout expansion require explicit owner approval.
