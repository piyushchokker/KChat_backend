# KChat Backend

**FastAPI for authenticated chat, streamed answers, university document retrieval, semantic caching, and document ingestion.**

[Frontend guide](../../frontend/KChat/README.md) · [Environment template](.env.example) · [Dockerfile](Dockerfile)

## Architecture

The answer path starts with the user's query. The cache decision happens before Jev routing or answer generation; a hit returns the stored answer without either call. The document ingestion path below supplies the searchable chunks used by RAG.

```mermaid
flowchart TD
  U([User sends a query]) --> N[Next.js /api/chat<br/>Supabase session, app access, conversation checks]
  N --> A[FastAPI POST /chat<br/>JWT, app role, rate limit, session ownership]
  A -.-> AUTH[(Supabase Auth + users)]
  A -.-> REDIS[(Redis<br/>JWKS cache, sessions, history, rate limits)]
  A --> S[Start SSE response<br/>record query in session history]
  S --> G{Safe generic query?}

  subgraph CACHE[Answer cache: checked before the query agent]
    direction TB
    G -- Yes --> L1{L1: short-lived<br/>in-process exact hit?}
    L1 -- No --> E1[Embed query with OpenAI]
    E1 --> L2{L2: Qdrant semantic cache<br/>user + prompt revision filter<br/>similarity + expiry checks}
    L1 -- Hit --> HIT[Return cached answer]
    L2 -- Hit --> HIT
  end

  G -- No: context or university specific --> ROUTER
  L2 -- Miss --> ROUTER
  ROUTER[Jev query router<br/>OpenAI fallback if unavailable or uncertain] --> CHOICE{Search university documents?}
  CHOICE -- No --> GENERAL[General answer prompt + history]

  subgraph RAG[University RAG branch]
    direction TB
    CHOICE -- Yes --> RQ[Build retrieval query]
    RQ --> RE[Embed retrieval query with OpenAI]
    RE --> SEARCH[Configured Qdrant or Neo4j vector seeds<br/>Neo4j expands related entities and evidence chunks]
    SEARCH --> RERANK[Optional Voyage rerank<br/>otherwise use retrieval order]
    RERANK --> CONTEXT[Top chunks + source metadata<br/>RAG prompt + conversation history]
  end

  GENERAL --> GEN[OpenAI answer generation]
  CONTEXT --> GEN
  GEN --> TOKENS[Stream token deltas over SSE]
  TOKENS -. after generation .-> QUEUE[Redis cache admission queue]
  HIT --> RESULT[Answer + sources + done event]
  TOKENS --> RESULT
  RESULT --> N2[Next.js forwards stream<br/>and persists conversation]
  N2 --> UI([User sees answer and source links])
  QUEUE -. background .-> ADMIT[Cache Admission Agent<br/>precheck + Jev decision]
  ADMIT -. approved .-> STORE[Embed query + store answer<br/>in Qdrant semantic cache]
  ADMIT -. rejected or uncertain .-> SKIP[No cache write]
  PROMPTS[(Supabase agent prompts<br/>cached in backend)] -.-> ROUTER
  PROMPTS -.-> GEN
  PROMPTS -.-> ADMIT

  classDef entry fill:#dbeafe,stroke:#2563eb,color:#0f172a
  classDef decision fill:#fef3c7,stroke:#d97706,color:#0f172a
  classDef storage fill:#ede9fe,stroke:#7c3aed,color:#0f172a
  classDef output fill:#dcfce7,stroke:#16a34a,color:#0f172a
  class U,N,A,S entry
  class G,L1,L2,CHOICE decision
  class AUTH,REDIS,SEARCH,QUEUE,STORE,PROMPTS storage
  class HIT,RESULT,N2,UI output
```

**Cache boundaries:** L1 remembers recent exact hits for one process; L2 is the durable, user-scoped semantic answer cache. The prompt revision prevents answers from an older prompt configuration from matching. University-specific and context-dependent queries skip both answer-cache lookups. Redis stores session state and queues, but is not a third answer-cache tier.

### How documents reach RAG

