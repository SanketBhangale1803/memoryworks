# MemoryWorks architecture

MemoryWorks is a company brain for engineering organizations and the AI agents
working in them. It turns company sources into scoped, source-backed memory,
serves that memory as cited answers and pre-action briefings, and records what
happened after an agent acted on it.

The system has five boundaries, and most design decisions follow from keeping
them separate:

1. **Acquisition** — connectors fetch source content; credentials never enter
   memory.
2. **Memory** — ingestion turns raw content into chunks, atomic memories, and
   beliefs, each tied to an exact source revision.
3. **Context** — HCAG and the retrieval pipeline assemble authorized, current,
   token-bounded context for one question or intent.
4. **Action** — anything that changes the world (memory writes, org plans,
   code execution, connector writes) stops at a person.
5. **Outcome** — every served context is logged, and the result of acting on it
   is recorded against it.

Companion documents go deeper on individual parts:
[`COMPANY_BRAIN_ARCHITECTURE.md`](COMPANY_BRAIN_ARCHITECTURE.md) (revisions,
envelopes, artifacts, skills), [`CONTEXT_ACTIVATION_SWARM.md`](CONTEXT_ACTIVATION_SWARM.md),
[`GRAPH_MODEL.md`](GRAPH_MODEL.md), [`CONNECTORS.md`](CONNECTORS.md),
[`MEMORY_WORK.md`](MEMORY_WORK.md), [`APPROVALS.md`](APPROVALS.md),
[`MCP.md`](MCP.md), and [`SECURITY.md`](SECURITY.md).

---

## System overview

```text
                  ┌──────────────────────── clients ─────────────────────────┐
                  │ Next.js web app   browser agents    MCP clients   SDK/CLI │
                  │ (WorkspaceChat)   (36 page tools)   (stdio/HTTP) (Python)│
                  │                                     Tauri desktop bridge  │
                  └──────┬──────────────────┬─────────────────┬──────────────┘
                         │ session cookie   │ same cookie     │ API key / OAuth bearer
                         ▼                  ▼                 ▼
         ┌──────────────────────────── FastAPI backend ────────────────────────────┐
         │ APIGuard (body caps, rate limits) → AuthenticationBoundary → routers    │
         │   /api/*  (routes.py)   /api/org/*  (org_routes.py)   OAuth / .well-known│
         │                                                                          │
         │ ingestion ─► memory (units, beliefs, revisions) ─► HCAG + swarm         │
         │                                   │                    │                 │
         │                    retrieval lanes / briefing / org ops                  │
         │                                   │                                      │
         │        approvals · work packets · execution runner · connector runtime  │
         │                                   │                                      │
         │                          outcome ledger ─► learned skills                │
         │                                                                          │
         │ background: connector sync worker · standing watches · vector backfill  │
         └─────────────┬───────────────────────────────────────┬───────────────────┘
                       ▼                                       ▼
              SQLite (WAL) — application                ArcadeDB — graph
              state, 66 tables                          75 vertex / 94 edge types
```

