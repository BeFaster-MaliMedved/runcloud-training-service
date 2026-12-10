# runcloud-training-service

The **Training Plan Service** of [RunCloud – AI Running Coach](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure):
Race goals, AI-generated training plans, workout calendar, plan versions (event sourcing and CQRS) and validation of proposed changes.

> **Status: Milestone 4 (training plans).** Race goals, asynchronous AI plan generation (mock and
> OpenAI-compatible providers), validation, draft preview and acceptance, an event-sourced plan
> with CQRS projections, calendar, workout editing, version history and restore, and matching of
> completed activities from Kafka. Real LLM: verified live against Groq on 2026-12-10, see
> [docs/integrations/llm-provider.md](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure/blob/main/docs/integrations/llm-provider.md).
>
> **Milestone 5:** this service is the sole authority for AI Coach plan changes. Internal, versioned
> endpoints validate and apply structured proposals (idempotent per proposal id, stale-safe on
> `base_version`); an applied proposal is one `plan.proposal_applied` event and one plan version,
> undoable with restore. See [plan-change-workflow.md](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure/blob/main/docs/architecture/plan-change-workflow.md).

Design: [training-plan-service.md](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure/blob/main/docs/architecture/training-plan-service.md) ·
[event-sourcing-cqrs.md](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure/blob/main/docs/architecture/event-sourcing-cqrs.md) ·
API: [training-plan-service.md](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure/blob/main/docs/api/training-plan-service.md) ·
Events: [training-plan-events.md](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure/blob/main/docs/events/training-plan-events.md)

## Tech

Python 3.12 · FastAPI · Uvicorn · Pydantic v2 · SQLAlchemy 2 · Alembic · psycopg 3 · httpx · confluent-kafka · pytest · Ruff · uv

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Service identification |
| GET | `/health/live` | Liveness: process is running (no dependency checks) |
| GET | `/health/ready` | Readiness: `200` if PostgreSQL is reachable, otherwise `503` |
| GET | `/docs` | OpenAPI UI (`/openapi.json` for the schema) |
| GET | `/v1/auth/whoami` | The caller's identity as verified by this service |
| GET, POST | `/v1/races` | Race goals (one active goal per user; `replace_active` to switch) |
| GET | `/v1/races/active`, `/v1/races/{id}` | Active / one race goal |
| PATCH | `/v1/races/{id}` | Change the active goal (earlier drafts become stale) |
| POST | `/v1/plans/generate` | Start generation: `202` with a job (`Idempotency-Key` supported) |
| GET, DELETE | `/v1/plans/jobs`, `/v1/plans/jobs/{id}` | Job status / cancel |
| GET, DELETE | `/v1/plans/drafts`, `/v1/plans/drafts/{id}` | Preview / discard a draft |
| POST | `/v1/plans/drafts/{id}/accept` | Accept a draft (atomic, idempotent; `replace_active_plan` to replace) |
| GET | `/v1/plans`, `/v1/plans/active`, `/v1/plans/{id}` | Plans (active and history) |
| GET | `/v1/plans/{id}/calendar?from=&to=` | Workouts in a range (≤ 62 days) with week totals |
| GET, PATCH, DELETE | `/v1/plans/{id}/workouts/{workout_id}` | Read / edit / remove a future workout |
| POST | `/v1/plans/{id}/workouts` | Add a workout |
| POST | `/v1/plans/{id}/workouts/{workout_id}/complete` | Manual completion |
| POST | `/v1/plans/{id}/archive` | End the plan |
| GET | `/v1/plans/{id}/versions`, `/versions/{v}`, `/compare?from=&to=` | History and comparison |
| POST | `/v1/plans/{id}/restore` | Restore an earlier version's future schedule as a new version |
| GET | `/v1/matches?status=` | Matching state of activities (suggestions to review) |
| POST | `/v1/matches/{activity_id}/confirm`, `/reject` | Decide a suggested match / undo a wrong one |
| POST | `/internal/v1/proposals/validate` | **Internal (AI Coach only).** Validate a structured proposal; before/after preview, errors, warnings |
| POST | `/internal/v1/proposals/apply` | **Internal.** Apply an approved proposal (idempotent per `proposal_id`; `409 stale_proposal`) |
| GET | `/internal/v1/proposals/{proposal_id}` | **Internal.** Was this proposal applied, and as which version? |

Internal endpoints need both the user's token (relayed by the coach) and the `X-Internal-Token`
shared secret; they answer `503 not_configured` when `INTERNAL_COACH_TOKEN` is unset, and the
gateway does not route `/api/*/internal` from outside.

