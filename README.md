# Backend

Scaffolded FastAPI RAG backend structure.

## Chat sessions

The frontend asks `POST /session` to create every chat session. The backend generates
the UUID, stores its owner from the verified Supabase access token, and returns the
ID. Chat requests only accept sessions already owned by that authenticated user.
The frontend must not generate or claim chat session IDs.

Set `REDIS_URL` in production. Redis holds session ownership and message history
across workers and restarts; the backend refuses to start in production if Redis
is missing or unavailable. Local development can use the in-memory session store.

## Agentic chat flow

Chat checks the semantic cache first. A cache hit is returned immediately; on a
miss, `app/agents` runs a LangGraph query router. Jev returns a typed route choice:
`search_university_documents` or `answer_without_retrieval`. LangGraph invokes the
RAG tool only for the search choice. Jev's decision uses the active `query_router`
prompt from Supabase; when Jev is unavailable or its decision is below the
configured confidence threshold, the OpenAI tool-calling router is used as a
fallback. Successful eligible answers are stored in the user-scoped semantic
cache for later requests.

Jev routing uses OpenRouter by default. Create a server-side API key in
[OpenRouter](https://openrouter.ai/keys) and set these backend environment
variables in local `.env` or the deployment's secret settings:

```env
JEV_PROVIDER=openrouter
OPENROUTER_API_KEY=your-openrouter-api-key
OPENROUTER_BASE_URL=https://openrouter.ai/api
JEV_MODEL=~typesafe/jev-latest
JEV_CONFIDENCE_THRESHOLD=0.75
```

The Cache Admission Agent also uses Jev to decide whether a generic query and answer
may enter the semantic cache. It uses the same provider, model, and confidence
threshold. An unavailable or uncertain decision skips the cache write. Admins
can edit its instructions under `/admin/agent-prompts` in the frontend; select
the `cache_admission` entry labeled **Cache Admission Agent**.

Keep provider keys on the backend only. OpenRouter mode is the default; if Jev is
not configured or its call fails, the OpenAI tool-calling router handles the
decision. `JEV_CONFIDENCE_THRESHOLD` must be between `0` and `1`. To call TypeSafe
directly instead, set `JEV_PROVIDER=typesafe` and `TYPESAFE_API_KEY`; use
`JEV_MODEL=jev-latest` for that provider. If `JEV_MODEL` is omitted, the selected
provider chooses its default model ID. When an OpenRouter key is configured,
startup checks its decision-model catalog through OpenRouter's non-billable
Models API (the TypeSafe SDK's `models.list()` response is incompatible there).
Direct TypeSafe mode retains its non-billable models-list check. Neither probe
makes a Jev inference call.

## Unified document backend

Document upload/list/detail/update/delete, metadata options, admin metadata
catalog editing, and signed downloads are served by this FastAPI app under
`/api/documents` and `/api/admin/metadata-options`. The Next.js routes are thin
authenticated proxies; direct browser calls use the Supabase access token and
the same API. Document and cached-query webhooks remain available at
`/new-document`, `/delete-document`, and `/cache-query`.

The API queues document work in Redis. The in-process worker extracts PDF,
DOCX, PPTX, XLSX, text, CSV, JSON, HTML, and XML content locally, chunks it,
embeds it, and writes named vectors and metadata to the configured Qdrant RAG
collection. Scanned PDFs and supported DOCX/PPTX documents can use Unstructured
Transform API v2 when local extraction yields no text. Legacy `.doc` is not
supported by Transform v2 and must be converted to `.docx` before upload. The semantic
cache webhook worker also runs in this backend process. Disable the document ingestion worker with `DOCUMENT_WORKER_ENABLED=false` or the
semantic cache worker with `SEMANTIC_CACHE_WORKER_ENABLED=false`.

Run the unified backend from `backend/KChat_backend`:

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

For Railway or another container host, use `backend/KChat_backend` as the build
context/root directory and start with
`uvicorn app.main:app --host 0.0.0.0 --port $PORT`. The backend Dockerfile in
this directory builds the unified API and its in-process workers.

Set `PYTHON_BACKEND_URL=http://localhost:8000` for the Next.js server-side
proxies that call this unified backend. Set the frontend's
The frontend uses same-origin `/api` routes for profile and conversation
requests. In production, set `PYTHON_BACKEND_URL` to the unified backend origin.
The frontend's same-origin Next.js routes
forward document, chat, and session requests to this service. Configure
`CORS_ORIGINS` as a comma-separated list only if the browser calls FastAPI
directly across origins.

## Startup dependency checks

Startup initializes configured data stores before starting workers or serving
requests. Qdrant creates the RAG and semantic-cache collections and required
payload indexes when missing. Redis has no schema to migrate; startup checks its
connection, and the app creates its session, queue, and rate-limit keys as they
are first used. SQL initialization runs only when the database has no KChat
schema or migration history. Existing KChat databases are left as-is.

Choose `DATABASE_PROVIDER=supabase` for a new Supabase project and set
`SUPABASE_DB_URL` to its server-side PostgreSQL connection URI. Supabase
provides the database as `postgres`; startup installs the KChat application
schema there. Supabase Auth and Storage continue to use `SUPABASE_URL` and
`SUPABASE_KEY`.

Choose `DATABASE_PROVIDER=postgres` for a regular PostgreSQL server. Set
`POSTGRES_ADMIN_URL` to a maintenance database such as `postgres` using a role
with `CREATEDB`; startup creates the `kchat` database (`DATABASE_NAME`) and
installs the portable schema from `migrations/core`. Set `APP_DATABASE_URL` only
when the app connection URL needs to be supplied separately. Keep Supabase API
credentials configured for Auth and Storage. Connection strings and service
keys are server-only. `AUTO_INITIALIZE_DATASTORES=false` disables startup
initialization.

The first-run Supabase path applies the portable core schema followed by the
checked-in Supabase migrations in filename order. The runner records checksums
in `kchat_internal.schema_migrations`; it does not update a database that
already contains KChat tables or migration history. Treat applied SQL files as
immutable and add a new migration for later schema changes.

Startup prints a boxed status row for each integration: Supabase REST API,
Qdrant Vector DB (including the RAG and semantic-cache collections), Redis
session/queue, OpenAI embeddings and chat, Voyage reranker API, Unstructured
Transform v2, local document parsers, and the configured Jev provider.
Unstructured is checked by listing jobs with the configured API key; no document
is uploaded or processed. If `UNSTRUCTURED_API_KEY` is absent, the report shows
the integration as skipped and explains that remote extraction is disabled. Jev availability is
checked without a billable inference. OpenAI and Voyage probes make small API
calls. `/health/live` is a liveness probe, while `/health` and `/health/ready`
return the startup dependency report and HTTP 503 if any configured check fails.
Production startup fails when a dependency is unhealthy. Set
`STARTUP_HEALTH_CHECKS=false` to skip probes, or
`STARTUP_HEALTH_STRICT=true` to enforce failures in development too.

## Request observability and cost ledger

The `app/observability` package creates request-local event recorders and
normalized span rows. ASGI middleware records each backend HTTP request; chat
traces include cache lookup/store, LangGraph routing, embedding, vector search,
reranking, model calls, fallbacks, and session message writes. The frontend links
chat persistence and document-upload/malware-scan events with the same trace and
query identifiers. Recorders batch spans and fail open if telemetry storage is
unavailable. Prompt, answer, and file contents are not written to the ledger.

The startup migration runner applies the observability migration before
enabling the admin page. The backend's `SUPABASE_KEY` must be a server-only
service-role key so it can insert events; never put it in frontend variables.
The migration grants ledger access only to `service_role`, enables RLS, and
provides all-time query, conversation, user, and global rollups. The frontend
admin page separately checks the authenticated user's database role before it
uses its server-only admin client.

The rate card lives in `app/observability/pricing.py`. Costs are public list-rate
estimates. Provider usage counts are used when returned; otherwise the event is
marked with its token estimation method. Account credits,
regional billing adjustments, Qdrant/Redis/Supabase/hosting charges, and any
external malware-scanning provider cannot be reconciled without vendor billing
data. Those costs remain unknown rather than being treated as zero.

## Ragas evaluation

`POST /evals/run` now runs Ragas metrics on provided samples.

- Supported metrics: `context_recall`, `context_precision`, `faithfulness`, `response_relevancy`
- `context_recall` and `context_precision` require `ground_truth` on every sample
- Optional request field: `metrics` (if omitted, all supported metrics are run)

Example payload:

```json
{
  "metrics": ["context_recall", "faithfulness"],
  "samples": [
    {
      "question": "What is the add/drop deadline?",
      "answer": "The add/drop deadline is Sep 10.",
      "contexts": ["Academic calendar says add/drop ends Sep 10."],
      "ground_truth": "Add/drop deadline is September 10."
    }
  ]
}
```

## Batch evaluation to CSV

Run 30 questions (or any list) with max 10 concurrent queries and export all results.

Questions input:
- `.txt`: one question per line
- `.json`: either `["q1", "q2"]` or `{"questions": ["q1", "q2"]}`

Command:

```bash
python scripts/run_live_eval_batch.py \
  --questions-file scripts/sample_questions_30.txt \
  --output-csv outputs/live_eval_results.csv \
  --concurrency 10 \
  --top-k 5 \
  --metrics "answer_relevancy,context_precision,context_recall,faithfulness"
```

CSV columns include:
- `question`, `answer`
- `contexts_joined`, `contexts_json`
- `response_relevancy`, `context_precision_noref`, `faithfulness`, `query_term_recall`
- `all_scores_json`, `elapsed_seconds`, `error`

## Live RAG evaluation (auto context + answer)

`POST /evals/live` runs your actual RAG pipeline for one question:

1. retrieve candidates from Qdrant
2. rerank and keep top-k chunks
3. generate final answer from those chunks
4. evaluate answer + retrieved chunks

No `ground_truth` needed.

Recommended metrics for live mode:
- `faithfulness`
- `response_relevancy` (alias: `answer_relevancy`)
- `context_precision` (auto-mapped to `context_precision_noref` in live mode)
- `context_recall` (auto-mapped to `query_term_recall` in live mode)
- `query_term_recall` (custom metric: query-token overlap with retrieved contexts)

Needs ground truth (use `/evals/run`, not `/evals/live`):
- `context_entities_recall`
- `noise_sensitivity`

Example payload:

```json
{
  "question": "what is my name",
  "top_k": 5,
  "metrics": ["query_term_recall", "faithfulness", "response_relevancy"]
}
```

## Document backend consolidation

The unified FastAPI service owns the document workflow. `/api/documents/upload` provides authenticated upload and list operations; `/api/documents/{id}` provides detail, update, and delete; `/api/documents/download` creates signed downloads; `/api/admin/metadata-options` manages metadata. `/new-document`, `/delete-document`, and `/cache-query` preserve the old webhook contracts, including `record`, `new_record`, `new`, and `row` payload wrappers. Redis-backed document and semantic-cache workers run independently when enabled. `GET /health/deps` checks Supabase REST, Qdrant, and Redis without making billable model calls; its Supabase table probe honors `SUPABASE_HEALTH_TABLE` (default `file_job`).

The unified extractor indexes extracted text and table contents, but does not reproduce title-aware Unstructured chunk grouping. Transform API v2 is used for remote extraction when needed; legacy `.doc` files must be converted to `.docx`. Both queues use Redis lists with `BLPOP`; a hard process crash after pop and before requeue can lose the in-flight job. Reliable crash recovery still needs an acknowledged queue design and stale-job recovery.

Agent prompts are stored in `public.agent_prompts`; the startup migration runner applies their schema and seed rows before using `/api/admin/agent-prompts`. The admin editor is at `/admin/agent-prompts`. Only allowed admins can update the fixed prompt set. Runtime reads refresh within five seconds. Semantic cache entries include the active prompt-set hash, so entries written under earlier prompts safely miss after an edit. Generic cache reads and writes require an authenticated user ID; university/course/context-specific queries are excluded before lookup, and the LangGraph admission agent fails closed unless a standalone generic answer is approved.
