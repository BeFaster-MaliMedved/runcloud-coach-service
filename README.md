# runcloud-coach-service

The **AI Coach Service** of [RunCloud – AI Running Coach](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure):
AI coach conversations, chat history, workout feedback and structured proposals for training-plan modifications.

> **Status: Milestone 5.** Conversations with an AI running coach that answers from the runner's
> real plan, activities and feedback; structured post-run feedback; natural-language plan changes
> turned into **structured proposals** that the Training Plan Service validates and applies only
> after the user's explicit approval (idempotent, stale-safe). The coach model is a deterministic
> **mock** by default; the OpenAI-compatible adapter was **verified live against Groq**
> (`openai/gpt-oss-120b`, 2026-12-10, opt-in `make test-llm-live`; see the infrastructure docs:
> `docs/integrations/ai-coach-llm.md`).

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
| POST / GET | `/v1/conversations` | Start a conversation / list yours (`page`, `page_size`, `archived`) |
| GET / PATCH / DELETE | `/v1/conversations/{id}` | Read; rename or archive/restore; delete permanently |
| GET | `/v1/conversations/{id}/messages` | History, oldest first (`limit`, `before`) |
| POST | `/v1/conversations/{id}/messages` | Send a message; the answer, context summary and any proposal |
| GET | `/v1/proposals/{id}` | A proposal with its validated before/after preview |
| POST | `/v1/proposals/{id}/accept` | Approve and apply (idempotent) |
| POST | `/v1/proposals/{id}/reject` | Reject (the plan stays unchanged) |
| POST | `/v1/proposals/{id}/revalidate` | Validate again when the Training Plan Service was down |
| POST / GET | `/v1/feedback` | Post-run feedback for one of your activities / list it |
| PATCH / DELETE | `/v1/feedback/{id}` | Edit / delete feedback |

Full reference: `runcloud-infrastructure/docs/api/ai-coach-service.md`; architecture and the
approval workflow: `docs/architecture/ai-coach-service.md` and `plan-change-workflow.md`.

Through the Kong gateway, every path is prefixed with **`/api/coach`**
(e.g. `http://localhost:8000/api/coach/health/ready`).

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
| `coach_db` | `coach_app` | `alembic/` (this repository only) |

The service can only connect to its own database; no other service can connect to it.

## Configuration

Environment variables (or a `.env` file, see [`.env.example`](.env.example)). Missing or invalid
values stop the service at startup with a message naming each variable.

| Variable | Required | Default | Description |
|---|---|---|---|
| `DATABASE_URL` | yes | – | `postgresql+psycopg://coach_app:<password>@<host>:5432/coach_db` |
| `APP_ENV` | no | `local` | `local`, `test`, `dev`, `prod` |
| `LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `DB_CONNECT_TIMEOUT_SECONDS` | no | `3` | Connection timeout used by readiness checks |
| `UVICORN_ROOT_PATH` | no | empty | Read by Uvicorn: the gateway prefix (`/api/coach` in Compose), so `/docs` and OpenAPI links work behind Kong |
| `AUTH_TENANT_ID` | yes | – | Directory (tenant) ID of the Entra External ID tenant (`tid` claim) |
| `AUTH_OIDC_METADATA_URL` | yes | – | Tenant OpenID Connect metadata URL (HTTPS; HTTP only with `APP_ENV=test`) |
| `AUTH_AUDIENCE` | yes | – | Accepted `aud` value(s), comma-separated: the RunCloud API application (client) ID |
| `AUTH_REQUIRED_SCOPES` | no | `RunCloud.Access` | Delegated scope(s) every authenticated request must carry |
| `AUTH_JWKS_CACHE_SECONDS` | no | `3600` | Signing-key cache lifetime |
| `AUTH_HTTP_TIMEOUT_SECONDS` | no | `5` | Timeout for metadata/JWKS requests |
| `RUN_MIGRATIONS` | no | `false` | Container only: run `alembic upgrade head` before starting |
| `USER_SERVICE_URL` / `ACTIVITY_SERVICE_URL` / `TRAINING_SERVICE_URL` | no | `http://<service>:8000` | Context and proposals come from these APIs (the caller's token is relayed) |
| `SERVICE_HTTP_TIMEOUT_SECONDS` | no | `5` | Timeout per downstream call (context retrieval, validation, apply) |
| `INTERNAL_COACH_TOKEN` | for proposals | – | Shared secret (≥ 32 chars) for the Training Plan Service's internal proposal endpoints. **Never commit it** |
| `COACH_LLM_PROVIDER` | no | `mock` | `mock` (deterministic, free) or `openai_compatible` |
| `COACH_LLM_BASE_URL` / `COACH_LLM_MODEL` | no | Groq / `openai/gpt-oss-120b` | OpenAI-compatible endpoint and model |
| `COACH_LLM_API_KEY` | with a real model | – | Your own key, in `.env` only. **Never commit it** |
| `COACH_LLM_TIMEOUT_SECONDS` / `COACH_LLM_MAX_RETRIES` | no | `45` / `1` | Per call; retries of transient errors (bounded) |
| `COACH_LLM_MAX_OUTPUT_TOKENS` / `COACH_LLM_TEMPERATURE` / `COACH_LLM_REASONING_EFFORT` | no | `4000` / `0.3` / `low` | Generation settings |
| `COACH_MAX_MESSAGE_CHARS` | no | `2000` | Longest accepted user message |
| `COACH_HISTORY_MESSAGES` / `COACH_HISTORY_CHARS` | no | `12` / `6000` | Conversation context sent to the model |
| `COACH_UPCOMING_DAYS` / `COACH_RECENT_DAYS` / `COACH_MAX_ACTIVITIES` | no | `21` / `14` / `10` | Context windows (plan window ≤ 62 days) |
| `COACH_MESSAGES_PER_MINUTE` | no | `6` | Per-user rate limit (`429 rate_limited`) |
| `COACH_DAILY_TOKEN_BUDGET` | no | `200000` | Per-user tokens per UTC day (`429 budget_exceeded`; `0` = off) |
| `PROPOSAL_TTL_HOURS` | no | `24` | Proposals expire if not decided in time |

## Development

Requires [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 automatically).

```bash
make install        # uv sync --frozen
make lint           # ruff check + format check
make test           # unit tests; DB tests run when TEST_DATABASE_URL is set
make run            # uvicorn with reload on http://localhost:8104 (needs DATABASE_URL)
make migrate        # alembic upgrade head
make docker-build   # build the image
```

To run the database tests locally, start the stack with `make up-dev` in
`runcloud-infrastructure` (this exposes PostgreSQL on `127.0.0.1:5432`), then:

```bash
TEST_DATABASE_URL=postgresql+psycopg://coach_app:<password from infrastructure .env>@localhost:5432/coach_db make test
```

The database tests downgrade and re-apply migrations, so use a development database only.

New migration: `uv run alembic revision -m "describe change"`.

## Running the whole stack

Use [runcloud-infrastructure](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure),
which builds this repository from the sibling directory `../runcloud-coach-service`.

## CI

`.github/workflows/ci.yml` runs on pull requests and on pushes to `main`/`develop`:
Ruff lint and format check, pytest with a PostgreSQL service container, and a Docker build.