Every endpoint except `/`, `/health/*` and the docs needs a token. Commands that change a plan take
`expected_version` (optimistic concurrency; `409 version_conflict` if the plan changed) and accept
`?dry_run=true` to return the validation result without saving.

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

| Table | Purpose |
|---|---|
| `race_goals` | Race goals (partial unique index: one active per user) |
| `generation_jobs`, `plan_drafts` | Asynchronous generation (leases, attempts, input snapshot) and drafts |
| `plan_events` | **Event store** – append-only (a trigger rejects `UPDATE`/`DELETE`), unique `(plan, version)` |
| `plan_view`, `workout_view`, `plan_version_view` | CQRS projections, written in the same transaction as the events |
| `outbox_events` | Transactional outbox → Kafka |
| `activity_facts`, `activity_matches`, `match_decisions` | Activities from Kafka and matching decisions |
| `processed_messages`, `failed_messages` | Consumer idempotency and messages that could not be processed |

Projections can always be rebuilt from the event store: `make rebuild-projections`
(`make verify-projections` compares them with a fresh replay).

## Worker

`python -m app.worker` (`make worker`; the `training-worker` container in Compose) runs the
generation jobs, consumes `runcloud.activities` (activity matching) and publishes the outbox to
`runcloud.training-plans` and `runcloud.workouts`. Health check: `python -m app.worker --healthcheck`.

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
| `USER_SERVICE_URL`, `ACTIVITY_SERVICE_URL` | no | Compose names | Other services; called with the caller's own token |
| `KAFKA_BOOTSTRAP_SERVERS` | worker | `localhost:9094` | Kafka brokers |
| `LLM_PROVIDER` | no | `mock` | `mock` (deterministic, free) or `openai_compatible` |
| `LLM_BASE_URL`, `LLM_MODEL` | no | Groq, `openai/gpt-oss-120b` | OpenAI-compatible endpoint and model |
| `LLM_API_KEY` | with a real provider | – | **Never commit it** |
| `LLM_TIMEOUT_SECONDS`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_REASONING_EFFORT`, `LLM_MAX_CONCURRENT` | no | `120`, `12000`, `low`, `2` | Provider call limits |
| `GENERATION_*`, `DRAFT_MAX_AGE_HOURS`, `MAX_PLAN_WEEKS` | no | see `app/core/config.py` | Attempts, repairs, rate limits, leases |
| `MAX_WEEKLY_INCREASE_PCT`, `MAX_WEEKLY_INCREASE_KM`, `MAX_LONG_RUN_STEP_KM` | no | `15`, `6`, `3.5` | Plan safety rules |
| `INTERNAL_COACH_TOKEN` | for the AI Coach | – | Shared secret (≥ 32 chars) the AI Coach Service sends as `X-Internal-Token`. **Never commit it** |
| `RUN_MIGRATIONS` | no | `false` | Container only: run `alembic upgrade head` before starting |

## Development

Requires [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 automatically).

```bash
make install        # uv sync --frozen
make lint           # ruff check + format check
make test           # unit tests; DB tests run when TEST_DATABASE_URL is set
make run            # uvicorn with reload on http://localhost:8103 (needs DATABASE_URL)
make worker         # background worker (needs Kafka for publishing/consuming)
make rebuild-projections / make verify-projections
make test-llm-live  # OPT-IN, costs tokens: RUNCLOUD_LLM_LIVE_TESTS=1 LLM_API_KEY=... (never in CI)
make migrate        # alembic upgrade head
make docker-build   # build the image
```

To run the database tests locally, start the stack with `make up-dev` in
`runcloud-infrastructure` (this exposes PostgreSQL on `127.0.0.1:5432`), then:

```bash
TEST_DATABASE_URL=postgresql+psycopg://training_app:<password from infrastructure .env>@localhost:5432/training_db make test
```

The database tests downgrade and re-apply migrations and truncate the tables, so use a development
database only. Routine tests use the mock provider and fakes for Kafka; they make no LLM calls.

New migration: `uv run alembic revision -m "describe change"`.

## Running the whole stack

Use [runcloud-infrastructure](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure),
which builds this repository from the sibling directory `../runcloud-training-service`.

## CI

`.github/workflows/ci.yml` runs on pull requests and on pushes to `main`/`develop`:
Ruff lint and format check, pytest with a PostgreSQL service container, and a Docker build.
