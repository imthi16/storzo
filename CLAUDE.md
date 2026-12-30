# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Storzo is a self-hosted S3 image-storage console: a React UI plus a FastAPI **management plane** over an upstream **SeaweedFS** S3 server (the data plane). It is a prototype for evaluating a MinIO replacement, not a custom storage engine — don't reimplement S3 features in the backend. Apps talk to SeaweedFS directly with S3 SDKs (`:8333`); only the browser console goes through the FastAPI API.

## Commands

```bash
# Backend tests (fake S3 adapter, no Docker needed)
cd backend && python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q                                  # all
python3 -m pytest -q tests/test_api.py -k <name>      # single test
python3 -m pytest -q --cov=app --cov-fail-under=85    # what CI runs
python3 -m ruff check app tests && python3 -m mypy app   # lint + types (CI gates)
# requirements.lock is the hash-pinned runtime set the Docker image installs. After editing
# requirements.txt: uv pip compile requirements.txt --python-version 3.12 --generate-hashes -o requirements.lock

# Frontend (CI runs lint, unit tests and the build)
cd frontend && npm ci
npm run lint && npm test && npm run build             # eslint, vitest (src/**/*.test.ts), tsc -b + vite build
npm run dev                                           # vite dev server

# Full stack
python3 scripts/setup_env.py        # writes .env with random secrets; never overwrites an existing .env
docker compose up -d --build        # UI at http://localhost:8088, S3 at http://localhost:8333 (loopback-bound)
grep '^ADMIN_PASSWORD=' .env        # admin login password
python3 scripts/smoke_test.py       # S3 data-plane smoke test against live stack (needs boto3)
python3 scripts/s3_conformance.py   # Phase 0 S3 contract suite against the live gateway
python3 scripts/s3_fault.py         # Phase 0 kill-9 / torn-write harness; restarts storage
bash scripts/verify_restart.sh      # restart containers, check data survives
bash scripts/demo_verify.sh         # build + smoke + restart/checksum in one go
bash scripts/k8s_demo_install.sh    # Kubernetes demo (needs BACKEND_IMAGE / FRONTEND_IMAGE env vars, kubectl, helm)
```

```bash
# Gateway (Go module: verification, proxy, audit emitter, storzo-mcp). CI runs gofmt, vet and race tests for it.
cd gateway && gofmt -l . && go vet ./... && go test -count=1 ./...
# Regenerate cross-language test vectors from the real Python issuer and botocore signer:
cd backend && python3 tests/gateway_vectors.py
# Acceptance script against a running stack (needs ADMIN_PASSWORD, S3 keys; CRED_SIGNING_KEY for the expired-token case):
python3 scripts/gateway_e2e.py            # --self-test checks its audit-coverage matcher offline
```

CI (`.github/workflows/ci.yml`) runs backend ruff + mypy + pytest (85% coverage) + pip-audit, frontend lint/test/build/audit, image build (backend, frontend, gateway) + Trivy, Helm lint, gateway gofmt/vet/race tests, `setup_env.py` + compose config validation, and an `e2e` job that brings the stack up with Compose and runs `scripts/gateway_e2e.py` then the Playwright suite (failure artifacts are uploaded). Never run `docker compose down -v` on data you care about — it deletes the named volumes.

## Architecture

- **`backend/app/`** — layered FastAPI package: `main.py` (app factory + startup checks), `config.py` (env constants, read at import time), `security.py` (signed session cookie + CSRF, `safe_bucket`/`safe_key`, `s3_failure`), `s3.py` (cached boto3 clients), `db.py` (SQLite audit, WAL), `stats.py` (bounded dashboard scan), `schemas.py`, `credentials.py` (scoped agent-credential signing), and `routers/` (`health`, `auth`, `buckets`, `objects`, `audit`, `dashboard`, `credentials`, `internal`).
  - Single admin user, no user table. Login issues a signed (`itsdangerous`) HttpOnly `storzo_session` cookie containing a CSRF token. Read endpoints depend on `require_login`; every mutating endpoint depends on `require_write`, which also requires the `x-csrf-token` header to match. New mutating routes must use `require_write`. The one deliberate exception is `POST /api/internal/audit`, authenticated by an HMAC of the body with `CRED_SIGNING_KEY` and blocked at nginx. `POST /api/credentials` needs `CRED_SIGNING_KEY` ≥32 chars (else 503) and a prefix ending in `/`.
  - Startup fails closed: `ADMIN_PASSWORD` ≥16 chars, `SESSION_SECRET` ≥32 chars, and S3 keys must be set, or the app refuses to start.
  - Two cached boto3 clients via `s3.s3_client(public)`: the internal endpoint for server-side calls, and the public endpoint (`S3_PUBLIC_ENDPOINT`) used only to sign presigned URLs the browser will open. Always call it as `s3.s3_client()` (module attribute) so tests can swap it.
  - All user-supplied bucket/key input goes through `safe_bucket` / `safe_key`; S3 errors are mapped to HTTP codes in `s3_failure`. SeaweedFS deletes non-empty buckets, so `delete_bucket` enforces emptiness itself (409).
  - Audit trail is SQLite (`audit` table, WAL) written via `db.audit()`. Single writer → the Helm chart pins the backend to one replica.
  - Thumbnails are generated on demand to WebP via Pillow with pixel/size caps; originals are never modified. Dashboard scans at most 3,000 objects and reports partial results.
