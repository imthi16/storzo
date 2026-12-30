#!/usr/bin/env python3
"""S3 conformance suite for the Storzo storage contract (SPEC-hybrid-storage §3, §7).

Runs the operation subset Storzo actually uses against ANY S3 endpoint, so the same
file judges SeaweedFS today and the own engine later. Creates one uniquely named
scratch bucket and removes it; never touches existing buckets.

  S3_ENDPOINT=http://localhost:8333 S3_ACCESS_KEY=... S3_SECRET_KEY=... python3 scripts/s3_conformance.py
  (falls back to ./.env for the keys; CONFORMANCE_ENDPOINT also accepted)

The default endpoint is the Compose gateway on :8333. Point CONFORMANCE_ENDPOINT at
SeaweedFS itself to judge storage without the gateway. CopyObject is required only
when CONFORMANCE_REQUIRE_COPY is set: the gateway currently answers 501.

Exit 0 = all required checks passed; 1 = a required check failed.
"Observation" checks record engine-specific behaviour and never fail the run.
"""
import hashlib
import json
import os
import secrets
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

env = Path(__file__).resolve().parents[1] / ".env"
if env.exists():
    for line in env.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k, v)

ENDPOINT = os.getenv("CONFORMANCE_ENDPOINT") or os.getenv("S3_ENDPOINT", "http://localhost:8333")
REQUIRE_COPY = os.getenv("CONFORMANCE_REQUIRE_COPY", "").lower() in ("1", "true", "yes")
JSON_PATH = None
if "--json" in sys.argv:
    idx = sys.argv.index("--json")
    if idx + 1 >= len(sys.argv):
        raise SystemExit("usage: scripts/s3_conformance.py [--json PATH]")
    JSON_PATH = sys.argv[idx + 1]

s3 = boto3.client(
    "s3", endpoint_url=ENDPOINT, region_name="us-east-1",
    aws_access_key_id=os.environ["S3_ACCESS_KEY"], aws_secret_access_key=os.environ["S3_SECRET_KEY"],
    config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
)
BUCKET = "storzo-conf-" + uuid.uuid4().hex[:12]
results = []  # (name, ok, required, detail)


def check(name, required=True):
    def deco(fn):
        try:
            detail = fn() or ""
            results.append((name, True, required, detail))
        except Exception as e:  # noqa: BLE001 - a failed check is data, not a crash
            results.append((name, False, required, f"{type(e).__name__}: {e}"))
        return fn
    return deco


def code(e):
    return e.response["Error"]["Code"]


def expect_error(fn, *codes):
    try:
        fn()
    except ClientError as e:
        assert code(e) in codes, f"got {code(e)}, want one of {codes}"
        return code(e)
    raise AssertionError(f"no error, want one of {codes}")


sha = lambda b: hashlib.sha256(b).hexdigest()
BODY = secrets.token_bytes(300_000)


@check("bucket: create + head + appears in list")
def _():
    s3.create_bucket(Bucket=BUCKET)
    s3.head_bucket(Bucket=BUCKET)
    assert BUCKET in [b["Name"] for b in s3.list_buckets()["Buckets"]]


@check("object: put/get roundtrip, sha256, content-type")
def _():
    s3.put_object(Bucket=BUCKET, Key="a/one.bin", Body=BODY, ContentType="application/x-test")
    r = s3.get_object(Bucket=BUCKET, Key="a/one.bin")
    assert sha(r["Body"].read()) == sha(BODY)
    assert r["ContentType"] == "application/x-test"


@check("object: head reports length")
def _():
    assert s3.head_object(Bucket=BUCKET, Key="a/one.bin")["ContentLength"] == len(BODY)


@check("object: range get (middle, suffix)")
def _():
    mid = s3.get_object(Bucket=BUCKET, Key="a/one.bin", Range="bytes=1000-1999")["Body"].read()
    assert mid == BODY[1000:2000]
    tail = s3.get_object(Bucket=BUCKET, Key="a/one.bin", Range="bytes=-500")["Body"].read()
    assert tail == BODY[-500:]


@check("object: overwrite replaces content")
def _():
    s3.put_object(Bucket=BUCKET, Key="a/one.bin", Body=b"v2")
    assert s3.get_object(Bucket=BUCKET, Key="a/one.bin")["Body"].read() == b"v2"


@check("object: empty body")
def _():
    s3.put_object(Bucket=BUCKET, Key="empty", Body=b"")
    assert s3.get_object(Bucket=BUCKET, Key="empty")["Body"].read() == b""


