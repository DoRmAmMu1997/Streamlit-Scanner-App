# LLD — Deployment runtime (`Dockerfile`, `docker-compose.yml`, `.dockerignore`)

| | |
|---|---|
| **Component** | Production container image + local production Docker Compose stack + Render managed Blueprint + CI image/stack gates (DEPLOY-001, DEPLOY-002, DEPLOY-003, DEPLOY-003B) |
| **Source** | [`Dockerfile`](../../../Dockerfile), [`docker-compose.yml`](../../../docker-compose.yml), [`render.yaml`](../../../render.yaml), [`.dockerignore`](../../../.dockerignore), [`.env.example`](../../../.env.example), [`.github/workflows/quality-and-security.yml`](../../../.github/workflows/quality-and-security.yml) (`docker-build` job) |
| **Layer** | Deployment / packaging (no app logic — scanner behavior, schema, auth, and the daily job stay in the app layers) |
| **Status** | Stable (DEPLOY-001 image, DEPLOY-002 local production Compose stack, DEPLOY-003 Render Blueprint, DEPLOY-003B daily-scan config guard) |
| **Related** | [HLD](../high-level-design.md) · [operations.md](../../operations.md) · [configuration.md](configuration.md) · [authentication.md](authentication.md) · [storage-persistence.md](storage-persistence.md) |

## 1. Purpose & responsibilities

Make the app repeatable to package and run. The Docker image owns Python
dependency installation, Streamlit startup, the exposed port, container health,
non-root execution, and a clean build context. The Compose stack owns the local
production topology: one app container, one private Postgres container, persistent
volumes, and a root `.env` file for operator-supplied settings.

This layer deliberately does **not** change scanner logic, database schema,
authentication behavior, or the daily-job command. It only provides a predictable
runtime around those existing contracts.

## 2. Position in the system

```mermaid
flowchart LR
    Operator["Operator"] --> Compose["docker compose up --build"]
    Compose --> UI["scanner-ui"]
    Compose --> PG["postgres"]
    UI --> Streamlit["streamlit run app.py"]
    Streamlit --> App["app.main"]
    App --> Data[("scanner-data:/data")]
    App --> DB["scanner-ui -> postgres"]
    PG --> PGData[("postgres-data:/var/lib/postgresql")]
    App --> Secrets["read-only /app/.streamlit/secrets.toml"]
```

`scanner-ui -> postgres` is private to the Compose network. The Postgres service
has no host port, so a normal local production run opens only the Streamlit UI
port on the developer machine.

## 3. Public interface

| Surface | Contract |
|---|---|
| **Image build** | `docker build -t streamlit-scanner-app .` from the repo root. |
| **Compose startup** | `cp .env.example .env`, `cp .streamlit/secrets.example.toml .streamlit/secrets.toml`, then `docker compose up --build`. |
| **Services** | Exactly two long-lived services: `scanner-ui` and `postgres`. The optional daily job is a one-off `docker compose run`, not a daemon service. |
| **HTTP** | Streamlit listens on `0.0.0.0:8501`; Compose publishes `${SCANNER_UI_PORT:-8501}:8501`; the image declares `EXPOSE 8501`. |
| **Health** | Docker `HEALTHCHECK` probes `http://127.0.0.1:8501/_stcore/health`; Compose waits for `postgres` with `pg_isready` before starting `scanner-ui`. |
| **Runtime data** | `scanner-data` mounts at `/data`; `DATA_DIR=/data`. |
| **Database** | `postgres:19-bookworm` stores data in `postgres-data` (mounted at `/var/lib/postgresql`; 18+ images keep the cluster in `<major>/docker` beneath it, `19/docker` here); `DATABASE_URL=postgresql+psycopg://...@postgres:5432/...`. |
| **Secrets/config** | Root `.env` feeds non-secret and secret env values to Compose; `.streamlit/secrets.toml` is mounted read-only for Google OIDC. |
| **Daily scan job** | `docker compose run --rm scanner-ui python -m backend.jobs.run_daily_scan --config config/daily_scans.yaml`. |
| **IPO filing inventory** | `docker compose run --rm scanner-ui python -m backend.jobs.scan_ipo_filings`; the image contains the CLI, but Compose and Render do not schedule it. |

## 4. Key design decisions & trade-offs

