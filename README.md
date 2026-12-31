# Autonomous-CI-Platform

## Notes
- Dockerfile is supplied by the user.
- Fake .env variables are supplied by the user at internal\config\test-env-vars.txt
- Linter files are supplied by the user and are run if they exist.
- May lose closed pull requests.
- Always run the orchestrator from ".\orchestrator".

## Internal Contract

The full orchestrator ↔ AI engine contract (wire format, job types, retries, known gaps) is in
[docs/contract.md](docs/contract.md). Example payloads shared by both sides are in
`ai_engine/tests/contract_samples/`; the Go types are the source of truth.

### Orchestrator -> AI Engine
`POST` to `AI_ENGINE_URL` with the headers `HMAC-Signature-256` (HMAC-SHA256 of the body, signed with
`INTERNAL_SECRET`) and `Job-Type`, one of:
- open:         Start a workflow when a pr opens.
- close:        Pull request has been closed. Merge is unspecified.
- test_results: Results of the last test run (or `error` if the workflow failed before running).
- edit:         Update pr information.
- sync:         Update branch head.
- init:         Reserved (indexes the sent files; the orchestrator does not send it yet).

The body is a `types.AIEngineRequest` serialized with its lower-camel JSON tags:
`wfid`, `pullRequest`, `changedFiles`, `testResults`, `error`.

### AI Engine -> Orchestrator
`POST` to `<orchestrator>/aiengine` with `HMAC-Signature-256`. The body is a `types.AIEngineResponse`:
`wfid`, `pullRequest` (echoed back exactly as received), `testCmd`, `tests` (`[{path, contents}]`,
contents base64), `done` and `summary`. When `done` is true, `summary` is posted verbatim to GitHub's
create-comment API, so it must be the JSON object `{"body": "<markdown>"}`.

## AI Engine

Each pull request runs a loop: `open` generates a regression test, the orchestrator runs it and sends
`test_results`, and a test that could not run produces the next test (using similar past failures from the
vector store as context). A test that ran and failed an assertion points at the code under test, so the AI
engine stops there instead of regenerating it (`failure_classifier.py`). Either way, on that failure, or on
the last allowed round (`MAX_TEST_PATCHING_ATTEMPTS`, the same value as the orchestrator's), it sends a
failure report with a suggested patch (never applied) instead of another test.

Configuration uses the orchestrator's variable names where they overlap. See `ai_engine/.env.example`:
`INTERNAL_SECRET`, `GITHUB_TOKEN`, `GITHUB_REPOSITORY_URL`, `MAX_TEST_PATCHING_ATTEMPTS`, plus
`GEMINI_API_KEY`, `GEMINI_MODEL` and `ALLOW_FIXTURE_WRITES`.

Tests and checks:
- `cd ai_engine && pytest` runs the Python tests; single files work too.
- `cd orchestrator && go test ./...` runs the Go tests; `make test` runs both.
- `make smoke-ai REPO_URL=<git url>` plays the orchestrator against a running ai-service with a real
  `GEMINI_API_KEY` (see `ai_engine/tools/smoke_check.py`).

## Configurable Environment Variables
```go
WsDir string

OrchRootDir                 string
Port                        string = "8080"
GithubToken                 string
RepositoryUrl               string
GithubSecret                string
InternalSecret              string
AIEngineURL                 string = "http://localhost:8000"
AiEngineRequestTimeout      int    = 5   // seconds
ServerShutdownTimeout       int    = 30  // seconds
ReadHeaderTimeout           int    = 2   // seconds
WriteTimeout                int    = 5   // seconds
ContainerTimeout            int    = 10  // minutes
AIEngineRequestCloseTimeout int    = 10  // seconds
DockerStartTimeout          int    = 10  // seconds
ContainerMemoryCap          int    = 512 // MB
MaxTestPatchingAttempts     int    = 10
TestingEnvSlice             []string
```