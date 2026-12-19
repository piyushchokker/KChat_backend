# KChat Backend

**FastAPI for authenticated chat, streamed answers, university document retrieval, semantic caching, and document ingestion.**

[Frontend guide](../../frontend/KChat/README.md) · [Environment template](.env.example) · [Dockerfile](Dockerfile)

## The stack

```mermaid
flowchart LR
  Browser --> Next[Next.js /api]
  Next --> API[FastAPI]
  API --> DB[Supabase Auth, DB, Storage]
  API --> Redis[Redis sessions and queues]
  API --> Qdrant[Qdrant vectors and cache]
  API --> AI[OpenAI and Jev]
```

| Service | Role |
| --- | --- |
| Supabase | Login, application tables, documents, editable agent prompts |
| Redis | Session ownership and history, rate limits, JWKS cache, worker queues |
| Qdrant | University document vectors and semantic answer cache |
| OpenAI | Embeddings and streamed answer generation |
| Jev via OpenRouter | Retrieval routing and cache admission decisions |
| Voyage / Unstructured | Optional reranking and extraction for supported scanned files |

## Run locally on Windows

Use Python **3.13** (the version in the Docker image). Open PowerShell in `backend/KChat_backend`:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Configure `.env` using the table below. Start or provide hosted Supabase, Redis, and Qdrant services. Then run:

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

In another terminal:

```powershell
curl.exe http://127.0.0.1:8000/health/live
curl.exe http://127.0.0.1:8000/health/ready
```

`/health/live` confirms the process is serving. `/health/ready` reports dependency health and returns 503 when a configured check is degraded. Development API docs are at `http://127.0.0.1:8000/docs`.

### Environment checklist

Start from [`.env.example`](.env.example). Keep the completed `.env` local.

| Variable | Value |
| --- | --- |
| `APP_ENV` | `development` locally; `production` when deployed |
| `SUPABASE_URL` | Supabase project URL, for example `https://<project>.supabase.co` |
| `SUPABASE_KEY` | **Server-only** service role or secret key |
| `SUPABASE_ANON_KEY` | Supabase publishable/anon key for auth fallback |
| `SUPABASE_DB_URL` | PostgreSQL connection URI if startup migrations are enabled |
| `DATABASE_PROVIDER` | `supabase` for the standard setup; `auto` also detects Supabase |
| `OPENAI_API_KEY` | Key for embeddings and generated answers |
| `QDRANT_URL`, `QDRANT_API_KEY` | Qdrant endpoint and key if required |
| `REDIS_URL` | Redis connection URL; required for production sessions and workers |
| `OPENROUTER_API_KEY` | Jev key with the default `JEV_PROVIDER=openrouter` |
| `CORS_ORIGINS` | Comma-separated browser origins if browsers call FastAPI across origins |

The template names the Qdrant collections `university_documents` and `semantic_cache`. The default `text-embedding-3-large` model uses `EMBEDDING_VECTOR_SIZE=3072`. `VOYAGE_API_KEY` and `UNSTRUCTURED_API_KEY` enable optional integrations.

For direct TypeSafe access, set `JEV_PROVIDER=typesafe`, `TYPESAFE_API_KEY`, and `JEV_MODEL=jev-latest`. With OpenRouter, use `JEV_MODEL=~typesafe/jev-latest`. `JEV_CONFIDENCE_THRESHOLD` governs both Jev routing and cache admission. Provider keys belong on the backend only.

### Database startup

With `AUTO_INITIALIZE_DATASTORES=true` and `AUTO_MIGRATE_SUPABASE=true`, startup uses `SUPABASE_DB_URL`. On a **new** database it applies the core schema and Supabase migrations and records checksums in `kchat_internal.schema_migrations`. It also checks Redis and creates missing Qdrant collections and indexes.

**Existing KChat databases are left untouched by this startup migration runner.** Apply later SQL files from [`migrations/supabase`](migrations/supabase) to an existing project deliberately, in filename order. Keep applied migration files immutable and add a new file for schema changes. Use `AUTO_MIGRATE_SUPABASE=false` only if the schema is already installed and managed separately.

`SUPABASE_DB_URL` needs the real database password, not Supabase's `[YOUR-PASSWORD]` placeholder. Use the exact pooler username shown by Supabase. URL-encode special password characters when constructing a URI yourself. A `password authentication failed` startup error means these connection settings need correction.