| Decision | Rationale | Alternative rejected |
|---|---|---|
| **`python:3.15-slim-bookworm` base** | 3.15 is the deployment target and the newest CI leg (CI tests 3.13–3.15; a policy test keeps the base image inside the matrix); slim Debian keeps the runtime small and boring. | Full `python` image (bloat) / Alpine (musl wheel friction). |
| **Install `requirements.txt` constrained by `constraints.txt`, before `COPY . .`** | Runtime-only deps (no dev/optional accelerators); copying deps first lets Docker cache the install layer across source edits. | Install everything / copy source first — slower rebuilds, larger image. |
| **`streamlit run app.py`, not `python app.py`** | The plain-Python entrypoint does local prefetch-then-launch-browser; a container should become a web server immediately. | `python app.py` — would try to open a browser and run the prefetch wrapper at boot. |
| **Production + auth-required defaults** | A deployed image and Compose stack fail closed until real prod env + OIDC secrets are present. | Permissive defaults — an exposed container would run unauthenticated. |
| **Non-root `appuser`** | Least privilege; mutable state is confined to `/data` and the user's home cache. | Run as root — unnecessary privilege in a long-lived container. |
| **Compose has `scanner-ui` + `postgres` only** | The acceptance scope is app + database. Daily scan and IPO filing commands can run on demand against the same image, volumes, and database with `docker compose run`. | Add daemon job services now — more moving parts before each scheduling contract is designed. |
| **Postgres has no host port** | Only the app needs database access in normal local production mode; no host `5432` reduces accidental exposure. | Publish `5432:5432` by default — convenient but broader than the app needs. |
| **Separate `scanner-data` and `postgres-data` volumes** | Candle/cache resets should not wipe scan history, and DB resets should not require deleting app caches. | One shared volume — harder to reason about backups and resets. |
| **Secrets mounted, not baked** | `.streamlit/secrets.toml` contains Google OIDC credentials and belongs outside Docker layers and build context. | `COPY` secrets into the image — leaks through image history and registries. |
| **CI image + Compose smoke** | Local machines may lack Docker; CI proves both the image and the Compose stack start on every PR. | Trust docs/tests only — broken Compose could ship unnoticed. |
| **Render Blueprint reuses the image; disk on web only, cron ephemeral (DEPLOY-003 / DEPLOY-003B)** | A Render persistent disk is **single-attach**, and the only state both processes must share is scan history — which already lives in the managed Postgres. So the disk (candle cache) attaches to the web service, and the cron runs ephemerally, re-fetching candles and writing results to the shared database. DEPLOY-003B keeps the cron deployable by committing `config/daily_scans.yaml`, the deterministic default schedule with AI-heavy jobs disabled. | Give the cron its own disk (a second copy of the cache, still cold daily) / put the cache in object storage (more infra for a first deploy). |
| **Normalize the auto-wired DATABASE_URL (DEPLOY-003)** | Render's `fromDatabase` emits a bare `postgresql://` URL, which SQLAlchemy before 2.1 mapped to the absent psycopg2 driver (and the short `postgres://` form is never accepted). `settings._normalize_database_url` rewrites both to the pinned `postgresql+psycopg://`, so the Blueprint self-wires, survives DB password rotation, and does not depend on SQLAlchemy's default driver. | Hand-paste `postgresql+psycopg://…` in the dashboard — fragile, breaks on rotation. |

## 5. Failure modes / degradation

- **Missing production settings**: `app.main()` renders a runtime configuration
  error before scanner controls appear (fail closed).
- **Missing OIDC secrets in production**: Streamlit auth fails closed; the
  secrets file must be mounted or injected by the platform.
- **Unmounted `/data` outside Compose**: the image still starts, but generated
  candles/cache and the SQLite fallback are ephemeral. Compose prevents this by
  mounting `scanner-data` at `/data`.
- **Postgres not ready**: Compose uses `depends_on.condition=service_healthy`
  so `scanner-ui` starts only after `pg_isready` succeeds. App startup still owns
  migrations and database errors.
- **Bad root `.env` interpolation**: `docker compose config` fails before
  containers start.
- **Dockerfile / Compose drift**: the CI `docker-build` job fails the PR rather
  than shipping an unbuildable image or a broken local production stack.

## 6. Configuration & dependencies