In production the web app runs on Vercel and everything below the clients box
runs on one durable server; see [Deployment](#deployment).

| Layer | Technology |
|---|---|
| Frontend | Next.js 15 app router, React 19, TypeScript, no UI framework; three.js, GSAP, and Lenis on the public landing page only, loaded lazily |
| Backend | FastAPI, Python 3.13, `pydantic-settings` |
| Application state | SQLite in WAL mode (`backend/app/core/database.py`) |
| Graph | ArcadeDB over HTTP; an in-memory store with the same contract for tests |
| Embeddings / rerank | FastEmbed or OpenAI embeddings, optional cross-encoder reranker, deterministic fallback |
| Models | GLM via OpenRouter (default), OpenAI, Anthropic, Google, xAI, Kimi |
| Agent surfaces | In-browser tools on the chat page, FastMCP server (stdio + streamable HTTP), Python SDK + CLI |
| Desktop | Tauri 2 thin bridge (`desktop/`) |

---

## Repository layout

```text
backend/app/
  main.py               app factory, middleware order, lifespan workers
  api/                  routes.py (/api, 155 routes), org_routes.py (/api/org, 31), schemas.py
  core/                 config, SQLite schema + column migrations, API guard, logging
  auth/                 sessions, dev/demo/email/OAuth login, API keys, MCP OAuth, token vault
  governance/           teams, project grants, source/memory scope binding
  connectors/           GitHub, Slack, Notion, Google Drive, Teams, remote MCP, REST pull,
                        signed package registry, runtime, sync engine, record → memory
                        applier, connection diagnosis (status.py)
  ingestion/            one ingest path, repository scanner, documents, web fetch, sanitizer,
                        chat import (chat_import.py)
  graph/                GraphStore contract, ArcadeDB + in-memory stores, ranker, traversal
  hcag_adapter/         routing, context windows, context store, memory dynamics
  swarm/                concurrent specialist retrieval + context compiler
  memory/               atomic memory, beliefs, authority, change sets,
                        revisions/envelopes/artifacts/skill specs, briefings
  retrieval/            the ask pipeline and its lanes, memory_search ranking, live commit lookup
  intelligence/         trust, drift, correlation, simulation, blast radius
  outcomes/             context → action → outcome ledger
  skills/               learned skills distilled from verified execution runs
  work/                 Memory Work packets
  execution/            headless coding-agent runner
  orgops/               cross-space organizational operations, agent, watches, seed
  webmcp_agent.py       the model-driven agent loop Agent mode runs (with orgops tools)
  company_context/      inspectable company-context briefing
  llm/                  model provider catalog and grounded JSON generation
  approvals/ agentgate_adapter/ audit/   action proposals, policy, audit trail
  runbooks/ reliability/ importers/      legacy procedure extraction and assertions (no UI), incident importers
backend/tests/          59 pytest modules
backend/evals/          briefing evaluation with known-answer cases
frontend/               Next.js app (20 routes), components, lib, node:test suites;
                        components/landing + lib/landing hold the public page's 3D scenes
mcp_server/             standalone MCP server + contract tests
python_sdk/             typed sync/async client and the `orgmemory` CLI
desktop/                Tauri 2 OS bridge (keychain, folders, local MCP sidecar)
deploy/server/          Caddy, compose overrides, up/verify/backup/restore scripts for one server
```

---

## Backend runtime

### Request path

`main.py` installs middleware so the cheapest rejection happens first:

```text
APIGuardMiddleware              body-size cap, sliding-window rate limit per principal/IP
  → AuthenticationBoundaryMiddleware   every /api path is authenticated unless allow-listed
    → CORSMiddleware                   FRONTEND_URL only in production
      → routers
```

The authentication boundary is default-deny: only an explicit set of public
paths (health, login flows, provider callbacks) and signature-verified
`/api/webhooks/*` bypass it. In `PUBLIC_DEMO_MODE`, a list of mutation
prefixes is blocked outright.

Principals come from one of three places, all resolved to a workspace, user,
and role (`owner`, `admin`, `member`):

- a signed session cookie (browser, and therefore the in-browser agent tools);
- an `mw_…` API key (SDK, CLI, the local stdio MCP bridge; the hosted HTTP MCP server is OAuth-only);
- an MCP OAuth access token, issued by the backend's own authorization server
  (`/oauth/*`, dynamic client registration optional) and introspected by the
  MCP server.

### Background work and the worker

On startup the backend asserts the configuration is safe for the environment,
creates or migrates the SQLite schema, initializes the graph, and — in public
demo mode — recreates the deterministic demo identities and launch scenario on
every cold start.

Slow work runs in a set of loops (`app/background.py`): in the API process when
`BACKGROUND_WORK_ENABLED` is true (one container doing everything, and tests),
or in a separate process, `python -m app.worker`, when the API sets it false —
which is how production runs, so an import never competes with an answer for
the API's CPU. Every loop survives a failed iteration.

| Loop | What it does |
|---|---|
| Queued jobs | Claims `background_jobs` rows one at a time (`app/jobs.py`): repository ingestion, bulk GitHub imports, GitHub webhooks, Slack events, approved refreshes. The API only records them — and, with background work enabled, also runs them right after the response. Claiming is one conditional UPDATE, so a job runs once; a job whose heartbeat stops is queued again up to `max_attempts`. Payloads are ids, so any process can rebuild the work. |
| Connector sync | Drains `connector_sync_jobs` every `CONNECTOR_SYNC_POLL_SECONDS`, yielding between jobs while answers are in progress. |
| Standing watches | Runs due org watches every `ORG_WATCH_POLL_SECONDS`. Watches record findings and draft plans; they never apply one. |
| Maintenance | Once at start: sanitize the index, then re-embed legacy chunks. Mixed-model chunks stay safe because dense scoring only compares vectors from the active model. |

### Storage split

SQLite holds application state: identity and sessions, workspaces, teams and
grants, connector accounts and encrypted grants, ingestion and sync jobs,
knowledge items, memory units and relationships, beliefs, source revisions and
change sets, context envelopes and activation runs, artifacts, skill specs,
work packets, execution runs, the outcome ledger, learned skills, and org
tasks/plans/watches.

ArcadeDB holds relationships and retrieval memory: repository structure
(files, services, endpoints, env vars, workflows), knowledge chunks, context
windows, memory units and their entities, beliefs, revisions, envelopes, and
provenance edges. Everything reaches it through the `GraphStore` contract in
`graph/base.py`; `GraphStoreProxy` lets tests swap in `InMemoryGraphStore`.

Writes to ArcadeDB made inside `graph.batch()` are buffered and committed as
one SQL script per 200 statements instead of one HTTP request and transaction
each; ingestion batches each document's chunks, edges, and windows that way,
and writes each window and project→service edge once per document. Every edge
type indexes `edge_key` (which `link()` deletes by to stay idempotent), and
chunks and items index the ids re-imports delete by. `list_edges` walks out
from the project's own vertices, which are indexed by `project_id`.

Schema changes to an existing table must also be added to `_migrate_columns`
in `core/database.py`. `CREATE TABLE IF NOT EXISTS` never adds a column to a
table that already exists, and tests run on fresh databases, so they cannot
catch the omission.

---

## Acquisition: connectors

```text
provider OAuth / token ─► OAuthTokenVault (Fernet with an explicit key, AWS KMS, or OCI Vault)
                                  │
ConnectorRegistry (signed, version-pinned manifests)
                                  │
ConnectorRuntime ── authorize · discover · invoke · request_write → approval → execute_approved
                                  │
SyncEngine ── enqueue / verified webhook ─► connector_sync_jobs ─► sync worker
                                  │
MemoryWorksSyncApplier ── record → ingestion source type ─► ingest_item
```

- **Built-in connectors:** GitHub, Slack, Notion, Google Drive, Microsoft Teams.
- **Workspace-defined sources:** a remote MCP server (`remote_mcp.py`) or any
  HTTP JSON endpoint with a field mapping (`rest_pull.py`). Both flow through
  the same sync engine, deduplication, sanitization, and memory pipeline.
  Private-network targets are refused unless explicitly allowed
  (`url_security.py`).
- **Webhooks:** GitHub and Slack events are signature-verified, deduplicated in
  `connector_webhook_deliveries`, and trigger incremental reconciliation.
- **Picking what to import:** `GET /api/connectors/{provider}/resources` lists
  what a connection can see (for Drive, the 100 most recently edited files, read
  live). Chosen Drive files are imported as a `selected-files` sync job whose
  cursor carries the file ids, one file per batch, so progress, the job's lease,
  and the pause for answers all fall between files. Docs, Sheets, and Slides are
  exported as text and PDFs and Office files are parsed.
- **Answers first:** an import writes heavily to the graph that an answer has to
  read. Answers register in `core/activity.py` — a table in the shared
  database, so a worker in another process sees them — and the sync worker waits
  between jobs while one is in progress (`CONNECTOR_SYNC_YIELD_TO_ANSWERS_SECONDS`,
  default 60, so questions cannot stall an import forever).
- **Records to memory:** `connectors/application.py` maps each record to an
  ingestion source type by provider and kind (a Drive PDF → `pdf`, a GitHub
  commit → `github_commit`, a Teams message → `text`, anything unknown →
  `document`). Ingestion rejects source types it does not know, so passing the
  provider name instead refused every connector except Slack.
- **Token renewal:** Drive and GitHub grants renew from their refresh tokens
  before expiry and once after a 401. A grant the provider refuses is marked
  expired, so Sources offers Reconnect instead of a connection whose every call
  fails. A Drive 403 carries Google's own reason (API disabled, missing scope,
  quota) through to the person.
