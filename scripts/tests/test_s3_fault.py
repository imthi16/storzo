"""Unit tests for Phase 0 fault-harness helpers. No Docker, no network."""
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import s3_fault as fault


def test_classify_readback_intact_absent_corrupt():
    expected = b"abcdef"
    assert fault.classify_readback(b"abcdef", expected) == "intact"
    assert fault.classify_readback(None, expected) == "absent"
    assert fault.classify_readback(b"abc", expected) == "corrupt"
    assert fault.classify_readback(b"abcdefg", expected) == "corrupt"


def test_gated_body_is_seekable_and_pauses_after_hash_rewind():
    data = b"x" * 200_000
    body = fault.GatedBody(data, pause_after=1024)
    hashed = body.read()
    assert hashed == data
    body.seek(0)
    first = body.read(4096)
    assert first == data[:4096]
    assert body.paused.is_set()
    body.release.set()
    rest = body.read()
    assert first + rest == data


def test_gated_body_readinto_matches_read():
    data = b"abcdefghij"
    body = fault.GatedBody(data, pause_after=100)
    buf = bytearray(4)
    body.seek(0)
    n = body.readinto(buf)
    assert n == 4
    assert bytes(buf) == b"abcd"


def test_abort_body_raises_after_pause_point():
    data = b"y" * 50_000
    body = fault.AbortBody(data, pause_after=1024)
    assert body.read() == data
    body.seek(0)
    try:
        body.read(2048)
    except BrokenPipeError:
        return
    raise AssertionError("abort body continued after the pause point")


def test_sha_matches_hashlib():
    data = b"storzo-phase0"
    import hashlib
    assert fault.sha(data) == hashlib.sha256(data).hexdigest()
    # keep io imported so a missing IOBase implementation fails collection
    assert issubclass(fault.GatedBody, io.IOBase)