- **Image-set environment** (overridable at runtime): `APP_ENV=production`,
  `AUTH_REQUIRED=true`, `DATA_DIR=/data`, `STREAMLIT_SERVER_ADDRESS=0.0.0.0`,
  `STREAMLIT_SERVER_PORT=8501`, `STREAMLIT_SERVER_HEADLESS=true`,
  `STREAMLIT_BROWSER_GATHER_USAGE_STATS=false`, plus `PYTHONDONTWRITEBYTECODE` /
  `PYTHONUNBUFFERED` / `PIP_NO_CACHE_DIR`.
- **Compose-set environment**: `DATABASE_URL` is constructed from
  `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_DB`; Dhan credentials,
  allow/admin emails, logging, and optional AI/search knobs come from root
  `.env`.
- **Runtime-injected** (not baked in): `DHAN_CLIENT_ID` / `DHAN_ACCESS_TOKEN`,
  `ALLOWED_EMAILS` / `ADMIN_EMAILS`, optional `SERPAPI_API_KEY` / Claude
  settings, and the mounted `secrets.toml`.
- **Python deps**: only `requirements.txt` + `constraints.txt`. Dev tools and
  optional `TA-Lib`/`pandas_ta` accelerators are intentionally excluded (the app
  falls back to pure-pandas indicators).
- **Build context (`.dockerignore`)**: excludes local secrets (`.env`,
  `Dependencies/.env`, `.streamlit/secrets.toml`), generated Dhan instrument
  CSVs, `data/cache/`, generated universe files, SQLite databases + WAL/SHM,
  `.git`, and coverage/test caches. The curated, tracked Hemant universe CSVs
  are explicitly **kept** in the context because they are source data the app
  needs at runtime.

## 7. Testing

- [`tests/test_docker_artifacts.py`](../../../tests/test_docker_artifacts.py)
  asserts the Dockerfile contract, Compose service/volume contract,
  `.dockerignore` exclusions, `.env.example` values, README/operations examples,
  and the HLD/LLD links — string-level contract checks that need no Docker
  daemon.
- [`tests/test_render_artifacts.py`](../../../tests/test_render_artifacts.py)
  parses `render.yaml` and asserts the Blueprint contract: web + cron + managed
  database, the `$PORT`-aware web command, the configurable disk path, the
  `fromDatabase` `DATABASE_URL` wiring, the universe-refresh cron command, every
  `--config` path existing in the repo image, and — critically — that every
  secret env var is `sync: false` with no committed value.
  [`tests/test_settings.py`](../../../tests/test_settings.py) covers the
  `DATABASE_URL` driver normalization.
- [`tests/test_supply_chain_policy.py`](../../../tests/test_supply_chain_policy.py)
  asserts the CI workflow includes the Docker build, Compose config, Compose
  smoke, cleanup commands, and `contents: read` permission.
- The standard quality workflow still runs pytest/compileall/Ruff/mypy/Bandit/
  pre-commit/`pip_audit`.
- CI adds `docker build --tag streamlit-scanner-app:ci .`,
  `docker compose config`, `docker compose up --build --wait --wait-timeout 180`,
  and `docker compose down --volumes --remove-orphans` so real image and stack
  assembly are verified where local machines may lack Docker.

## 8. Extension points

- **Add a scheduled `scanner-job` service** only after the scheduler contract is
  designed. For now, the documented one-off command keeps the stack simple:
  `docker compose run --rm scanner-ui python -m backend.jobs.run_daily_scan`.
- **Schedule IPO filing inventory** only through an explicit future orchestration
  decision. IPO-002 provides a scheduler-compatible command, but does not add a
  Render cron, Compose daemon, or cadence/overlap policy beyond the CLI's own
  watermark window.
- **Slim the image** further by adding `tests/`, `docs/`, `.github/` to
  `.dockerignore` (deferred — marginal while the image is small).
- **Pin the base by digest** (`python:3.15-slim-bookworm@sha256:...`) for fully
  reproducible builds.
- **Add system libraries** only if a future runtime dep needs them (insert an
  `apt-get install ... && rm -rf /var/lib/apt/lists/*` layer before the pip
  install); today's pinned deps install from wheels with no apt packages.

## 9. Render managed deployment (DEPLOY-003)

[`render.yaml`](../../../render.yaml) is a Render **Blueprint** that provisions
the production stack from one file, reusing this same `Dockerfile` (so Render
runs the exact image as Compose). It changes only orchestration.