@check("metadata: x-amz-meta roundtrip (case-insensitive key)")
def _():
    s3.put_object(Bucket=BUCKET, Key="m", Body=b"x", Metadata={"sha256": "abc"})
    got = {k.lower(): v for k, v in s3.head_object(Bucket=BUCKET, Key="m")["Metadata"].items()}
    assert got.get("sha256") == "abc", got
    got_get = {k.lower(): v for k, v in s3.get_object(Bucket=BUCKET, Key="m")["Metadata"].items()}
    assert got_get.get("sha256") == "abc", got_get


@check("metadata: key case as returned (observation)", required=False)
def _():
    head = list(s3.head_object(Bucket=BUCKET, Key="m")["Metadata"])
    get = list(s3.get_object(Bucket=BUCKET, Key="m")["Metadata"])
    return f"HEAD {head} GET {get}"


@check("list: prefix + delimiter + pagination + continuation")
def _():
    for k in ("p/1", "p/2", "p/3", "p/sub/4", "q/5"):
        s3.put_object(Bucket=BUCKET, Key=k, Body=b"z")
    r = s3.list_objects_v2(Bucket=BUCKET, Prefix="p/", Delimiter="/")
    assert [c["Key"] for c in r["Contents"]] == ["p/1", "p/2", "p/3"], r
    assert [c["Prefix"] for c in r["CommonPrefixes"]] == ["p/sub/"]
    keys, token, seen = [], None, set()
    for _page in range(10):  # 4 keys at MaxKeys=2 need 2 pages; 10 bounds a broken endpoint
        kw = {"ContinuationToken": token} if token else {}
        r = s3.list_objects_v2(Bucket=BUCKET, Prefix="p/", MaxKeys=2, **kw)
        keys += [c["Key"] for c in r.get("Contents", [])]
        if not r["IsTruncated"]:
            break
        token = r.get("NextContinuationToken")
        assert token and token not in seen, f"truncated page gave missing/repeated token: {token!r}"
        seen.add(token)
    else:
        raise AssertionError("pagination did not finish in 10 pages")
    assert keys == ["p/1", "p/2", "p/3", "p/sub/4"], keys


@check("multipart: 3 parts commit, sha256 of whole")
def _():
    parts_data = [secrets.token_bytes(5 * 1024 * 1024), secrets.token_bytes(5 * 1024 * 1024), secrets.token_bytes(123_456)]
    up = s3.create_multipart_upload(Bucket=BUCKET, Key="mp/big")["UploadId"]
    parts = []
    for i, d in enumerate(parts_data, 1):
        e = s3.upload_part(Bucket=BUCKET, Key="mp/big", UploadId=up, PartNumber=i, Body=d)["ETag"]
        parts.append({"ETag": e, "PartNumber": i})
    s3.complete_multipart_upload(Bucket=BUCKET, Key="mp/big", UploadId=up, MultipartUpload={"Parts": parts})
    got = s3.get_object(Bucket=BUCKET, Key="mp/big")["Body"].read()
    assert sha(got) == sha(b"".join(parts_data))


@check("multipart: abort leaves no object")
def _():
    up = s3.create_multipart_upload(Bucket=BUCKET, Key="mp/aborted")["UploadId"]
    s3.upload_part(Bucket=BUCKET, Key="mp/aborted", UploadId=up, PartNumber=1, Body=b"x" * 1024)
    s3.abort_multipart_upload(Bucket=BUCKET, Key="mp/aborted", UploadId=up)
    expect_error(lambda: s3.head_object(Bucket=BUCKET, Key="mp/aborted"), "404", "NoSuchKey")
    # a no-op abort also leaves no visible object; the upload id must actually be dead
    expect_error(lambda: s3.list_parts(Bucket=BUCKET, Key="mp/aborted", UploadId=up), "NoSuchUpload")
    leftover = s3.list_multipart_uploads(Bucket=BUCKET).get("Uploads") or []
    assert not any(u["UploadId"] == up for u in leftover), leftover


@check("presigned GET works without credentials")
def _():
    s3.put_object(Bucket=BUCKET, Key="pre", Body=b"presigned-ok")
    url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": "pre"}, ExpiresIn=60)
    with urllib.request.urlopen(url, timeout=10) as r:
        assert r.read() == b"presigned-ok"


