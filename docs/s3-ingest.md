# S3 ingest — uploading service recordings to Georg

This document is the specification for getting service recordings to Georg through S3,
whether by the church-side uploader program or by hand. It is written for whoever builds
or runs the uploader; no Georg knowledge is assumed.

The idea: the church is responsible for getting its recordings into an S3 bucket. Georg's
server stays off while the upload runs — a 50 GB service over a small church connection
can take five hours — and when the upload is finished, S3 itself wakes Georg, which then
processes the service straight from S3. Georg never deletes anything from the bucket:
a bucket lifecycle rule deletes every upload after the retention period (60 days by
default), whether or not it was ever processed.

## The bucket

The bucket is created by Georg's CloudFormation stack when `EnableS3Ingest=true`
(deploy-aws.md). Its name is `georg-ingest-<aws-account-id>-<region>`, private,
encrypted, TLS-only, with all public access blocked.

Everything you upload goes under the `incoming/` prefix.

## Folder layout: one folder per service

Each service is one "folder" (key prefix) directly under `incoming/`, named with the
service date in ISO form:

```
incoming/2026-12-20/
```

That is the date as `YYYY-MM-DD` (December 20, 2026 is `2026-12-20`), optionally
followed by a space and a label (`2026-12-24 Christmas Eve`); Georg reads the date
from the front and ignores the rest. A congregation with a different naming
convention configures its own `folder_pattern`/`date_format`; the ISO date is only
the default.

Inside the folder:

```
incoming/2026-12-20/part1.mp4
incoming/2026-12-20/part2.mp4
incoming/2026-12-20/bulletin.pdf
incoming/2026-12-20/_complete
```

- **Video files** (`.mp4`, `.mkv`, `.mov`, `.m4v`) are the recording. A recording
  interrupted mid-service has several parts; Georg joins them **in key-name order**,
  so name them so they sort in the order they were recorded: `part1.mp4`, `part2.mp4`
  (not `part10.mp4` before `part2.mp4` — zero-pad if you ever reach ten).
- **Every other file** is a companion document handed to metadata generation, exactly
  like the bulletin in the Google Drive input. A bulletin PDF or DOCX whose name ends
  with the preacher's name is how Georg knows who preached; see the Google Drive input
  documentation for the naming conventions.
- **`_complete`** is the done marker: a zero-byte object written **last**, after every
  part is fully uploaded. Georg ignores a folder until the marker exists and no part is
  newer than it, so a half-uploaded service is never processed. It also is what wakes
  Georg: the bucket notifies Georg's wake Lambda when an object whose key ends with
  `_complete` is created under `incoming/`, and the Lambda starts the server.

Folders are flat, directly under `incoming/`; there are no year folders here because
nothing is kept long enough to archive.

## Uploading

Any S3 client works. Use multipart/resumable uploads: files are tens of gigabytes and
church connections drop. Both examples below do that automatically.

**rclone** (recommended; resumable, easy bandwidth limiting):

```sh
rclone config    # an "s3" remote named georg, provider AWS, region us-east-2,
                 # access key + secret from the upload credentials

# --s3-upload-cutoff and chunked multipart are rclone defaults;
# --bwlimit keeps the upload from saturating the church's connection during the week.
rclone copy ./service-files georg:georg-ingest-123456789012-us-east-2/incoming/2026-12-20/ \
  --bwlimit 5M --s3-storage-class STANDARD_IA --progress \
  --s3-no-check-bucket --s3-no-head

# then write the done marker, always last:
printf '' | rclone rcat georg:georg-ingest-123456789012-us-east-2/incoming/2026-12-20/_complete \
  --s3-no-check-bucket --s3-no-head
```

**AWS CLI v2:**

```sh
aws s3 sync ./service-files \
  s3://georg-ingest-123456789012-us-east-2/incoming/2026-12-20 \
  --storage-class STANDARD_IA

# the marker, last:
aws s3 cp - s3://georg-ingest-123456789012-us-east-2/incoming/2026-12-20/_complete < /dev/null
```

`aws s3 sync`/`cp` use multipart automatically for large files and can be re-run to
resume: already-uploaded files are skipped (the uploader's credentials are allowed to
list the prefix exactly so this works). If an upload is interrupted mid-file, the
abandoned multipart parts are cleaned up by the bucket after 7 days; re-running the
command starts that file over.

The destination's trailing `/` and the two extra rclone flags are required by the
credential's least-privilege policy (without the `/`, rclone first HEADs the path to
check whether it is a file, which the uploader may not do):
`--s3-no-check-bucket` skips rclone's bucket-existence probe (the uploader may list only
the `incoming/` prefix, not head the bucket) and `--s3-no-head` skips the post-upload
verification HEAD, which needs the `GetObject` permission the uploader deliberately does
not have — without it rclone reports a failure even though the file was stored. Upload
integrity still rests on the per-part checksums verified during the multipart upload
itself; the AWS CLI examples need no such flags because they verify nothing after upload.

