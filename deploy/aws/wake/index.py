# SPDX-License-Identifier: AGPL-3.0-only
"""Wake origin (Lambda function URL) and S3 ingest trigger: start the Georg instance.

CloudFront serves this page as its custom error response when the instance
does not answer, at the original URL, so the meta-refresh reloads the page the
browser asked for. This page never redirects: it starts the instance if needed
and reloads until the instance origin answers and CloudFront stops serving it.
The health check uses ORIGIN_URL (the origin hostname, which resolves only
while the instance is running). S3 event notifications (an upload's done marker)
skip the page and the probe: they only start the instance and return a small
JSON body. Inlined into deploy/aws/georg.yaml; keep under 4096 chars.
"""

import html
import json
import os
import urllib.request

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="5"><title>Georg Media</title></head>
<body style="font-family:sans-serif;max-width:32em;margin:4em auto;padding:0 1em">
<h1>Georg Media</h1><p>{}</p><p><small>This page reloads by itself.</small></p></body></html>"""
STARTING = "Starting Georg Media; this takes about a minute."


def healthy(url, timeout=3.0):
    try:
        with urllib.request.urlopen(url + "/healthz", timeout=timeout) as r:
            return r.status == 200
    except OSError:
        return False


def page(message, status=200):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"},
        "body": PAGE.format(html.escape(message)),
    }


def s3_event(event):
    records = event.get("Records") if isinstance(event, dict) else None
    return bool(records) and all(
        r.get("eventSource") == "aws:s3" for r in records if isinstance(r, dict)
    )


def answer(message, started):
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"message": message, "started": started}),
    }


def handler(event, context, ec2=None, probe=healthy):
    instance_id = os.environ["INSTANCE_ID"]
    origin_url = os.environ["ORIGIN_URL"].rstrip("/")
    if ec2 is None:
        import boto3

        ec2 = boto3.client("ec2")
    by_upload = s3_event(event)
    reservations = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"]
    state = reservations[0]["Instances"][0]["State"]["Name"]
    if state == "stopped":
        ec2.start_instances(InstanceIds=[instance_id])
        return answer("started", True) if by_upload else page(STARTING)
    if state == "pending":
        return answer("starting", False) if by_upload else page(STARTING)
    if state == "running":
        if by_upload:
            return answer("already running", False)
        if probe(origin_url):
            return page("Georg Media is up; reloading to hand you over to it.")
        return page(STARTING)
    if state in ("stopping", "shutting-down"):
        if by_upload:
            # Lambda retries the async invocation, and the retry starts the
            # instance once it has stopped; answering success would lose the wake.
            raise RuntimeError(f"instance is {state}; retry later")
        return page("Georg Media is shutting down after being idle; it will start again shortly.")
    if by_upload:
        return answer(f"cannot start (state: {state})", False)
    return page(f"Georg Media cannot be started (instance state: {state}).", 503)