@check("presigned PUT works without credentials")
def _():
    url = s3.generate_presigned_url(
        "put_object", Params={"Bucket": BUCKET, "Key": "preput", "ContentType": "text/plain"}, ExpiresIn=60,
    )
    req = urllib.request.Request(url, data=b"presigned-put", method="PUT", headers={"Content-Type": "text/plain"})
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status in (200, 204), r.status
    assert s3.get_object(Bucket=BUCKET, Key="preput")["Body"].read() == b"presigned-put"


@check("copy: CopyObject roundtrip" if REQUIRE_COPY else "copy: CopyObject (observation: gateway returns 501)",
       required=REQUIRE_COPY)
def _():
    src = b"copy-source-bytes"
    s3.put_object(Bucket=BUCKET, Key="copy/src", Body=src, ContentType="text/plain", Metadata={"sha256": "copyhash"})
    try:
        s3.copy_object(Bucket=BUCKET, Key="copy/dst", CopySource={"Bucket": BUCKET, "Key": "copy/src"})
    except ClientError as e:
        if not REQUIRE_COPY and code(e) in ("NotImplemented", "501"):
            return f"copy returned {code(e)}"
        raise
    got = s3.get_object(Bucket=BUCKET, Key="copy/dst")
    assert got["Body"].read() == src
    meta = {k.lower(): v for k, v in got.get("Metadata", {}).items()}
    assert meta.get("sha256") == "copyhash", meta
    return "copied"


@check("errors: missing key, missing bucket, bad signature")
def _():
    expect_error(lambda: s3.get_object(Bucket=BUCKET, Key="nope"), "NoSuchKey")
    expect_error(lambda: s3.head_object(Bucket=BUCKET, Key="nope"), "404", "NoSuchKey", "NotFound")
    expect_error(lambda: s3.head_bucket(Bucket="storzo-conf-missing-" + uuid.uuid4().hex[:8]), "404", "NoSuchBucket")
    bad = boto3.client("s3", endpoint_url=ENDPOINT, region_name="us-east-1", aws_access_key_id=os.environ["S3_ACCESS_KEY"],
                       aws_secret_access_key="wrong" * 8,
                       config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, retries={"max_attempts": 1}))
    expect_error(lambda: bad.list_objects_v2(Bucket=BUCKET), "SignatureDoesNotMatch", "403", "AccessDenied")


@check("object: delete, then 404; delete of missing key is idempotent")
def _():
    s3.delete_object(Bucket=BUCKET, Key="pre")
    expect_error(lambda: s3.head_object(Bucket=BUCKET, Key="pre"), "404", "NoSuchKey")
    s3.delete_object(Bucket=BUCKET, Key="pre")


@check("bucket: delete non-empty is refused (observation)", required=False)
def _():
    try:
        s3.delete_bucket(Bucket=BUCKET)
    except ClientError as e:
        status = e.response["ResponseMetadata"]["HTTPStatusCode"]
        return f"refused with {code(e)} HTTP {status}"
    raise AssertionError("non-empty bucket was deleted; Storzo expects BucketNotEmpty/409")


def empty_bucket():
    try:
        for upload in s3.list_multipart_uploads(Bucket=BUCKET).get("Uploads") or []:
            s3.abort_multipart_upload(Bucket=BUCKET, Key=upload["Key"], UploadId=upload["UploadId"])
    except ClientError:
        pass
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
        for o in page.get("Contents", []):
            s3.delete_object(Bucket=BUCKET, Key=o["Key"])


try:
    empty_bucket()
except Exception as e:  # noqa: BLE001
    print(f"cleanup incomplete for {BUCKET}: {e}", file=sys.stderr)


@check("bucket: delete empty bucket")
def _():
    s3.delete_bucket(Bucket=BUCKET)


width = max(len(n) for n, *_ in results)
failed = 0
print(f"endpoint: {ENDPOINT}")
report = []
for name, ok, required, detail in results:
    tag = "PASS" if ok else ("FAIL" if required else "NOTE")
    failed += (not ok) and required
    print(f"{tag}  {name.ljust(width)}  {detail}")
    report.append({"name": name, "ok": ok, "required": required, "detail": detail, "tag": tag})
print(f"{len(results) - failed}/{len(results)} ok, {failed} required failure(s)")
if JSON_PATH:
    Path(JSON_PATH).write_text(json.dumps({
        "endpoint": ENDPOINT,
        "require_copy": REQUIRE_COPY,
        "failed_required": failed,
        "checks": report,
    }, indent=2) + "\n")
sys.exit(1 if failed else 0)