```mermaid
flowchart LR
  UP([Registrar or admin uploads]) --> DOC[Authenticated document API<br/>validate file and metadata]
  DOC --> STORAGE[(Supabase Storage<br/>original file)]
  DOC --> ROW[(Supabase documents row<br/>processing status)]
  DOC --> Q[Redis ingestion queue]
  Q --> WORKER[Document worker]
  STORAGE --> WORKER
  WORKER --> EXTRACT[Download + extract text<br/>optional Unstructured fallback]
  EXTRACT --> CHUNK[Split into chunks<br/>retain page and document metadata]
  CHUNK --> EMBED[Batch OpenAI embeddings]
  EMBED --> INDEX[(Qdrant university<br/>document vectors)]
  EMBED --> GRAPH[(Neo4j GraphRAG<br/>document → chunk → entity / fact graph<br/>optional, enabled by NEO4J_ENABLED)]
  WORKER -. update status .-> ROW
  INDEX -. searched by .-> RAGQUERY[University RAG branch above]
  GRAPH -. vector seeds + graph expansion .-> RAGQUERY

  classDef storage fill:#ede9fe,stroke:#7c3aed,color:#0f172a
  class STORAGE,ROW,Q,INDEX storage
```

Dashed arrows mark supporting state or asynchronous work. The backend emits `status`, `delta`, and `done` SSE events; source links come from retrieved document metadata. Cache admission runs after generation and does not delay a cache hit.

### Components

| Service | Role |
| --- | --- |
| Supabase | Login, application tables, documents, editable agent prompts |
| Redis | Session ownership and history, rate limits, JWKS cache, worker queues |
| Qdrant | University document vectors and semantic answer cache |
| Neo4j | Optional source-linked entity/fact graph and vector-seeded graph retrieval |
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
| `QDRANT_COLLECTION_NAME` | Exact university-document collection used by retrieval and ingestion |
| `QDRANT_CACHE_COLLECTION_NAME` | Semantic answer-cache collection |
| `NEO4J_ENABLED` | Set `true` to enable Neo4j document graph ingestion and graph-augmented retrieval |
| `NEO4J_URI`, `NEO4J_USERNAME`, `NEO4J_PASSWORD`, `NEO4J_DATABASE` | Neo4j Aura or server connection; password stays backend-only |
| `NEO4J_CHUNK_VECTOR_INDEX` | Name of the Neo4j vector index for source chunks |
| `NEO4J_CANDIDATE_K`, `NEO4J_GRAPH_HOPS` | Vector seed count and relation expansion depth |
| `REDIS_URL` | Redis connection URL; required for production sessions and workers |
| `OPENROUTER_API_KEY` | Jev key with the default `JEV_PROVIDER=openrouter` |
| `CORS_ORIGINS` | Comma-separated browser origins if browsers call FastAPI across origins |

The template names the Qdrant collections `university_documents` (`QDRANT_COLLECTION_NAME`) and `semantic_cache` (`QDRANT_CACHE_COLLECTION_NAME`). The backend reads only `QDRANT_COLLECTION_NAME` for document retrieval and ingestion. It creates the named collection if it is missing. The default `text-embedding-3-large` model uses `EMBEDDING_VECTOR_SIZE=3072`. `VOYAGE_API_KEY` and `UNSTRUCTURED_API_KEY` enable optional integrations.

### Neo4j GraphRAG

Set `NEO4J_ENABLED=true` and configure the Neo4j connection variables to enable graph indexing and retrieval. Startup verifies connectivity, creates uniqueness constraints, provisions the configured chunk vector index, and waits for that index to become ready. Document ingestion still extracts and embeds chunks, writes vectors to Qdrant, then adds the same embedded source chunks to Neo4j. An OpenAI extraction pass builds `KChatDocument → KChatChunk → KChatEntity / KChatFact` provenance links. At query time, Neo4j vector search selects seed chunks, then traverses entity relationships to retrieve supporting chunks; the existing reranker and answer prompts consume those chunks and preserve source download links. If GraphRAG lookup fails or finds no candidates, chat falls back to Qdrant.

Scanned PDFs and image-only PDFs/DOCX files require `UNSTRUCTURED_API_KEY` so the existing extraction worker can OCR them before graph extraction. Extraction and graph construction run in the background document worker, not during the upload request. Neo4j extracts facts from each chunk using the configured OpenAI chat model. Backfill already-indexed documents from Qdrant with `python scripts/backfill_neo4j_graph.py` after setting the Neo4j variables; this reuses existing chunk vectors and builds the graph in the background script. Use the admin document delete path to remove graph data. Disabling `NEO4J_ENABLED` leaves Qdrant retrieval active.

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