- **Connection diagnosis:** `connectors/status.py` reads connection records —
  status, expiry, refreshability, scopes (never tokens), connection attempts from
  the last 14 days and how each ended, and recent imports — and names the likely
  fault: an attempt that never came back from the provider (Google's Testing mode
  or a restricted scope), a refusal, a failed exchange, an expired or revoked
  grant, or a connection with nothing imported.
- **Writes:** a connector write is a `connector_tool_calls` row in
  `pending_approval`; it executes only after an admin resolves it.
- **Importers:** incident-tool migration interfaces (PagerDuty live; others
  report `not_connected` rather than pretend).

---

## Memory: ingestion to beliefs

Every source type — repositories, issues, pull requests, Slack, uploads, pasted
text, web pages, connector records — goes through
`IngestionService.ingest_item`.

```text
raw item
  → sanitize_for_index        credentials removed before SQLite, ArcadeDB, logs, or embeddings
  → extract_document          office, PDF, sheets, slides, HTML, mail, code → text with structure markers
  → chunk + embed + index     KnowledgeChunk vertices, HCAG context windows
  → SourceRevision            immutable, content-addressed
  → extract_atomic_memories   conservative; only source-backed statements are promoted
  → MemoryChangeSet           added / updated / invalidated / conflicting memories
  → scope binding             the source's team grants copied to every derived memory
  → stale marking             dependent artifacts and skill specs flagged, never rewritten
```

Two entry points sit in front of it:

- **Repository ingestion** (`POST /api/ingest/github`) runs in the background
  when called with `background: true`: it returns the job at once and the web
  app polls `/api/ingest/jobs/{job_id}`, because a request that outlives the
  site's proxy is cut off while the server keeps working. A second request for a
  repository already in progress joins that job; repository ingestions run one at
  a time, and the ArcadeDB client retries `ConcurrentModificationException` with
  backoff. Without the flag (SDK, MCP) the call blocks and returns the result.
- **Chat import** (`POST /api/chat/import`, `ingestion/chat_import.py`)
  recognises an instruction to import plus a nameable source — a GitHub
  repository or all of them, a URL, Google Drive — and starts that import; the
  chat follows the job to the end. Questions about importing still go to the
  answer path. A number is honoured — "import the first 3 files from Drive"
  imports three, newest first — and an import never takes more than 25 files.

Repository code is read structurally: manifests, service tables, routes,
config schemas, and docstrings can become memory; CSS, JSX fragments, and
partial expressions stay as evidence chunks. Repository evidence must match
the selected project's repository, and uploads are assigned to exactly one
project, so records from different projects are never silently mixed.

Three memory representations sit on top of chunks:

| Representation | Module | Role |
|---|---|---|
| `MemoryUnit` | `memory/company.py` | Typed atomic fact (decision, policy, procedure, incident, dependency, …) with scope, validity window, and `UPDATES` / `CONTRADICTS` / `SUPPORTS` / … relationships. A new memory supersedes a current one only when subject *and* kind match (incidents never supersede each other); records that say they supersede, replace, or deprecate another retire its memories, whatever the ingestion order. |
| `Belief` | `memory/beliefs.py` | Append-only claim with explicit history and evidence. Competing beliefs are resolved by `AuthorityResolver` using `ORG_MEMORY_AUTHORITY_ORDER` (current code/config first, inferred memory last); neither side of a disagreement is deleted. |
| Profiles | `memory/company.py` | Company, project, repo, and service profiles assembled from current atomic memory. |

`ChangeIntelligenceService` interprets source diffs into claim deltas — with a
structured-output model when configured, otherwise a deterministic interpreter
— and records them as `semantic_change_events` that update beliefs.

`CompanyBrainService` (`memory/brain.py`) owns the lifecycle around this:
revisions, change sets, version vectors, context envelopes, revisioned
artifacts, and compiled `SkillSpec`s.

---

## Context: HCAG and the swarm

`HCAGAdapter` imports the HCAG `StructuredQueryPlanner` from `HCAG_PATH` when
it is present and falls back to a deterministic planner otherwise. It routes a
query to a memory domain (project, policy, decision, ownership, temporal,
deployment, incident), resolves scope, and persists context windows in
ArcadeDB.

`ContextActivationSwarm` then runs concurrent deterministic specialists —
hybrid lexical/semantic retrieval, bounded graph traversal
(`graph/traversal.py`), and a current-truth historian — whose evidence is
deduplicated by a critic and compiled once under this invariant:

