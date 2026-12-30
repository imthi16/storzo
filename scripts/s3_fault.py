#!/usr/bin/env python3
"""Phase 0 fault harness for the Storzo storage contract (SPEC-hybrid-storage §7).

Runs against a live Docker Compose stack. Creates one scratch bucket, injects
crash and torn-write faults, and SHA-256-checks every surviving object. Never
touches existing buckets. Power-cut / block-device loss is listed as not proven:
containers cannot simulate that without a fault-injecting block layer.

  python3 scripts/s3_fault.py
  python3 scripts/s3_fault.py --json /tmp/fault.json

Required invariants:
- an acknowledged PUT or multipart commit survives kill -9 of storage
- a kill or client abort during PUT leaves the key absent or complete, never torn
- a truncated volume file never returns wrong bytes for a surviving object

Exit 0 = all required checks passed; 1 = a required check failed.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[1]
JSON_PATH = None
results = []  # (name, ok, required, detail)
BUCKET = "storzo-fault-" + uuid.uuid4().hex[:12]
ENDPOINT = "http://localhost:8333"
s3 = None
acked = b""
acked_sha = ""
mp_parts: list[bytes] = []
mp_whole = b""


def load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k, v)
    global ENDPOINT, JSON_PATH
    ENDPOINT = os.getenv("CONFORMANCE_ENDPOINT") or os.getenv("S3_ENDPOINT", "http://localhost:8333")
    if "--json" in sys.argv:
        idx = sys.argv.index("--json")
        if idx + 1 >= len(sys.argv):
            raise SystemExit("usage: scripts/s3_fault.py [--json PATH]")
        JSON_PATH = sys.argv[idx + 1]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def classify_readback(got: bytes | None, expected: bytes) -> str:
    """intact / absent / corrupt. Corrupt means bytes came back that are not the object."""
    if got is None:
        return "absent"
    if got == expected:
        return "intact"
    return "corrupt"


def client():
    return boto3.client(
        "s3", endpoint_url=ENDPOINT, region_name="us-east-1",
        aws_access_key_id=os.environ["S3_ACCESS_KEY"], aws_secret_access_key=os.environ["S3_SECRET_KEY"],
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                      retries={"max_attempts": 1}, connect_timeout=5, read_timeout=60),
    )


def check(name, required=True):
    def deco(fn):
        try:
            detail = fn() or ""
            results.append((name, True, required, detail))
        except Exception as e:  # noqa: BLE001
            results.append((name, False, required, f"{type(e).__name__}: {e}"))
        return fn
    return deco


def compose(*args, check_rc=True):
    return subprocess.run(["docker", "compose", *args], cwd=ROOT, check=check_rc,
                          capture_output=True, text=True)


def wait_bucket(timeout=90):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            s3.head_bucket(Bucket=BUCKET)
            return
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1)
    raise RuntimeError(f"storage did not recover: {last}")


def kill_storage():
    compose("kill", "-s", "KILL", "storage")


def start_storage():
    compose("start", "storage")


def get_or_none(key):
    try:
        return s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code in ("NoSuchKey", "404", "NoSuchBucket"):
            return None
        raise


class GatedBody(io.IOBase):
    """Seekable body that pauses after the first upload bytes so a kill can land mid-PUT."""

    def __init__(self, data: bytes, pause_after: int = 64 * 1024):
        self._data = data
        self._pos = 0
        self.pause_after = pause_after
        self.paused = threading.Event()
        self.release = threading.Event()
        self._hashing = True
        self._seen_eof = False

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self._pos

    def seek(self, off, whence=0):
        if whence == 0:
            self._pos = off
        elif whence == 1:
            self._pos += off
        else:
            self._pos = len(self._data) + off
        if self._pos == 0 and self._seen_eof:
            self._hashing = False
        return self._pos

    def _read(self, n):
        if n is None or n < 0:
            n = len(self._data) - self._pos
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        if self._pos >= len(self._data):
            self._seen_eof = True
        if not self._hashing and self._pos >= self.pause_after and not self.paused.is_set():
            self.paused.set()
            self.release.wait(timeout=30)
        return chunk

    def read(self, n=-1):
        return self._read(n)

    def readinto(self, b):
        chunk = self._read(len(b))
        b[:len(chunk)] = chunk
        return len(chunk)


class AbortBody(GatedBody):
    def _read(self, n):
        hashing = self._hashing
        self._hashing = True  # skip the kill-during-PUT pause
        try:
            chunk = GatedBody._read(self, n)
        finally:
            self._hashing = hashing
        if not hashing and self._pos >= self.pause_after:
            raise BrokenPipeError("client abort during PUT")
        return chunk


def volume_dat():
    listed = compose("exec", "-T", "storage", "sh", "-c", f"ls /data/{BUCKET}_*.dat")
    paths = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
    if not paths:
        raise RuntimeError(f"no volume file for {BUCKET}")
    return paths[-1]


def run_checks():
    @check("setup: scratch bucket")
    def _():
        s3.create_bucket(Bucket=BUCKET)

    @check("durability: acknowledged PUT survives kill -9")
    def _():
        s3.put_object(Bucket=BUCKET, Key="acked.bin", Body=acked)
        kill_storage()
        start_storage()
        wait_bucket()
        got = get_or_none("acked.bin")
        state = classify_readback(got, acked)
        assert state == "intact", f"acked PUT after kill -9 was {state}"
        return f"sha256 {acked_sha}"

    @check("durability: acknowledged multipart commit survives kill -9")
    def _():
        upload = s3.create_multipart_upload(Bucket=BUCKET, Key="acked-mp.bin")["UploadId"]
        parts = []
        for i, data in enumerate(mp_parts, 1):
            etag = s3.upload_part(Bucket=BUCKET, Key="acked-mp.bin", UploadId=upload,
                                  PartNumber=i, Body=data)["ETag"]
            parts.append({"ETag": etag, "PartNumber": i})
        s3.complete_multipart_upload(Bucket=BUCKET, Key="acked-mp.bin", UploadId=upload,
                                     MultipartUpload={"Parts": parts})
        kill_storage()
        start_storage()
        wait_bucket()
        got = get_or_none("acked-mp.bin")
        state = classify_readback(got, mp_whole)
        assert state == "intact", f"acked multipart after kill -9 was {state}"
        return f"sha256 {sha(mp_whole)}"

    @check("fault: kill -9 during PUT leaves no torn object")
    def _():
        body = secrets.token_bytes(2 * 1024 * 1024)
        gate = GatedBody(body)
        outcome = {}

        def put():
            try:
                client().put_object(Bucket=BUCKET, Key="inflight.bin", Body=gate, ContentLength=len(body))
                outcome["result"] = "completed"
            except Exception as e:  # noqa: BLE001
                outcome["result"] = f"{type(e).__name__}: {e}"

        thread = threading.Thread(target=put)
        thread.start()
        assert gate.paused.wait(timeout=20), "PUT never reached the pause point"
        kill_storage()
        gate.release.set()
        thread.join(timeout=30)
        assert not thread.is_alive(), "PUT thread hung after kill"
        start_storage()
        wait_bucket()
        got = get_or_none("inflight.bin")
        state = classify_readback(got, body)
        assert state in ("absent", "intact"), f"in-flight PUT was {state}"
        return f"put={outcome.get('result')}; object {state}"

    @check("fault: kill -9 during multipart commit leaves no torn object")
    def _():
        parts_data = [secrets.token_bytes(5 * 1024 * 1024) for _ in range(4)]
        whole = b"".join(parts_data)
        upload = s3.create_multipart_upload(Bucket=BUCKET, Key="inflight-mp.bin")["UploadId"]
        parts = []
        for i, data in enumerate(parts_data, 1):
            etag = s3.upload_part(Bucket=BUCKET, Key="inflight-mp.bin", UploadId=upload,
                                  PartNumber=i, Body=data)["ETag"]
            parts.append({"ETag": etag, "PartNumber": i})
        outcome = {}

        def complete():
            try:
                client().complete_multipart_upload(
                    Bucket=BUCKET, Key="inflight-mp.bin", UploadId=upload, MultipartUpload={"Parts": parts},
                )
                outcome["result"] = "completed"
            except Exception as e:  # noqa: BLE001
                outcome["result"] = f"{type(e).__name__}: {e}"

        thread = threading.Thread(target=complete)
        thread.start()
        time.sleep(0.01)
        compose("pause", "storage", check_rc=False)
        kill_storage()
        compose("unpause", "storage", check_rc=False)
        thread.join(timeout=30)
        start_storage()
        wait_bucket()
        got = get_or_none("inflight-mp.bin")
        state = classify_readback(got, whole)
        assert state in ("absent", "intact"), f"in-flight multipart commit was {state}"
        return f"complete={outcome.get('result')}; object {state}"

    @check("fault: client abort during PUT leaves no torn object")
    def _():
        body = secrets.token_bytes(1024 * 1024)
        try:
            s3.put_object(Bucket=BUCKET, Key="aborted.bin", Body=AbortBody(body), ContentLength=len(body))
            put_result = "completed"
        except Exception as e:  # noqa: BLE001
            put_result = f"{type(e).__name__}"
        got = get_or_none("aborted.bin")
        state = classify_readback(got, body)
        assert state in ("absent", "intact"), f"aborted PUT was {state}"
        return f"put={put_result}; object {state}"

    @check("fault: truncated volume file never returns wrong bytes")
    def _():
        keep = secrets.token_bytes(80 * 1024)
        victim = secrets.token_bytes(120 * 1024)
        s3.put_object(Bucket=BUCKET, Key="keep.bin", Body=keep)
        s3.put_object(Bucket=BUCKET, Key="victim.bin", Body=victim)
        dat = volume_dat()
        size = int(compose("exec", "-T", "storage", "stat", "-c", "%s", dat).stdout.strip())
        backup_dat = Path("/tmp") / f"{BUCKET}.dat.bak"
        backup_idx = Path("/tmp") / f"{BUCKET}.idx.bak"
        idx = dat[:-4] + ".idx"
        compose("stop", "storage")
        compose("cp", f"storage:{dat}", str(backup_dat))
        compose("cp", f"storage:{idx}", str(backup_idx))
        compose("start", "storage")
        wait_bucket()
        new_size = max(0, size - 32 * 1024)
        compose("exec", "-T", "storage", "truncate", "-s", str(new_size), dat)
        observed = []
        try:
            kill_storage()
            start_storage()
            wait_bucket()
            for key, expected in (("keep.bin", keep), ("victim.bin", victim), ("acked.bin", acked)):
                try:
                    got = get_or_none(key)
                except ClientError as e:
                    observed.append(f"{key}=error:{e.response['Error']['Code']}")
                    continue
                state = classify_readback(got, expected)
                assert state != "corrupt", f"{key} returned wrong bytes after volume truncate"
                observed.append(f"{key}={state}")
            return f"truncated {dat} {size}->{new_size}; " + ", ".join(observed)
        finally:
            compose("stop", "storage", check_rc=False)
            compose("cp", str(backup_dat), f"storage:{dat}", check_rc=False)
            compose("cp", str(backup_idx), f"storage:{idx}", check_rc=False)
            compose("start", "storage", check_rc=False)
            wait_bucket()
            backup_dat.unlink(missing_ok=True)
            backup_idx.unlink(missing_ok=True)

    @check("restart: graceful storage restart keeps SHA-256")
    def _():
        compose("restart", "storage")
        wait_bucket()
        got = get_or_none("acked.bin")
        state = classify_readback(got, acked)
        assert state == "intact", f"acked object after restart was {state}"
        return f"sha256 {acked_sha}"

    @check("power-cut / block-device loss (observation: not proven in containers)", required=False)
    def _():
        return "not proven: needs block-device fault injection, not claimed"


def cleanup():
    try:
        wait_bucket(timeout=30)
        for upload in s3.list_multipart_uploads(Bucket=BUCKET).get("Uploads") or []:
            s3.abort_multipart_upload(Bucket=BUCKET, Key=upload["Key"], UploadId=upload["UploadId"])
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
            for obj in page.get("Contents", []):
                s3.delete_object(Bucket=BUCKET, Key=obj["Key"])
        s3.delete_bucket(Bucket=BUCKET)
    except Exception as e:  # noqa: BLE001
        print(f"cleanup incomplete for {BUCKET}: {e}", file=sys.stderr)


def report_and_exit():
    width = max((len(n) for n, *_ in results), default=10)
    failed = 0
    print(f"endpoint: {ENDPOINT}")
    print(f"bucket: {BUCKET}")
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
            "bucket": BUCKET,
            "failed_required": failed,
            "checks": report,
        }, indent=2) + "\n")
    sys.exit(1 if failed else 0)


def main():
    global s3, acked, acked_sha, mp_parts, mp_whole
    load_env()
    s3 = client()
    acked = secrets.token_bytes(256 * 1024)
    acked_sha = sha(acked)
    mp_parts = [secrets.token_bytes(5 * 1024 * 1024), secrets.token_bytes(64 * 1024)]
    mp_whole = b"".join(mp_parts)
    run_checks()
    cleanup()
    report_and_exit()


if __name__ == "__main__":
    main()