- **`backend/tests/test_api.py`** — sets env vars *before* importing `app`, then swaps `s3.s3_client` for a `FakeS3`. Extend `FakeS3` when a new route calls a new boto3 method.
- **`gateway/`** — Go module `github.com/imthi16/storzo/gateway`. `cmd/storzo-gateway` is the S3 proxy that sits in front of SeaweedFS (Compose service `gateway` on `:8333`; storage publishes no port). `internal/verify` verifies scoped credentials (token HMAC, SigV4 via the AWS SDK signer, scope matrix; `Claims.Master` is set only after master SigV4 verification); `internal/proxy` re-signs allowed requests with the master key and, for scoped credentials, forwards only an `x-amz-*` allowlist; `internal/audit` batches events to `POST /api/internal/audit` (HMAC over `<timestamp>.<body>`). Env: `STORAGE_ENDPOINT`, `STORAGE_ACCESS_KEY`, `STORAGE_SECRET_KEY`, `CRED_SIGNING_KEY` (32+), `AUDIT_URL` (all required), optional `GATEWAY_LISTEN`, `GATEWAY_MAX_HASHED_BODY_MB`, `GATEWAY_REVOCATION_POLL_INTERVAL` (default 10s), `GATEWAY_REVOCATION_MAX_STALE` (default 60s; scoped requests fail closed with 503 once the revocation snapshot is older, master keys unaffected). `cmd/storzo-mcp` is a stdio MCP server that is only a thin S3 client; scope is enforced by the gateway. Cross-language fixtures: `internal/verify/testdata/python.json`. Docker image and `go.mod` use Go 1.26.12 (stdlib CVEs in 1.26.11 are fixed there; 1.25 has no fix for earlier stdlib CVEs).
- **Design:** `DESIGN.md` (tokens and rules of the shipped UI, green accent) and `PRODUCT.md` (users, purpose, what the UI must not claim). Change the CSS and DESIGN.md together.
- **`frontend/src/`** — React 19 + Vite + TypeScript console. `main.tsx` mounts `App.tsx` (state, effects, handlers); `pages/` (Login, Overview, Buckets, ActivityList, ActivityEvent, Settings), `components/` (AppDialog, Pager, RefRow, ActivityDetail, TypeDonut, UploadSpark), `api/` (`client.ts` fetch + friendly `ApiError`, `upload.ts` XHR progress), `lib/` (format helpers, hash routes), `types.ts`, `constants.ts`, `style.css` (shared styles), plus `activity.css`, `overview.css` and `a11y.css` (page-scoped overrides imported after `style.css`; prefer a more specific selector there over editing `style.css`). `lib/format.ts` also holds the gateway audit-detail parser (`parseGatewayDetail`, row labels, filter query helpers). The UI routes by `location.hash`, so a plain `#anchor` link changes the page; the skip link focuses `<main>` in script instead. Icons from `lucide-react`. nginx (`frontend/nginx.conf`) serves the build and proxies `/api/` to `BACKEND_UPSTREAM`. E2E specs live in `frontend/e2e` (`npm run e2e`, needs `E2E_ADMIN_PASSWORD`).
- **Deploy**: `compose.yaml` (storage + backend + frontend, volumes `storage-data` and `audit-data`, ports bound to loopback by default); `deploy/helm/storzo` is the chart for backend/frontend only — SeaweedFS itself is installed from its official chart with `deploy/seaweedfs-values-demo.yaml` by `scripts/k8s_demo_install.sh`.
- **`docs/`** — `ARCHITECTURE.md`, `SECURITY_CHECKLIST.md`, `MIGRATION.md`, `FEATURE_MATRIX.md`, `TL_DEMO.md`. README is deliberately conservative about production-readiness claims; keep new docs/claims consistent with that.

## gstack (recommended)

This project uses [gstack](https://github.com/garrytan/gstack) for AI-assisted workflows.
Install it for the best experience:

```bash
git clone --depth 1 https://github.com/garrytan/gstack.git ~/.claude/skills/gstack
cd ~/.claude/skills/gstack && ./setup --team
```

Skills like /qa, /ship, /review, /investigate, and /browse become available after install.
Use /browse for all web browsing (Aside first, the bundled gstack browser as fallback). Use ~/.claude/skills/gstack/... for gstack file paths.
