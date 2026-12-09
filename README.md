# runcloud-training-service

The **Training Plan Service** of [RunCloud – AI Running Coach](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure):
Race goals, AI-generated training plans, workout calendar, plan versions (event sourcing and CQRS) and validation of proposed changes.

> **Status: Milestone 2 (authentication).** The service starts, exposes health and OpenAPI endpoints,
> and owns its own database schema. Business functionality arrives in later milestones.

## Tech

Python 3.12 · FastAPI · Uvicorn · Pydantic v2 · SQLAlchemy 2 · Alembic · psycopg 3 · pytest · httpx2 · Ruff · uv

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Service identification |
| GET | `/health/live` | Liveness: process is running (no dependency checks) |
| GET | `/health/ready` | Readiness: `200` if PostgreSQL is reachable, otherwise `503` |
| GET | `/docs` | OpenAPI UI (`/openapi.json` for the schema) |
| GET | `/v1/auth/whoami` | **Authenticated.** The caller's identity as verified by this service |

Through the Kong gateway, every path is prefixed with **`/api/training`**
(e.g. `http://localhost:8000/api/training/health/ready`).

Errors use one JSON shape: `{"error": {"code", "message", "request_id", "details"?}}`.
Every response carries an `X-Request-ID` header (taken from the request if present).

## Authentication

Every endpoint except `/`, `/health/*` and the OpenAPI docs requires an access token issued by
Microsoft Entra External ID (`Authorization: Bearer <token>`). Tokens are validated in this
service with the shared `runcloud_auth` package: RS256 signature against the tenant's JWKS
(cached, key rotation handled), issuer from the tenant's OpenID Connect metadata, audience,
expiry/not-before, tenant (`tid`) and the `RunCloud.Access` delegated scope. The caller's
identity is `tid` + `oid` from the verified token, never from request bodies or headers.

| Status | Meaning |
|---|---|
| `401` | Missing, malformed, expired or otherwise invalid token (`WWW-Authenticate: Bearer error="invalid_token"`) |
| `403` | Valid token without the required scope (`error="insufficient_scope"`) |
| `503` | Signing keys unavailable (identity provider unreachable and no cached keys) |

`runcloud_auth/` is a **synchronized copy**: edit it only in
`runcloud-infrastructure/auth` and run `scripts/sync-auth.sh` there. Tests use a test-only
identity provider (`runcloud_auth.testing`) with in-memory keys; no Microsoft account is needed.

## Database

| Database | Role | Migrations |
|---|---|---|
| `training_db` | `training_app` | `alembic/` (this repository only) |

The service can only connect to its own database; no other service can connect to it.

## Configuration

Environment variables (or a `.env` file, see [`.env.example`](.env.example)). Missing or invalid
values stop the service at startup with a message naming each variable.

| Variable | Required | Default | Description |
|---|---|---|---|
| `DATABASE_URL` | yes | – | `postgresql+psycopg://training_app:<password>@<host>:5432/training_db` |
| `APP_ENV` | no | `local` | `local`, `test`, `dev`, `prod` |
| `LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `DB_CONNECT_TIMEOUT_SECONDS` | no | `3` | Connection timeout used by readiness checks |
| `UVICORN_ROOT_PATH` | no | empty | Read by Uvicorn: the gateway prefix (`/api/training` in Compose), so `/docs` and OpenAPI links work behind Kong |
| `AUTH_TENANT_ID` | yes | – | Directory (tenant) ID of the Entra External ID tenant (`tid` claim) |
| `AUTH_OIDC_METADATA_URL` | yes | – | Tenant OpenID Connect metadata URL (HTTPS; HTTP only with `APP_ENV=test`) |
| `AUTH_AUDIENCE` | yes | – | Accepted `aud` value(s), comma-separated: the RunCloud API application (client) ID |
| `AUTH_REQUIRED_SCOPES` | no | `RunCloud.Access` | Delegated scope(s) every authenticated request must carry |
| `AUTH_JWKS_CACHE_SECONDS` | no | `3600` | Signing-key cache lifetime |
| `AUTH_HTTP_TIMEOUT_SECONDS` | no | `5` | Timeout for metadata/JWKS requests |
| `RUN_MIGRATIONS` | no | `false` | Container only: run `alembic upgrade head` before starting |

## Development

Requires [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 automatically).

```bash
make install        # uv sync --frozen
make lint           # ruff check + format check
make test           # unit tests; DB tests run when TEST_DATABASE_URL is set
make run            # uvicorn with reload on http://localhost:8103 (needs DATABASE_URL)
make migrate        # alembic upgrade head
make docker-build   # build the image
```

To run the database tests locally, start the stack with `make up-dev` in
`runcloud-infrastructure` (this exposes PostgreSQL on `127.0.0.1:5432`), then:

```bash
TEST_DATABASE_URL=postgresql+psycopg://training_app:<password from infrastructure .env>@localhost:5432/training_db make test
```

The database tests downgrade and re-apply migrations, so use a development database only.

New migration: `uv run alembic revision -m "describe change"`.

## Running the whole stack

Use [runcloud-infrastructure](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure),
which builds this repository from the sibling directory `../runcloud-training-service`.

## CI

`.github/workflows/ci.yml` runs on pull requests and on pushes to `main`/`develop`:
Ruff lint and format check, pytest with a PostgreSQL service container, and a Docker build.