```mermaid
flowchart LR
    Blueprint["render.yaml"] --> Web["scanner-web (web)"]
    Blueprint --> Cron["scanner-daily-scan (cron)"]
    Blueprint --> PG[("scanner-db: managed Postgres")]
    Web -->|disk| Disk[("scanner-data: /data candle cache")]
    Web -->|DATABASE_URL fromDatabase| PG
    Cron -->|DATABASE_URL fromDatabase| PG
    Cron -.->|ephemeral FS, re-fetch candles| Dhan["DhanHQ"]
```

| Surface | Contract |
|---|---|
| **Web service** | `runtime: docker` from `./Dockerfile`; `dockerCommand` overrides the image CMD to bind `$PORT` (`streamlit run app.py --server.port=$PORT …`) and passes Render's Docker secret file through `--secrets.files=/etc/secrets/streamlit-secrets.toml`; `healthCheckPath: /_stcore/health`. |
| **Persistent disk** | `scanner-data` mounts at `/data`; `DATA_DIR=/data` (the two must match; change together — this is the configurable disk path). Single-attach, so it is on the web service only. |
| **Managed database** | `scanner-db` Postgres; `DATABASE_URL` is auto-wired via `fromDatabase … connectionString` and normalized to `postgresql+psycopg://` at startup. `ipAllowList: []` closes public database ingress because web/cron use the internal Render connection string. |
| **Cron job** | `type: cron` on a UTC `schedule`; ephemeral (no disk); `dockerCommand` refreshes universe CSVs, then runs `python -m backend.jobs.run_daily_scan --config config/daily_scans.yaml`. That file is committed as the Render/default schedule, contains no secrets, enables deterministic jobs, and leaves AI-heavy jobs disabled by default. |
| **Secrets** | `DHAN_*`, `ALLOWED_EMAILS`/`ADMIN_EMAILS`, `SERPAPI_API_KEY` are `sync: false` (dashboard-provided). Google OIDC secrets are a Render Secret File named `streamlit-secrets.toml`, exposed to Docker at `/etc/secrets/streamlit-secrets.toml`; `redirect_uri` is the service's `…onrender.com/oauth2callback` URL. |

**Shared-vs-per-service state.** Scan history (the only must-share state) lives
in the managed Postgres, read/written by both services. The candle cache and
universe CSVs are per-service: persistent on the web disk, ephemeral on the cron
(rebuilt each run). Fundamentals caches are web-only.

The operator runbook (first deploy, secret file, seeding universes) is in
[operations.md → "Deploying to Render"](../../operations.md#deploying-to-render-managed).

## Application storage smoke in the final image

The quality workflow provisions a PostgreSQL service matching the Compose image for each Python matrix
worker and requires the PostgreSQL fixture lane. The Docker job still verifies
image build and Compose health, then runs:

```text
docker compose run --rm -T --no-deps -e SCANNER_TEST_POSTGRES_ADMIN_URL -e DATABASE_URL=sqlite:// -e ALERT_ENABLED=false scanner-ui python -m backend.storage.verification_smoke
```

`SCANNER_TEST_POSTGRES_ADMIN_URL` must already be loaded from a protected
**test-server** environment; CI supplies only its disposable Compose template
credentials. Do not point it at a production server. The helper provisions
unique databases, leaving the configured application database untouched. No
market data, AI provider or alert delivery is invoked. The image needs only
runtime dependencies; it does not install pytest/dev tools for the smoke.

Beginner note: Streamlit's healthy HTTP endpoint proves that its web process is
alive, not that migrations or repository writes work. This command upgrades
seeded historical data, compares migration/ORM schemas and exercises repository
transactions, uniqueness and database cascade inside the actual image. It also
reads packaged curated universe CSVs with an empty relocated DATA_DIR, protecting
the separation of immutable PR116 source lists from generated universe files.
The launcher starts a fresh Python child with DATA_DIR set before imports so
module-level path constants cannot keep the parent's original /data value.
The private directory is removed after the child exits. The PostgreSQL contexts
remove their databases on ordinary success or exception; CI's always-run Compose
teardown removes the entire server/volumes even if a process is forcibly killed.

A zero exit prints a JSON proof receipt. Any missing opt-in, source packaging
failure, migration error, schema drift or repository violation fails the step.
Database URLs/driver exception text are not printed. Local machines without
Docker or an explicitly configured disposable PostgreSQL server cannot claim
these lanes passed; hosted CI evidence is required before release.
