# Orchestrator ↔ AI Engine Contract

Internal HTTP contract between the Go orchestrator and the Python AI
service. Both live in this monorepo — treat changes here like any other
code change requiring review from whoever owns the other side, not a
versioned external API.

Last reviewed: 2026-09-19 — GitHub Copilot

---

## 1. Orchestrator → AI Engine

**Route:** `POST <AI_ENGINE_URL>` (the Python service registers this as `/`)
**Auth:** `HMAC-Signature-256` header — HMAC-SHA256 of the raw request
body, hex-encoded, signed with the shared `INTERNAL_SECRET`.
**Headers:**
| Header | Value |
|---|---|
| `Content-Type` | `application/json` |
| `Job-Type` | Go currently permits `open`, `close`, `test_results`, `edit`, `sync`, `init` |
| `HMAC-Signature-256` | see above |

**Body as currently serialized by Go:** `AIEngineRequest`.
The Go type uses explicit lower-camel JSON tags; it is not serialized with
capitalized keys.

| Field | Type | Notes |
|---|---|---|
| `wfid` | int | mandatory workflow id |
| `pullRequest` | PullRequest | see shared type below |
| `changedFiles` | `[]FileDiff` | optional changed-file contents |
| `testResults` | TestResults | optional test-run result; see fields below |
| `error` | string | optional workflow error before container execution |

`TestResults` is serialized as `stdout`, `stderr`, `startTime`, `endTime`,
`errors`, `status`, `oomKilled`, and `exitCode`. `startTime` and `endTime`
are Go `time.Time` values serialized as RFC3339 timestamps.

**Response:** The Python handler returns `200 OK` with
`{"status":"accepted"}` after validating the HMAC and JSON. Invalid job
types return `400`, invalid signatures return `401`, and invalid JSON returns
`422`. If `INTERNAL_SECRET` is unset on the Python side every request is
rejected with `401`. The Go caller treats any non-`200` response as failed and surfaces it
via `ErrorObject`.

**Job-Type semantics:**
| Job-Type | Meaning | AI Engine behavior |
|---|---|---|
| `open` | PR opened/reopened | generates an initial test and sends a callback with `done=false`; afterwards indexes `changedFiles` in the vector store (best effort) |
| `edit` / `sync` | PR metadata / branch head changed | ack only (resets the failed-round count, as Go resets `attemptNum`) |
| `test_results` | test run finished (or the workflow failed before running: `error` set) | no `error` and `exitCode==0`: `done=true` with a "tests passed" summary. Otherwise the failure is classified (`failure_classifier.py`). If a test ran and failed an assertion (no `error`, not OOM-killed) the code under test is the likely culprit, so it sends `done=true` straight away with a report and a suggested patch instead of regenerating the test. Anything else (the test could not run, or the log is ambiguous) generates another test from the logs/error (plus similar past failures from the vector store) and sends `done=false`. On the failed round that reaches `MAX_TEST_PATCHING_ATTEMPTS` (the point where Go would reject another test) it instead sends `done=true` with a report and a suggested patch |
| `close` | workflow closed | sends a callback with `done=true` (Go drops it: the workflow has already stopped) |
| `init` | permitted by Go configuration | indexes `changedFiles` in the vector store (Go never sends it yet) |
| `seed` | not currently supported | neither side lists this as an accepted job type |

Python clones the PR commit itself to build repository context. The URL is
`GITHUB_REPOSITORY_URL` (the same variable the orchestrator reads) or, if
unset, `https://github.com/<repoFullName>/<repoName>.git`. `changedFiles` (minus
`.git/` entries) only decides which files are read first when the context is
truncated, and which files get indexed.

The generated test's path must be a new file with a source extension inside a
directory that already exists in the repository (`tests/generated/` is preferred
when present), because `InsertTests` cannot create directories.

Example payloads shared by both sides live in
`ai_engine/tests/contract_samples/*.json`; the Python tests verify the AI engine
parses and produces exactly these.

---

## 2. AI Engine → Orchestrator (callback)

**Route:** `POST <ORCHESTRATOR_URL>/aiengine`

**Auth:** `HMAC-Signature-256` header, same scheme as above, signed with
the same `INTERNAL_SECRET` (called `ai_engine_secret` on the Python side —
confirm these resolve to the same value).

**Body:** `AIEngineResponse`, with lower-camel JSON keys exactly as Go
defines them.

| Field | Type | Notes |
|---|---|---|
| `wfid` | int | correlates back to the originating workflow |
| `pullRequest` | PullRequest | must be the PR exactly as received in the request: Go drops responses whose PR differs by value (`workflow.go`, `run_tests`) |
| `testCmd` | `[]string` | command used to run generated tests |
| `tests` | `[]FileDiff` | `{"path", "contents"}` objects, `contents` base64 (Go's `[]byte`); empty when `done` |
| `done` | bool | if true, no more test-authoring rounds |
| `summary` | string | required when `done`. **Must be the JSON body for GitHub's create-comment API**, i.e. `{"body": "<markdown>"}`: `PostSummaryComment` sends it verbatim as the request body |

**Response:** `200 OK` is returned by the orchestrator after accepting and
queueing the callback. Other validation failures return a non-`200` response.
The Python client retries only when the orchestrator was definitely not reached
(connection errors, 5xx), with exponential backoff, and never after a read timeout
(the callback may already be queued, and a repeat would run the tests twice).

**Delivery guarantee:** none beyond the connection-level retries above: plain
HTTP, no broker, no replay after the AI engine gives up.

---

## 3. Shared type: `PullRequest`

| Field | JSON key | Notes |
|---|---|---|
| `RepoName` | `repoName` | repository name |
| `Owner` | `repoFullName` | repository owner/login despite the key name |
| `Number` | `number` | |
| `Action` | `action` | GitHub PR action string |
| `Branch` | `branch` | head ref |
| `Title` / `Body` | `title` / `body` | |
| `HeadSHA` / `BaseSHA` | `headsha` / `basesha` | |
| `Merged` | `merged` | |
| `CommentsURL` | `url` | |

---

## 4. Known implementation inconsistencies

The Python service follows Go's wire format (types, keys, job types). Remaining
gaps are on the orchestrator side:

- The shared secret is `INTERNAL_SECRET` on both sides; Python maps it to
  `ai_engine_secret`. Deployment must provide the same value to both services.
- Python reads the GitHub token from `GITHUB_TOKEN` (also accepts the older
  `GITHUB_PAT`) and the repository from `GITHUB_REPOSITORY_URL`, matching the
  orchestrator's variable names.
- `InsertTests` does not create missing parent directories, so the AI engine
  only places tests in directories that already exist (`tests/generated/` when
  present). An `os.MkdirAll` on the Go side would let it always use `tests/generated/`.
- The Python service has no way to report a failure (for example Gemini or
  clone errors) to Go: `AIEngineResponse` has no error field, so it only logs
  them and the workflow waits until it is cancelled. Adding an `error` field
  (or agreeing on a convention) is a decision for both sides.
- Go posts `summary` verbatim to GitHub (see section 2); if `PostSummaryComment`
  ever starts wrapping it itself, the AI engine's `summary.github_comment` must
  change in the same commit.

---