```text
authorized team scope ∩ task relevance ∩ current truth
∩ entity graph neighborhood ∩ token budget
```

Security trimming happens before ranking. Owners and admins see the whole
workspace; members and agents see only sources granted to their teams, and
everything derived from a source is at most as visible as the source.

Each run persists a `context_activation_runs` row and a `ContextEnvelope`
recording the principal, authorized teams, selected memories and evidence, the
exact compiled context, active skills, the source version vector, the token
budget, and the retrieval trace — so any answer's context is reproducible.

### HCAG activation: load only what a question activates

HCAG (hierarchical context activation graph) exists so that a question loads the
part of memory it activates, never the whole project. Until Phase A ships, the
code does not do this: the planner routes a question to a context window, then
`ArcadeDBGraphStore.retrieve_context` calls `rank_prepared(self._prepared(project_id))`,
which loads every chunk of the project into the API (~30 KB each) and scores
them all. That full load is the reason for `graph_index_max_project_chunks`
(25k), the 2026-12-02 out-of-memory crash, and ArcadeDB/API memory pressure.

The hierarchy, smallest at the top:

```text
L0 Workspace
 └ L1 Project
    └ L2 ContextWindow  domain.subdomain (project, policy, decision, ownership,
    │                   temporal, deployment, incident, service)          ~dozens
    └ L3 Source         KnowledgeItem: one file, doc, PR, thread; carries a
    │                   centroid vector (mean of its chunk vectors) and
    │                   its top search terms                              ~thousands
    └ L4 Chunk          KnowledgeChunk: leaf text + vector + item_id      loaded on activation
```

A question walks down it. Every step is a bounded query to the store:

1. **Windows.** `route_query` picks the primary window. When it picked a
   specific one (not the `project_memory` default, where most sources live),
   that window *raises* a source's score (`WINDOW_BOOST`). Windows never exclude
   a source: routing is keyword based, and a policy filed in another window
   still constrains the change.
2. **Sources.** `activate_sources` returns the top ~30 KnowledgeItems by
   centroid similarity plus the IDF-weighted share of query terms they contain
   (a rare term such as `payments-service` outweighs `before`), computed in the
   database (ArcadeDB vector index on `KnowledgeItem.centroid`).
3. **Spread.** `neighbour_items` follows graph edges one hop from those sources
   (file imports, service links, PRs that touched a file, the same thread) and
   adds up to ~10 more sources.
4. **Leaves.** `chunks_for_items` loads the chunks of the activated sources
   only (`KnowledgeChunk.item_id` is indexed).
5. **Recall lane.** In parallel, `nearest_chunks` asks the chunk vector index
   for the top 50 chunks project-wide, so a detail buried in a source whose
   centroid does not match is still found. Both candidate sets are merged.
6. **Rank.** The existing `rank_records` (lexical + semantic + graph signals,
   cross-encoder on the first query variant) scores a few hundred candidates,
   with term rarity taken from `term_statistics` for the whole project: rarity
   measured inside the candidates is wrong, since they were chosen for
   containing the query's terms.
7. **Hot set.** Activated sources' chunks stay in a byte-budgeted LRU
   (`HCAG_ACTIVE_CACHE_MB`), so a conversation's follow-ups are free; nodes that
   keep activating stay warm and the rest decay (`memory_dynamics.py`).

Memory per question is a few hundred chunks whatever the project size, so the
25k cap goes away and one oversized source cannot take the API down (the
admission gate below keeps it out in the first place).

**Store interface** (`app/graph/base.py`; defaults work on any store, ArcadeDB
overrides them with indexed queries):

| Method | Returns |
|---|---|
| `activate_sources(project_id, query_embedding, terms, *, windows, limit)` | `[(item_id, score)]` |
| `neighbour_items(project_id, item_ids, *, limit)` | `[item_id]` one hop away |
| `chunks_for_items(project_id, item_ids)` | chunk records for those items only |
| `nearest_chunks(project_id, query_embedding, *, limit)` | top chunk records by vector |
| `term_statistics(project_id, terms)` | `(chunk count, {term: chunks containing it})` |

`app/graph/activation.py` runs the walk. `HCAG_ACTIVATION` selects the path:
`off` (full load, today), `shadow` (serve full load, also run activation and log
the overlap of their top results), `on` (serve activation; full load is never
built). It ships `on` only after `shadow` shows recall at or above the full
load on `evals/briefing_eval.py` (92% recall, MRR 0.86 on 2026-12-08) and on
logged production questions.

**Admission gate** (`app/ingestion/admission.py`, called by
`IngestionService.ingest_item` for every connector): rejects content that is
not text (magic bytes, share of replacement and control characters), caps one
source at `MAX_CHUNKS_PER_SOURCE` chunks (beyond that it indexes the outline
and the opening and marks the source partially indexed), and enforces a
per-workspace chunk quota. On 2026-12-08 five photos and a video imported from
Drive before the 2026-10-06 type filter had become 47,892 of the SAP space's
48,084 chunks.

**Deletes** mark a source removed (it leaves search at once) and a background
job frees its chunks in small batches by record id; deleting one chunk costs
~0.25 s in ArcadeDB, so a large source must never be deleted inside a request.
`delete_source_knowledge` deletes the item and a source of up to 100 chunks
inline; a larger one gets a `graph_pending_deletes` row, every chunk read skips
its chunks, and the worker's "removed chunks" loop frees them 100 at a time.

**With `HCAG_ACTIVATION=on`** no path builds a whole project's index: the store's
`retrieve_context` itself runs activation (so direct callers are covered too),
startup prewarm is skipped, and the 25k-chunk cap no longer applies because
nothing counts or loads a full project. The swarm's graph-traversal lane starts
from activated items and chunks, follows project-scoped edges for up to three
hops with at most 200 frontier nodes per hop and 2,000 nodes total, and reads
evidence chunks by ID.

