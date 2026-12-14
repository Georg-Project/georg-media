# Uploading service recordings to Georg

This guide is for whoever gets a church's service recordings to Georg, by hand or with
an upload program. It covers everything you need to do; what Georg does with the
recordings afterwards is not your concern.

## In short

1. Upload each service's video into its own folder in the church's upload bucket.
2. When every file of that service has finished uploading, upload an empty file named
   `_complete` into the same folder.

That's all. Georg picks the service up automatically after it sees `_complete`.

## What you'll be given

Your Georg administrator gives you:

| | |
|---|---|
| Bucket | for example `georg-ingest-123456789012-us-east-2` |
| Region | for example `us-east-2` |
| Access key ID | starts with `AKIA` |
| Secret access key | a long random string |

Keep the secret access key private, like a password. If it's lost or may have been
seen by someone else, tell the administrator; they'll replace it with a new one.

The key can only add files to the bucket's `incoming/` folder and list what's there. It
cannot open, download or delete files, or reach anything else.

## Where files go

Each service gets its own folder under `incoming/`, named with the service date as
year-month-day:

```
incoming/2026-12-20/
```

If a church has more than one service on the same day, add a short label after the
date and a space, so each service gets its own folder:

```
incoming/2026-12-24 4pm/
incoming/2026-12-24 11pm/
```

Put the service's video in its folder. The usual video formats are accepted:
`.mp4`, `.mov`, `.mkv` and `.m4v`.

If a service was recorded as several files, for example because recording stopped and
restarted, upload all of them into the same folder. Georg joins them in alphabetical
order of their names, so that order must be the recording order. The names recorders
give their files usually already sort correctly; if you rename them, use `part1.mp4`,
`part2.mp4`, and so on, with a leading zero (`part01.mp4`) if there could be ten or more.

## The `_complete` file

Upload an empty file named `_complete` into the service's folder **after all of its
videos have finished uploading**. It tells Georg the service is ready. Until it
appears, Georg leaves the folder alone, so a half-finished upload is never processed.

```
incoming/2026-12-20/HyperDeck_0001.mp4
incoming/2026-12-20/_complete
```

Once `_complete` is uploaded, don't add, replace or remove anything in that folder. If
a service needs to be uploaded again, ask the administrator.

## How to upload

Any program that can upload to Amazon S3 works. Two good free options are
[rclone](https://rclone.org) and the [AWS CLI](https://aws.amazon.com/cli/); both run on
Windows, macOS and Linux. Whatever you use:

- **Use the `STANDARD_IA` storage class.** It halves the church's storage cost.
- **Expect long uploads.** A service is often tens of gigabytes and can take several
  hours. If an upload is interrupted, run the same command again: files that already
  finished are skipped, and a file that was cut off starts over.
- **Limit the upload speed** if the church needs its internet connection during the
  upload. rclone can do this; the AWS CLI can't.

The examples use the service of December 20, 2026, with its videos in a local folder
named `service`, and an empty file named `_complete` created beforehand. Run the second
command only after the first has finished without errors; if the first fails, run it
again until it succeeds.

### rclone

Set up once with `rclone config`: a new remote named `georg`, storage type "Amazon S3",
provider "AWS", your access key ID, secret access key and region. Then, for each
service:

```sh
rclone copy service "georg:BUCKET/incoming/2026-12-20/" \
  --s3-storage-class STANDARD_IA --s3-no-check-bucket --s3-no-head \
  --bwlimit 5M --progress

rclone copy _complete "georg:BUCKET/incoming/2026-12-20/" \
  --s3-no-check-bucket --s3-no-head --no-check-dest
```

Replace `BUCKET` with the bucket name. `--bwlimit 5M` caps the upload at 5 megabytes
per second; change or remove it as needed. Keep the `/` at the end of the destination
and the `--s3-no-…` and `--no-check-dest` options: the key can't read, and without them
rclone reports errors even when the upload would have worked.

### AWS CLI

Set up once with `aws configure`, entering your access key ID, secret access key and
region. Then, for each service:

```sh
aws s3 sync service "s3://BUCKET/incoming/2026-12-20/" \
  --storage-class STANDARD_IA

aws s3 cp _complete "s3://BUCKET/incoming/2026-12-20/_complete"
```

## Good to know

- **Files are deleted automatically 60 days after upload.** The bucket is a drop box,
  not a backup; keep your own copies if the church needs them.
- **You can't open or download files from the bucket.** A command that finishes without
  errors means the upload worked.
- **"Access Denied" errors** usually mean a wrong bucket name, a folder outside
  `incoming/`, or an rclone command missing the final `/` or one of the extra options
  shown above.
- **Questions or problems:** contact your Georg administrator.
