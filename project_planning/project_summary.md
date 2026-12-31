# Project Summary: Autonomous Self-Healing AI CI/CD Platform

## What It Does

This system is an automated CI/CD agent that watches a GitHub repository for pull requests, runs the PR's test suite in an isolated Docker container, and — if the tests fail — uses an AI/RAG pipeline to investigate the failure, author diagnostic tests, and produce a structured report with recommended fixes for a human developer to review. It never applies changes to application source code on its own.

---

## Repository Layout (Monorepo)

```
repo-root/
├── orchestrator/          # Go backend — event ingestion, Docker control, pipeline state
├── ai_engine/             # Python + FastAPI — log analysis, RAG pipeline, test generation
├── migrations/            # PostgreSQL schema (relational + pgvector)
├── compose.yml            # Local dev entrypoint (work-in-progress)
├── Dockerfile             # User-supplied; run inside CI containers
└── project_planning/      # Architecture docs, diagrams, planning notes
```

Both services ship from one repository, share one version/release cadence, and are not designed to run independently.

---

## Tech Stack

| Layer | Technology |
|---|---|
| Orchestrator | Go (`net/http`, Moby/Docker SDK, `log/slog`) |
| AI Engine | Python 3.x, FastAPI, Celery, Pydantic |
| Internal task queue | Redis (scoped to the Python service only) |
| Database | PostgreSQL + `pgvector` extension |
| Embedding model | `all-MiniLM-L6-v2` (384-dim vectors) |
| Containerisation | Docker (containers provisioned at runtime via SDK) |

---

## Components

### Go Orchestrator (`orchestrator/`)

| File/Package | Role |
|---|---|
| `cmd/main.go` | Entry point — initialises config, Docker client, task channel, workflow manager, HTTP server |
| `internal/servertools/server.go` | HTTP server — validates GitHub webhook HMAC signatures, routes `pull_request` events and AI Engine callbacks |
| `internal/pipelines/workflow.go` | Per-PR state machine — processes jobs (`open`, `edit`, `sync`, `run_tests`, `commit_push`) sequentially |
| `internal/pipelines/workflow_manager.go` | Fan-out — routes incoming `Task` values to the correct `Workflow` |
| `internal/dockertools/docker.go` | Docker SDK wrapper — provisions/tears down containers, streams logs |
| `internal/wstools/workspace_manager.go` | Git workspace lifecycle — clones repos, manages local working copies |
| `internal/wstools/github_client.go` | GitHub REST calls (PR comments, status updates) |
| `internal/config/config.go` | Loads env vars (webhook secret, AI Engine URL, etc.) |
| `internal/types/` | Shared types: `PullRequest`, `Task`, `AIEngineRequest`, `PushedCommits` |

### Python AI Engine (`ai_engine/`)

| File/Package | Role |
|---|---|
| `app/main.py` | FastAPI app — `POST /` receives orchestrator jobs (`Job-Type` header, HMAC-verified, acknowledged immediately and handled in the background); also `/analyze`, `/result/{id}`, `/generate-tests`, `/health` |
| `app/services/log_analyzer.py` | Parses raw CI log text (Python, Node/Jest/Vitest, Go, Java, Rust) into structured records (error type, failing test, stack trace, error signature) |
| `app/services/log_response.py` | Redacts and labels parsed logs for the user-facing `/analyze` result |
| `app/services/repo_test_gen.py` | Clones the PR commit and asks Gemini for one regression test (path, run command, code), validating it is safe to insert and retrying once if not |
| `app/services/failure_classifier.py` | Decides whether a failed run is an assertion failure in a test that ran (the code is the likely culprit: report it now) or a test that could not run / an ambiguous log (generate another test) |
| `app/services/rag_pipeline.py` | Embeds an error signature, retrieves similar past incidents and assembles the LLM context window |
| `app/services/rag_context.py` | Best-effort wrapper around the vector store (retrieve history, record failures, index files); database or model errors degrade to "no history" instead of stalling a workflow |
| `app/services/patch_gen.py` | Asks Gemini for a unified diff fixing the failure; validated, surfaced as a suggestion in the final-round PR comment, never applied |
| `app/services/summary.py` | Builds the PR comment text, as the JSON body the orchestrator posts to GitHub |
| `app/services/fixture_gen.py` | Builds parser fixtures and pytest stubs from a failure log (backs `/generate-tests`; writes to disk only when `ALLOW_FIXTURE_WRITES=true`) |
| `app/services/orchestrator_client.py` | POSTs `AIEngineResponse` callbacks to Go's `/aiengine`, retrying with backoff only when Go was not reached |
| `app/tasks/workers.py` | Celery task definitions for `/analyze` and fixture generation; orchestrator jobs run as FastAPI background tasks, not Celery |
| `app/database/vector_store.py` | pgvector query helpers — similarity search and de-duplicated saves over `code_embeddings` |
| `app/core/config.py` | Pydantic settings — reads the same variable names as the orchestrator where they overlap; `main.py` logs missing required settings at startup |