---

## Answers: the ask pipeline

`RetrievalService.ask` (`retrieval/service.py`) is the single answer path for
Ask mode in the chat, the API, the SDK, MCP, and the in-browser tools. It resolves each question into
one of three lanes — company, general, or conversational — and never presents
general knowledge as company truth.

```text
question (+ thread history)
  │
  ├─ assistant_reply            greetings, thanks, "what is MemoryWorks" → deterministic, no model
  ├─ capability_reply           "can you import from Drive?" → from the sources the product
  │                             supports (retrieval/capabilities.py), deterministic, no model
  ├─ connection questions       answered from connectors/status.py, before any search
  ├─ commit lookup              a SHA prefix matching one stored commit → read live from
  │                             GitHub (message, files, bounded patch); stored record if refused
  │
  ├─ continuity.resolve         bind pronouns to the thread's subject;
  │                             a dangling reference is asked about, not guessed
  │
  ├─ HCAG route
  ├─ belief grounding           current beliefs first
  ├─ memory grounding           then current atomic memories
  ├─ workspace evidence         otherwise swarm retrieval, security-trimmed;
  │                             widens from a pinned project to the workspace only when empty
  │
  ├─ evidence_answer / universal_evidence_answer   deterministic extractors
  ├─ deliberate                 N candidate syntheses under different lenses + a judge
  │                             (ORG_MEMORY_ANSWER_CANDIDATES, default 5)
  ├─ validate_grounded_answer   evidence contract enforced on every lane
  │
  ├─ general_knowledge_answer   only if company evidence is empty AND the question
  │                             is not about the company; labelled as general knowledge
  │
  ├─ build_handoff              editor-ready task envelope for fix/patch/review asks
  ├─ clarification              ask "where" or "what" instead of acting on an ambiguous change
  ├─ extract_hypotheses         service-down diagnostics from graph-held evidence only
  │
  ├─ ContextEnvelope persisted
  └─ record_context             opens an outcome-ledger row; returns context_event_id
```

Two entry points share this pipeline:

- `POST /api/ask` (API, SDK, MCP) deliberates: the candidates run in parallel
  under a wall-clock deadline (`ORG_MEMORY_ANSWER_DEADLINE_SECONDS`, default 40);
  whatever finished is judged and stragglers are dropped.
- `POST /api/ask/stream` (the chat) narrates each stage as it starts — checking
  approved memory, searching, which sources were read, writing, checking against
  sources, widening, falling back to general knowledge — and streams the model's
  words as they are written, ending with exactly what `/api/ask` would return.
  Because the answer you watch is the answer you get, it writes one answer
  instead of judged candidates. Step details name sources, never scores or ids.

