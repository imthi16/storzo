# SeaweedFS Phase 0 baseline

Recorded 2026-12-30 against the Compose stack on this repository's Phase 0 branch.
This is a measurement of the current SeaweedFS + gateway data plane, not a
production-readiness claim and not an engine implementation.

Storzo remains a management console over SeaweedFS. README and CLAUDE.md still
say this is not a custom storage engine.

## What was run

| Item | Value |
| --- | --- |
| Date | 2026-12-30, about 19:50–20:00 IST |
| SeaweedFS image | `chrislusf/seaweedfs:4.53_full` |
| `weed version` | `version 30GB 4.53 4ab66fb76 linux amd64` |
| Client | boto3 1.44.1, SigV4, path-style, plain HTTP |
| Gateway endpoint | `http://localhost:8333` (Compose publishes the gateway only) |
| Direct SeaweedFS | `http://storage:8333` from the backend container (`CONFORMANCE_REQUIRE_COPY=1`) |
| Conformance suite | `scripts/s3_conformance.py` |
| Fault harness | `scripts/s3_fault.py` (kill -9, client abort, volume truncate, restart) |

Commands:

```bash
python3 scripts/setup_env.py
docker compose up -d --build
python3 scripts/s3_conformance.py
# Direct SeaweedFS, CopyObject required:
# docker compose exec -e CONFORMANCE_ENDPOINT=http://storage:8333 \
#   -e CONFORMANCE_REQUIRE_COPY=1 backend python /tmp/s3_conformance.py
python3 scripts/s3_fault.py
python3 -m pytest -q scripts/tests
```

The first live conformance run of the original suite was 16/16. After filling
the remaining §3/§7 operations, both endpoints were 18/18. The fault harness
was 9/9. No required check failed. Checks were not relaxed to get that result.

## Conformance: gateway (`localhost:8333`)

18/18 ok, 0 required failures.

| Check | Result | Detail |
| --- | --- | --- |
| bucket create / head / list | PASS | |
| put/get SHA-256 and Content-Type | PASS | |
| head length | PASS | |
| Range middle and suffix | PASS | |
| overwrite | PASS | |
| empty body | PASS | |
| `x-amz-meta-sha256` round-trip, case-insensitive | PASS | |
| metadata key case (observation) | PASS | HEAD and GET returned `Sha256` |
| list prefix, delimiter, pagination | PASS | |
| multipart 3-part commit | PASS | |
| multipart abort, upload id dead | PASS | |
| presigned GET | PASS | |
| presigned PUT | PASS | |
| CopyObject (observation) | PASS | `NotImplemented` (gateway 501) |
| missing key, missing bucket, bad signature | PASS | GET missing key `NoSuchKey`; HEAD missing key `404` |
| delete then 404; missing delete idempotent | PASS | |
| delete non-empty bucket (observation) | PASS | refused `BucketNotEmpty` HTTP 409 |
| delete empty bucket | PASS | |

## Conformance: SeaweedFS direct (`storage:8333`)

18/18 ok, 0 required failures. CopyObject was required on this run.

Differences from the gateway path:

| Observation | Direct SeaweedFS | Through gateway |
| --- | --- | --- |
| Metadata key case | `sha256` as sent | `Sha256` |
| CopyObject | copies bytes and metadata | 501 `NotImplemented` |
| Non-empty DeleteBucket | `BucketNotEmpty` HTTP 409 | same |

SeaweedFS 4.53 refused non-empty bucket delete on both paths. The earlier suite
comment that SeaweedFS deletes a non-empty bucket did not match this pin.

## Fault harness (through the gateway)

9/9 ok, 0 required failures. Scratch bucket `storzo-fault-b2f854d4b92b`.

| Check | Result | Detail |
| --- | --- | --- |
| Acknowledged PUT survives `kill -9` of storage | PASS | SHA-256 `292172e7c18e5e676439451378b0e034515078b6d13930949c5f51fe5021d6e4` |
| Acknowledged multipart commit survives `kill -9` | PASS | SHA-256 `759c1384177c00e07b7a60e8d8b1bf270d50196b09e86ed7aaf1f641c6528f27` |
| `kill -9` during PUT | PASS | PUT returned 502; object absent after restart; no torn bytes |
| `kill -9` during multipart commit | PASS | complete finished before the kill landed; object intact, not torn |
| Client abort during PUT | PASS | object absent; no torn bytes |
| Truncate scratch volume `.dat` by 32 KiB, then `kill -9` | PASS | `keep.bin` and `acked.bin` intact; `victim.bin` `InternalError`; no wrong bytes |
| Graceful `compose restart storage` | PASS | acknowledged object SHA-256 unchanged |
| Power-cut / block-device loss (observation) | recorded | not proven in containers |

The volume-truncate case restores the `.dat`/`.idx` files afterwards so the
Compose volume is left usable. It only touches the scratch bucket's volume
file (`/data/<bucket>_<id>.dat`).

## What this baseline does not prove

- Power-loss or torn disk writes at the block layer. Containers cannot show that
  without fault-injecting block devices. The harness records this as an
  observation, not a pass of power-cut semantics.
- fsync behaviour as a published SeaweedFS guarantee. Kill-after-ack is one
  crash sample on one host, not an fsync claim.
- HTTPS, AWS CLI, load, versioning, object lock, or full S3 parity.
- Gateway CopyObject or non-trailer-free chunked uploads; those remain 501.
- That a future engine is complete. Phase 1 still needs its own gate.
  README/CLAUDE.md's "not a custom storage engine" line stays until then.

## How to re-run

Need a running Compose stack, boto3, and Docker. The fault harness restarts and
`kill -9`s only the `storage` service. Do not run it against data you care
about. Never use `docker compose down -v` on a volume you need.