### Database (`migrations/`)

| Migration | Creates |
|---|---|
| `000001_init_schema.up.sql` | `pipeline_runs` — tracks every PR trigger with status (`pending`, `running`, `failed`, `healed`, `succeeded`) and indexed by `(repo, pr_number)` and `status` |
| `000002_add_pgvector_embeddings.up.sql` | `code_embeddings` — stores 384-dim vectors for error logs, source snippets, and historical patches, linked to a `pipeline_run` |

---

## End-to-End Data Flow

```
GitHub PR opened/updated
        │
        ▼
Go Orchestrator (HMAC-verified webhook)
        │  clones the PR branch and sends `open` with the changed files
        ▼
Python FastAPI  POST /  (Job-Type: open)  → 200 immediately, work continues in the background
        │  clones the PR commit; Gemini writes one regression test
        │  (prompt: repository context + similar past failures from pgvector)
        ▼
Python POST ──► Go /aiengine  { tests, testCmd, done: false }
        │
        ▼
Go inserts the test, builds the image and runs it in Docker
        │
        ▼
Go POST ──► Python /  (Job-Type: test_results)
        │
        ├─ exit 0 ─► done=true, "tests passed" ─► Go comments on the PR and pushes the generated tests
        │
        ├─ failure ─► classified (failure_classifier.py)
        │     ├─ a test ran and failed an assertion ─► done=true with a failure report and a suggested
        │     │  patch (never applied) straight away: the code is the likely culprit ─► Go posts it as the PR comment
        │     └─ test could not run / ambiguous ─► Gemini writes the next test (history from pgvector)
        │        ─► back to the Go /aiengine step
        │
        └─ last allowed round (MAX_TEST_PATCHING_ATTEMPTS) ─► done=true with a failure report and a
           suggested patch (never applied) ─► Go posts it as the PR comment
```

---

## Communication Contract

The authoritative description is [docs/contract.md](../docs/contract.md); shared example payloads are in
`ai_engine/tests/contract_samples/`. The Go types are the source of truth.

- **Go → Python:** `POST /` with a `types.AIEngineRequest` JSON body (lower-camel keys: `wfid`, `pullRequest`, `changedFiles`, `testResults`, `error`). A `Job-Type` header (`open | close | test_results | edit | sync | init`) says what triggered the call.
- **Python → Go:** `POST /aiengine` with a `types.AIEngineResponse` (`wfid`, `pullRequest` echoed back unchanged, `testCmd`, `tests`, `done`, `summary`). When `done` is true, `summary` is the JSON body `{"body": "<markdown>"}` that Go posts to GitHub. The callback is retried with backoff only when Go could not be reached.
- Both legs are HMAC-SHA-256 signed with the shared `INTERNAL_SECRET`; the AI engine rejects every request if it is unset.

---

## Security Highlights

- GitHub webhook payloads are verified with HMAC-SHA-256 before any processing.
- Log text returned to callers is redacted: absolute paths → `<path>`, UUIDs → `<uuid>`, long hex hashes → `<hash>`, timestamps → `<time>`, credential-like key-value pairs → `<secret>`.
- The AI Engine never writes to application source files. The orchestrator pushes the generated tests (not application code) to the PR branch; patch suggestions only ever appear in a PR comment.
- Requests to the AI Engine are rejected outright when `INTERNAL_SECRET` is unset, since an empty key would make every signature forgeable.
- The unauthenticated `/generate-tests` endpoint writes fixtures into the source tree only when `ALLOW_FIXTURE_WRITES=true`, and `ai_engine/.dockerignore` keeps `.env` out of the image.

---

## Current State & Known Gaps

- `compose.yml` is a work-in-progress placeholder; the full `docker/docker-compose.yml` contains the active service definitions.
- The report is delivered as a PR comment (Go posts the AI engine's `summary`). There is no dashboard or artifact store.
- The AI Engine cannot report its own failures (Gemini or clone errors) to Go: `AIEngineResponse` has no error field, so such a workflow waits until it is cancelled. The orchestrator also discards a dropped workflow with no retry.
- Failed-round counts live in the AI Engine's memory, so it assumes a single process; `MAX_TEST_PATCHING_ATTEMPTS` must match the orchestrator's.
- The orchestrator's `InsertTests` cannot create directories, so tests are only placed in directories that already exist; `commit_push` needs a git author identity inside the container.
- Docker volumes for workspace and log persistence are not yet implemented.
- Go orchestrator tests exist (`go test ./...`) and the AI Engine has its own suite (`cd ai_engine && pytest`), but nothing runs them in CI and there is no automated test spanning both services; `make smoke-ai` is a manual live check.