Every answer opens one model budget (`ORG_MEMORY_ANSWER_LLM_BUDGET_SECONDS`,
default 75, and `ORG_MEMORY_ANSWER_MAX_LLM_CALLS`, default 8) that its drafts,
candidates, judge, and general-knowledge fallback all share; see
[Model request limits](#model-request-limits). If the chat's stream still waits
past `ORG_MEMORY_ANSWER_STREAM_TIMEOUT_SECONDS` (150), it says so — naming the
imports in progress when there are any — and the chat keeps the steps the answer
got through, open on the one where it stopped.

GLM calls ask for low reasoning effort (`GLM_REASONING_EFFORT`, default `low`);
at the provider's default effort one call took minutes, longer than the site's
proxy waits. The deterministic keyword fallback first finds the question's
subject and only quotes lines near a mention of it, so framing words like
"setup" cannot pull in unrelated code.

When evidence is insufficient for a company question, the pipeline abstains
rather than fabricates. The model provider only changes who writes the
answer; every provider receives the same retrieved evidence
(`llm/providers.py`).

Agent mode in the chat is a separate entry point: `/api/org/ask` runs a
tool-using agent over the organizational-operations surface (below), and
`/api/org/ask/stream` — what the chat calls — streams that session as NDJSON
within one request, so a load-balanced deployment cannot lose the
process-local run mid-answer. Both streams send a keep-alive every 10 seconds so
a proxy never sees an idle connection. The run also stores each step as it goes:
if the stream drops after the run started, the chat polls
`/api/org/ask/{run_id}` and shows what finished instead of a network error.
After each turn, `/api/org/followups` drafts the suggested next questions from
what the turn found.

Plans the agent proposes need a `space_id`; the executor fills it from the
top-level or only space, resolves a space name or repository path when exactly
one space fits, refuses spaces outside the caller's access, and otherwise
returns the valid choices. A run that ends after refused proposals says nothing
was filed.

---

## Model request limits

Every model call — answers, Agent runs, follow-up suggestions, anything an
import asks for — goes through `generate_grounded_json` or `stream_text`, and
both take a slot from `llm/limits.py` first:

| Limit | Default | Scope |
|---|---|---|
| `LLM_MAX_CONCURRENT_REQUESTS` | 4 | calls in flight, whole process |
| `LLM_MAX_REQUESTS_PER_MINUTE` | 60 | calls started per minute, whole process |
| `LLM_REQUEST_MAX_SECONDS` | 90 | wall-clock per call, total (not per byte) |
| `ORG_MEMORY_ANSWER_LLM_BUDGET_SECONDS` / `_MAX_LLM_CALLS` | 75 s / 8 | one answer |
| `ORG_AGENT_LLM_BUDGET_SECONDS` / `ORG_AGENT_MAX_LLM_CALLS` | 300 s / 12 | one Agent run |

A task's budget lives in a context variable; work handed to a thread pool
carries it with `carry_budget` (the parallel answer candidates do). Nested
budgets count against, and never outlast, the one they sit in. A call waits for
a slot only as long as its budget allows; a refused or overdue call raises
`LLMUnavailable`, which every caller already treats as "no model answer", so a
cap degrades an answer to its deterministic fallback instead of hanging it.
Non-streamed replies are read in pieces so the total limit holds even when a
provider keeps a slow call alive with whitespace.

---

## Pre-action briefings

`memory/briefing.py` answers an intent ("raise worker concurrency on the ingest queue") rather
than a question. It is deliberately model-free, so the same intent produces
the same verdict twice:

- ranks memory with `retrieval/memory_search.py`: whole-word, stemmed,
  IDF-weighted lexical scoring with a relative floor, optionally reranked by a
  local cross-encoder (which may also admit embedding neighbours) — never raw
  embedding recall on its own;
- groups results into `must_read`, `constraints`, `prior_incidents`, and
  `blast_radius`, with each memory in exactly one group;
- with a named service, keeps only memories about that service, a service a
  recorded dependency links it to, or no service at all, so another team's
  incident is never shown as this service's warning;
- requires approval for consequential verbs from an explicit list, and also
  whenever a memory for the service states a review, approval, or sign-off
  rule, whatever kind the memory was filed as;
- returns one of `no_memory` → `proceed` → `proceed_with_context` →
  `requires_approval`, keeping "nothing is known" distinct from "nothing to
  worry about".

A briefing never authorizes anything. `requires_approval` is advice; the
approvals queue is where a person decides. Serving a briefing opens a ledger
row recording every memory shown, in display order, so a later
`POST /api/briefings/outcome` is attributable to the exact context that
preceded it.

`backend/evals/briefing_eval.py` scores briefings against known-answer cases
(`briefing_cases.json`) through the real ingestion service and
`/api/briefings` route, hermetically (throwaway SQLite, in-memory graph, no
model keys). It reports pass rate, recall, precision, leaks, approval accuracy,
and ledger attribution; `--semantic` adds the local embedding model and
cross-encoder. Retrieval and briefing changes are measured with it.

---

## Organizational operations

`orgops/` treats a workspace as a set of spaces (projects) and answers the
questions a person would otherwise reconstruct by opening all of them: project
context, recent changes, decisions, provenance, reasoning chains, owners,
tasks and dependencies, blockers, conflicts between spaces, stale information,
and launch readiness. No model runs in `OrgOpsService`; every result carries
stable ids back to stored rows.

- **Plans** are the only write. `propose_plan` files an `org_action_plans` row
  and stops; `approve_plan` / `reject_plan` are human decisions.
- **Watches** (`orgops/watch.py`) run the same read checks on an interval and
  record findings, drafting a plan when the fix is unambiguous.
- **The org agent** (`orgops/agent.py`) lets a model pick tools from the same
  catalog and executor the HTTP routes use, with a deterministic decider when
  the model is unreachable.
- **The launch scenario** (`orgops/seed.py`) is an idempotent multi-space
  fixture used by public demo mode and tests. The product never loads it into
  a real workspace on its own.

---

## Action: approvals, work, and execution

Every path that changes state beyond reading ends at a person:

| Path | Where it stops |
|---|---|
| Memory proposals (single facts from agents or people) | `memory_proposals`, admin resolve |
| Repository refresh requests | `repository_refresh_requests`, admin resolve |
| Org plans | `org_action_plans`, approve / reject |
| Connector writes | `connector_tool_calls`, admin resolve before `execute_approved` |
| Operational actions | AgentGate policy → `actions` approve / deny |
| Memory Work steps | per-step resolve on consequential steps |
| Code execution | disabled unless `ORG_MEMORY_EXECUTION_ENABLED=true` |

**AgentGate.** `agentgate_adapter/` loads the AgentGate policy engine from
`AGENTGATE_PATH` when present and combines it with MemoryWorks's action taxonomy;
otherwise the built-in product policy applies. Unresolved operational
assertions escalate production-changing proposals to admin review.

**Memory Work.** `MemoryWorkService` turns an outcome description into a
revisioned brief plus a portable `agent_packet` with an approval-aware plan
that any compatible worker can execute through the API or MCP.

**Execution runner.** `execution/runner.py` hands a handoff to `cursor-agent`
or `claude` running headless, and is intentionally blunt about safety:

- it always works in a throwaway clone under `EXECUTION_DIR`, never the user's
  checkout or the ingest cache;
- it always commits on an `orgmemory/<slug>` branch, never the default branch;
- pushing requires `ORG_MEMORY_EXECUTION_ALLOW_PUSH`;
- production refuses to start with execution enabled unless
  `ORG_MEMORY_EXECUTION_ISOLATED_PROFILE` is also set;
- "no changes" is reported as `no_changes`, not success;
- every run writes itself into the outcome ledger.

---

## Outcome: the ledger and learned skills

```text
context_events   what was served (question, answer, candidates, evidence ids → envelope)
   → action_events    what was done with it (open vocabulary)
   → outcome_events   what happened: succeeded | failed | partial | abandoned | unknown
```

`outcomes/ledger.py` follows three rules: logging never breaks an answer
(every write is best-effort), rows link to envelopes rather than duplicate
them, and outcomes are a closed vocabulary because reward is derived from them.
`/api/outcomes/stats` reports closed, success, and acceptance rates;
`/api/outcomes/export` emits the labelled corpus.

`outcomes/attempts.py` reads the ledger back into the next briefing as
`prior_attempts`: up to five earlier reports on similar work in the same
project, so an approach that was tried and rejected is seen before it is
repeated.

- attempts are reports, not company memory: they never move the verdict or
  count toward `memory_count`;
- `verified_outcome` is set only from GitHub's own deliveries, because `signal`
  is free text on the outcomes API;
- matching is deterministic, needs at least two distinctive shared terms, and
  shows nothing rather than a weak match.

`skills/library.py` distils successful execution runs into learned skills —
the complement to `SkillSpec`, which compiles what is written down:

- a first success is `proposed` and is not injected into prompts until it
  works again;
- a near-identical success reinforces an existing skill instead of adding one;
- a skill that precedes failures loses confidence and is retired
  automatically, with the reason recorded;
- matching is deterministic token and file overlap, so precedent is
  explainable and never invented.

---

## Intelligence and reliability

`intelligence/` provides trust scoring, drift detection, change-to-incident
correlation, simulation, and blast radius. Each module states its evidence
basis — local corpora only have ingestion time, and the output says so.

`reliability/` tracks `OperationalAssertion` lifecycles with graph
provenance, and `ChangeImpactService` compares re-ingested file and version
metadata against existing edges to create review reports. A source change is a
reason to re-verify an assertion, never proof that a procedure is invalid.

`runbooks/` extracts versioned, cited procedures downstream of retrieval; a
procedure cannot exist without evidence-backed steps. These are engines from the
product's earlier runbook direction: they have no pages or navigation, stay
behind `ORG_MEMORY_ENABLE_*` flags (off by default), and are slated for removal
from the backend.

---

## Agent surfaces

### In the browser

The chat page registers its tools with the browser through
`document.modelContext.registerTool()`, so an AI agent running in a signed-in
tab can use MemoryWorks without scraping the interface. Nothing in the
interface names or advertises this; it is plumbing.

- `frontend/lib/webmcp.ts` — 20 memory tools (briefing, outcome, ask, search,
  memory reads, proposals, approvals);
- `frontend/lib/orgTools.ts` — 16 cross-space operations tools, the same ones
  Agent mode's server-side loop uses;
- `frontend/hooks/useWorkspaceTools.ts` — registers both sets from the chat
  page, wiring each tool to the same API calls the interface makes;
- `frontend/lib/webmcpCatalog.ts` — a handler-free manifest derived from the
  executable definitions, used by tests and the docs.

Tools reuse the page's `HttpOnly` session cookie through `lib/api.ts`; agents
never receive credentials. Tools are annotated in tiers — `read-only`,
`ledger-append`, `approval-required`, `admin-decision` — and the server enforces
authorization regardless of what the client advertises. Decision tools are only
registered for owners and admins.

`/api/webmcp/agent-sessions` is an older server-side entry point to the same
agent loop; no page calls it any more.

### MCP server

`mcp_server/server.py` is a FastMCP server that calls the HTTP API — it holds
no business logic. It runs over stdio with an API key or over streamable HTTP
at `/mcp` with OAuth, verifying bearer tokens by introspecting against the
backend. Every tool carries MCP annotations plus an `orgmemory/toolKind`
tag (`preflight` for the briefing, `outcome` for recording one, `read`,
`write`). Legacy `runbook_*` tools are
removed unless `ORGMEMORY_ENABLE_LEGACY_TOOLS=true`. Settings are read as
`MEMORYWORKS_*` first, with `ORGMEMORY_*` and `RUNBOOK_*` as deprecated
fallbacks.

### Python SDK and CLI

`python_sdk/` provides `MemoryWorks` and `AsyncMemoryWorks` typed clients and the
`orgmemory` CLI, reading `MEMORYWORKS_API_URL` and `MEMORYWORKS_API_KEY` (falling back to `ORGMEMORY_*`). The import
path stays `orgmemory`, and the pre-rename `OrgMemory` names remain as aliases.

### Desktop bridge

`desktop/` is a thin Tauri 2 client for OS integration only: keychain
storage, folder selection, local-network probes, notifications, a local MCP
sidecar (the packaged `mcp_server`), and signed updates. All business logic
stays in the backend.

---

## Frontend

- **Shell.** `app/layout.tsx` wraps every page in `AppShell`, which places
  signed-in pages inside `WorkspaceFrame`, laid out like an editor: New chat,
  Search (⌘K), three places — Sources, Memory, Approvals (with a waiting
  count) — the chat history, a three-step Getting started card, and the account
  row. On narrow screens the sidebar is a drawer.
- **One registry.** `lib/workspaceMap.ts` lists every destination, grouped
  Chat, Sources, Memory, Review, and Settings. `SIDEBAR_PLACES` picks the three
  sidebar entries; every other page in a group appears as a tab on that group's
  hub (`components/PageBar.tsx`). The sidebar, the tabs, the ⌘K `CommandMenu`,
  and the page title bar all read the registry; `tests/navigation.test.mjs`
  checks it, including that retired pages stay gone.
- **Post-login surface.** `/workspace` renders `WorkspaceChat`, the one window:
  a composer with Ask/Agent mode, memory-space, and model chips; answers with
  folded evidence; Agent turns rendered by `components/AgentTurn.tsx` with
  their steps, citations, and inline plan approval. Ask answers are narrated
  (`components/AskTrace.tsx`, with the draft streaming in as it is written), and
  an import instruction becomes an `ImportTurn` that follows its job. Chat
  history is kept per workspace in the browser (`lib/threads.ts`); words live in
  component state and only the finished trail is saved with the thread.
- **Retired routes.** `/webmcp`, `/ask`, `/runbooks`, `/simulation`,
  `/benchmarks`, `/updates`, `/drift`, `/reliability`, and `/admin` redirect
  (`next.config.ts`) to the chat or Approvals.
- **Public surfaces.** The landing page, `/docs`, and `/login` render outside
  the frame.
- **Landing page.** `app/page.tsx` is server-rendered text; each moving part is
  a small client island in `components/landing/`. The hero's 3D logo and the
  interactive memory graph (`lib/landing/heroScene.ts`, `graphScene.ts`) load
  three.js when the browser is idle or the section approaches, and render only
  while on screen in a visible tab. GSAP ScrollTrigger and Lenis
  (`LandingMotion.tsx`) load after hydration and drive the scroll reveals and the
  pinned loop section. Nothing is hidden before that JavaScript runs, and
  `prefers-reduced-motion` keeps the page still.
- **Brand.** `public/memoryworks/logo.svg` is the master;
  `docs/assets/memoryworks/build-from-svg.py` generates `components/brandPaths.ts`,
  the symbol and lockup SVGs, the icons, and `og.png` from it. `BrandMark` and
  `BrandLockup` draw inline in `currentColor`.
- **Design.** A custom token-based design system in `app/globals.css`, and the
  public site's own tokens in `app/site.css`; no component library.

---

## Deployment

| Target | Shape |
|---|---|
| Local | `docker-compose.yml`: `arcadedb`, `backend`, `frontend`, `mcp` (profile). Or `make backend` / `make frontend` against a local ArcadeDB. |
| Single server | `compose.production.yml` adds Caddy with automatic TLS: `app.`, `api.`, and `mcp.` subdomains, with proxy-level body caps (128 MB API, 10 MB MCP). See `deploy/server/`. |
| memoryworks.app | Split: Vercel serves the web app; one VPS runs the API, MCP, and data (below). |

memoryworks.app runs like this:

```text
browser ──► memoryworks.app (Vercel: Next.js only)
              │  /api/*, /.well-known/*  ── external rewrite ──┐
              │                                                ▼
              │                     api.memoryworks.app  ─► Caddy ─► backend ─► SQLite (WAL)
MCP clients ──────────────────────► mcp.memoryworks.app  ─► Caddy ─► mcp          ArcadeDB
                                    (one VPS, deploy/server/compose.api-only.yml)
```

- The browser only ever talks to memoryworks.app, so cookies and the registered
  OAuth callbacks (`https://memoryworks.app/api/auth/*/callback`) stay
  same-origin. `vercel.json` has only the frontend service plus the two rewrites.
- `compose.api-only.yml` overrides the production compose: backend (API only,
  `BACKGROUND_WORK_ENABLED=false`), worker (`python -m app.worker`, same image,
  settings, and volumes), MCP, ArcadeDB, and Caddy (`Caddyfile.api-only`,
  streaming responses flushed immediately); the frontend service is not
  started. `verify.sh` fails if the worker is not running. SQLite and ArcadeDB live on
  volumes, so state survives restarts and redeploys.
- Deploy with `git pull && ./deploy/server/up.sh && ./deploy/server/verify.sh`
  on the server. `up.sh` refuses to start without the secrets the configured
  vault needs. Vercel builds the web app from `main` on every push.
- Connector grants are encrypted with `CONNECTOR_VAULT_PROVIDER=local` and an
  explicit Fernet `INTEGRATION_ENCRYPTION_KEY` kept outside the server (a copy is
  needed to restore). AWS KMS or OCI Vault are the alternatives.
- `backup.sh` runs nightly from cron and keeps 14 days of archives on the
  server; `restore.sh` restores one.
- The rewrite cuts off requests that run too long, so anything slow that the web
  app calls must either stream with keep-alives (the Ask and Agent streams) or
  return a job and be polled (repository ingestion, connector sync).
- `PUBLIC_DEMO_MODE=true` is a stricter profile for a shared, disposable demo.

`settings.assert_safe_for_environment()` refuses to start with
`ENVIRONMENT=production` when development trust boundaries remain: dev login,
a default or short `JWT_SECRET`, a default ArcadeDB password, deterministic
embeddings, no real sign-in provider, a local connector vault without an
explicit Fernet `INTEGRATION_ENCRYPTION_KEY`, non-HTTPS public URLs, or execution enabled without an
isolated profile. Public demo mode has its own, stricter checklist.

CI (`.github/workflows/ci.yml`) runs four jobs on every push: backend (ruff,
black, pytest), frontend (node tests, `tsc`, build), Python SDK tests, and MCP
contract tests. `make ci` runs the same checks locally.

---

## Scaling

Where this design stops and the stages beyond it are in
[`SCALING.md`](SCALING.md): the ceilings found in the code (whole-project reads
per answer, one SQLite writer, process-local state, one graph node), what a
billion users implies for load and model spend, and the migrations in order.

---

## Invariants

1. **Derived is never broader than source.** Memory, context, briefs, skills,
   and answers inherit the visibility of the sources that support them, and
   trimming happens before ranking.
2. **Evidence or abstain.** Every company answer carries the evidence it used;
   insufficient evidence is an explicit abstention. General knowledge is only
   used for non-company questions and is labelled as such.
3. **History is preserved.** Revisions are immutable; updates and
   contradictions add relationships instead of overwriting; removed claims are
   invalidated, not deleted.
4. **Stale, not rewritten.** A supporting change marks artifacts and skill
   specs stale for review; nothing human-facing is silently regenerated.
5. **Controls are deterministic.** Briefings, org operations, graph traversal,
   and skill matching run without a model so identical inputs give identical
   results.
6. **Consequential actions stop at a person.** Agents can propose and read;
   applying memory, plans, connector writes, operational actions, and pushes
   requires a human decision.
7. **Logging never breaks an answer.** Ledger writes are best-effort.
8. **Credentials never become memory.** Content is sanitized before storage,
   indexing, logs, or embeddings; grants live encrypted in the vault.
9. **Degrade honestly.** Missing graph, model, HCAG, or AgentGate produce
   explicit errors or labelled deterministic fallbacks, never fabricated
   counts, relationships, or success.