Both tools saturate the connection by default. Limit bandwidth (`--bwlimit` for rclone;
there is no simple AWS CLI equivalent — use rclone or trickle if that matters) during
hours the connection is needed for other things.

## Storage class

Upload with the **STANDARD_IA** storage class. Every object is read exactly once —
when Georg fetches it for processing — and then sits untouched until the lifecycle rule
deletes it. At the default 60-day retention with roughly 430 GB held (seven weeks of
services), STANDARD_IA storage costs about $5.40/month. STANDARD storage for the same
data costs about twice that, and the per-request retrieval fee is trivial next to the
storage saving. Do not use a Glacier class: Georg must be able to read the files
immediately when it wakes.

## What happens after the marker is written

1. S3 notifies Georg's wake Lambda, which starts the server (about a minute).
2. Georg discovers the folder, checks it is complete (marker present, no part newer
   than the marker), and streams each part directly out of S3 with ffmpeg — the videos
   never land on Georg's disk.
3. The service goes through the normal pipeline and review flow, exactly as if it had
   come from Google Drive.
4. Nothing is deleted by Georg or by any person. The bucket's lifecycle rule expires
   everything under `incoming/` after the retention period (`IngestRetentionDays`,
   default 60 days), processed or not.

If the server is already running when the marker lands, discovery picks the folder up
on its next run.

## Credentials

Uploads need credentials allowed to write under `incoming/` — and nothing else. The
stack creates an IAM user (`IngestUploader`, shown in the stack outputs) whose policy is
exactly: `PutObject`, `AbortMultipartUpload`, `ListMultipartUploadParts` on
`incoming/*`, plus `ListBucket` limited to the `incoming/` prefix (so resumable
uploaders can skip files already sent). It cannot read objects back and cannot delete
anything. **The stack does not create an access key**: an admin creates one for that
user in the IAM console and hands it to whoever runs the uploader, once. If the key is
ever lost or leaked, deactivate it in the console and create a new one; nothing else
needs to change.

Alternative, for an uploader that runs as a service in another AWS account: a
cross-account role, which avoids long-lived keys entirely. The role lives in Georg's
account, not the uploader's — creating it in the uploader's account would still need a
matching grant in the bucket policy on Georg's side, two moving pieces in two accounts.
With `UploaderAccountId` set on the stack, the role `IngestUploaderRole` (its ARN is a
stack output) carries the same write-only policy as the IAM user, and its trust policy
lets exactly that account assume it. Set `UploaderExternalId` too when the uploading
service is run by a third party: the uploader must then present that shared secret when
assuming the role, so no other customer of theirs can use the role by knowing its ARN.
The uploader assumes the role with its own AWS credentials. Configure it as a profile
so the SDK renews the session automatically — exporting the assumed credentials once
(e.g. into rclone's `env_auth`) gives a fixed one-hour session that dies in the middle
of a multi-hour upload:

```ini
# ~/.aws/config on the uploading machine
[profile georg-ingest]
role_arn = arn:aws:iam::<georg-account-id>:role/IngestUploaderRole
# the uploader account's own credentials:
source_profile = default
# or, on EC2/ECS, omit source_profile and use: credential_source = Ec2InstanceMetadata
# with UploaderExternalId set, also: external_id = <the agreed secret>
```

and set `profile = georg-ingest` in the rclone remote (or `AWS_PROFILE` for the AWS
CLI). This is the better option when the uploader itself runs on AWS, and unnecessary
complexity when it runs on a church office PC.

## Georg-side configuration

```toml
[[inputs]]
name = "s3"
type = "s3"
options = { bucket = "georg-ingest-123456789012-us-east-2", prefix = "incoming/", }
```

Georg reads with the EC2 instance role (the default AWS credential chain); no keys are
configured. Options beyond the example: `region`, `endpoint_url` (S3-compatible
storage), `date_format`, `video_extensions`, `done_marker` (default `_complete`; keep the default — the bucket's wake notification
matches only `_complete`, so a custom marker is never noticed until the next scheduled wake),
`require_marker` (default true; set false only for uploaders that cannot write a
marker — completeness then falls back to `stable_minutes`, default 10, after which an
unchanged folder counts as done), and `presign_expiry_seconds` (default 48 hours; must
cover the longest processing job, because each part is streamed through a presigned URL
whose expiry is checked every time ffmpeg reads more of the file).