For regular PostgreSQL, use `DATABASE_PROVIDER=postgres` and `POSTGRES_ADMIN_URL` for a maintenance database with `CREATEDB` permission. Startup creates `DATABASE_NAME` (default `kchat`) using [`migrations/core`](migrations/core). Supabase Auth and Storage credentials are still needed.

## Start the frontend

Follow the [frontend guide](../../frontend/KChat/README.md) in a second terminal and set `PYTHON_BACKEND_URL=http://localhost:8000`. Browser requests use the frontend's own `/api` routes, which forward authenticated chat, session, and document calls here. Do not add `/api` to `PYTHON_BACKEND_URL`.

## Chat and cache flow

1. `POST /session` issues a backend-owned session ID and stores ownership in Redis.
2. `POST /chat` verifies the Supabase bearer token, active application role, rate limit, and session owner.
3. Safe generic questions check the user-scoped semantic cache. Repeated exact hits can use a short in-process cache; other lookups use an embedding and Qdrant.
4. On a miss, Jev chooses document retrieval or a general answer. OpenAI tool routing is the fallback when Jev cannot make a confident route choice.
5. OpenAI tokens stream as server-sent events. A Redis worker runs the **Cache Admission Agent** before storing eligible generic answers.

University-specific and context-dependent questions bypass the generic cache. Cache admission fails closed when Jev is unavailable or uncertain. Admins can edit `query_router` and `cache_admission` prompts at the frontend's `/admin/agent-prompts` page. A prompt edit changes the cache revision, so older entries miss safely.

## Documents and workers

| Endpoint | Purpose |
| --- | --- |
| `POST /api/documents/upload` | Upload and queue ingestion |
| `GET /api/documents/upload` | List documents |
| `GET/PATCH/DELETE /api/documents/{id}` | Read, edit, or delete a document |
| `GET /api/documents/download` | Authorize a signed download |
| `GET /api/documents/metadata-options` | Read upload metadata choices |
| `GET/PUT /api/admin/metadata-options` | Manage the metadata catalog |
| `GET /api/admin/agent-prompts`, `PUT /api/admin/agent-prompts/{id}` | Manage prompts |

The Redis worker extracts PDF, DOCX, PPTX, XLSX, text, CSV, JSON, HTML, and XML, then chunks, embeds, and indexes content in Qdrant. Unstructured Transform v2 can help when supported local extraction yields no text. Convert legacy `.doc` to `.docx` before upload. `DOCUMENT_WORKER_ENABLED`, `SEMANTIC_CACHE_WORKER_ENABLED`, and `CACHE_ADMISSION_WORKER_ENABLED` control the workers. Legacy `/new-document`, `/delete-document`, and `/cache-query` webhooks remain available.

Redis list queues do not acknowledge jobs after pop; a hard process crash during a job can lose that in-flight item.

## Test and deploy

```powershell
python -m pytest -q
python -m pip check
```

`GET /health/deps` checks core infrastructure without a billable model call. `STARTUP_HEALTH_CHECKS=false` skips startup probes; `STARTUP_HEALTH_STRICT=true` makes failures fatal in development. Production requires healthy configured dependencies and Redis. `PRELOAD_MODELS_ON_STARTUP=true` preloads the local reranker and lengthens startup.

Use this directory as the Docker build context. The [Dockerfile](Dockerfile) runs the API and its in-process workers on `$PORT` (default 8000) with `APP_ENV=production`. Put credentials in your deployment's secret manager. The frontend must use the backend's **HTTPS origin** for `PYTHON_BACKEND_URL` in production.

Admin-only `POST /evals/run` and `POST /evals/live` expose Ragas evaluation. [`scripts/run_live_eval_batch.py`](scripts/run_live_eval_batch.py) evaluates a question list and exports CSV. Evaluation imports load when those endpoints are used, so they do not block chat API import.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `password authentication failed for user postgres...` | Replace the placeholder in `SUPABASE_DB_URL`; verify the pooler username, password, and URL encoding. |
| Startup fails on Qdrant or Redis | Check endpoint, key, and reachability from the backend process. |
| First request logs `JWKS cache miss` | Expected on a cold cache. With Redis, later requests and reloads can reuse the public keys. |
| Chat returns 403 for a session | Create it with `POST /session` while signed in; sessions belong to their creator. |
| A query never hits cache | University/context-specific queries bypass it; admission rejects uncertain answers. |
| Document stays queued | Check Redis, the document worker, and Qdrant availability. |

Keep `.env`, service keys, database passwords, and bearer tokens out of commits and logs.
