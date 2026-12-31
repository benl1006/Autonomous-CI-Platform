from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import settings
from app.services.failure_classifier import is_assertion_failure
from app.tasks.workers import analyze_log, celery_app

logger = logging.getLogger(__name__)


class AnalyzeRequest(BaseModel):
    """Incoming payload for log analysis requests."""

    raw_log: str = Field(..., min_length=1)
    source: Literal["ci", "user"] = "ci"


class ParsedLogResponse(BaseModel):
    """User-facing structured log analysis response."""

    error_type: str
    failing_test: str
    stack_trace_lines: list[str]
    error_signature: str
    language: Literal["python", "node", "go", "java", "rust", "unknown"]
    framework: str
    confidence: float
    root_cause_message: str
    parser_version: str
    fallback_reason: str


class GenerateTestsRequest(BaseModel):
    """Incoming payload for test-generation requests."""

    raw_log: str = Field(..., min_length=1)
    source: Literal["ci", "user"] = "ci"
    fixture_name: str | None = Field(None, min_length=1, max_length=80)


class GeneratedTestsResponse(BaseModel):
    """Response returned by POST /generate-tests."""

    fixture_slug: str
    expected_json: dict
    metadata_json: dict
    test_stub: str
    documentation: str
    saved_to_disk: bool
    fixture_path: str


class AnalyzeAcceptedResponse(BaseModel):
    """Acknowledgement returned when analysis is accepted."""

    job_id: str
    status: Literal["accepted"]


class AnalyzeResultResponse(BaseModel):
    """Result payload returned for completed analysis jobs."""

    job_id: str
    status: Literal["completed"]
    result: ParsedLogResponse


def _config_problems() -> list[str]:
    """Settings the orchestrator workflow cannot work without."""
    problems = []
    if not settings.ai_engine_secret:
        problems.append("INTERNAL_SECRET is not set: every orchestrator request will be rejected with 401")
    if not settings.gemini_api_key:
        problems.append("GEMINI_API_KEY is not set: test and patch generation will fail")
    if not settings.github_repository_url:
        problems.append(
            "GITHUB_REPOSITORY_URL is not set: the repository URL is derived from each pull request "
            "(github.com only)"
        )
    return problems


@asynccontextmanager
async def lifespan(_: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for problem in _config_problems():
        logger.error("Configuration problem: %s", problem)
    yield


app = FastAPI(
    title="AI Engine",
    description="AI/Data Processing service for the Self-Healing CI/CD Platform",
    version="0.1.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Job endpoint — called by the Go orchestrator with a Job-Type header
# ---------------------------------------------------------------------------

# Same set the orchestrator permits in config.AiEngineRequestJobTypes.
VALID_JOB_TYPES = frozenset({"open", "close", "test_results", "edit", "sync", "init"})


def _verify_hmac(body: bytes, signature: str) -> bool:
    """Check body against the HMAC-Signature-256 header the orchestrator sends."""
    if not settings.ai_engine_secret:
        # An empty key makes every signature forgeable, so refuse all requests.
        logger.error("INTERNAL_SECRET is not set; rejecting orchestrator request")
        return False
    if not signature:
        return False
    expected = hmac.new(settings.ai_engine_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


class _PullRequest(BaseModel):
    """Mirrors Go's types.PullRequest, including its JSON keys.

    Unknown keys are kept so the PR can be echoed back to the orchestrator
    unchanged; it drops any response whose PR differs from the workflow's.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    repo_name: str = Field("", alias="repoName")
    owner: str = Field("", alias="repoFullName")  # Go stores the owner login under this key
    number: int = 0
    action: str = ""
    branch: str = ""
    title: str = ""
    body: str = ""
    head_sha: str = Field("", alias="headsha")
    base_sha: str = Field("", alias="basesha")
    merged: bool = False
    comments_url: str = Field("", alias="url")


class _FileDiff(BaseModel):
    """Mirrors Go's types.FileDiff; contents is base64 (Go's []byte)."""

    path: str
    contents: str | None = None


class _TestResults(BaseModel):
    """Mirrors Go's types.TestResults."""

    model_config = ConfigDict(populate_by_name=True)

    stdout: str = ""
    stderr: str = ""
    start_time: str = Field("", alias="startTime")
    end_time: str = Field("", alias="endTime")
    errors: str = ""
    status: str = ""
    oom_killed: bool = Field(False, alias="oomKilled")
    exit_code: int = Field(0, alias="exitCode")


class JobRequest(BaseModel):
    """Mirrors Go's types.AIEngineRequest, including its JSON keys.

    Go marshals nil slices as null, so changedFiles may be null.
    """

    model_config = ConfigDict(populate_by_name=True)

    wfid: int
    pull_request: _PullRequest = Field(default_factory=_PullRequest, alias="pullRequest")
    changed_files: list[_FileDiff] | None = Field(None, alias="changedFiles")
    test_results: _TestResults = Field(default_factory=_TestResults, alias="testResults")
    error: str = ""  # workflow failed before the test container ran


def _repository_url(pr: _PullRequest) -> str:
    """Repository to clone: the configured URL the orchestrator also uses, else derived from the PR."""
    if settings.github_repository_url:
        return settings.github_repository_url
    if pr.owner and pr.repo_name:
        return f"https://github.com/{pr.owner}/{pr.repo_name}.git"
    return ""


# Failed test rounds per workflow. The orchestrator stops accepting generated tests
# after MAX_TEST_PATCHING_ATTEMPTS, and resets its own count on open/edit/sync.
# In-memory, so it assumes a single AI engine process (restarts just reset it).
_failed_rounds: dict[int, int] = {}


def _priority_paths(payload: JobRequest) -> list[str]:
    """Changed files the orchestrator sent, minus its stray .git entries."""
    return [f.path for f in payload.changed_files or [] if not f.path.startswith(".git/")]


async def _send_generated_test(payload: JobRequest, failure_log: str = "") -> None:
    """Generate a test for the PR and send it to the orchestrator to run."""
    from app.services import orchestrator_client, rag_context
    from app.services.repo_test_gen import generate_initial_test

    pr = payload.pull_request
    pr_dict = pr.model_dump(by_alias=True)
    history = await rag_context.retrieve_history(failure_log)
    # Cloning and the Gemini call are blocking; keep them off the event loop.
    package = await asyncio.to_thread(
        generate_initial_test,
        _repository_url(pr),
        pr.head_sha,
        pr_dict,
        failure_log=failure_log,
        priority_paths=_priority_paths(payload),
        history=history,
    )
    await orchestrator_client.send_response(
        payload.wfid,
        pr_dict,
        done=False,
        tests=[(package["test_name"], package["test_code"].encode())],
        test_cmd=package["test_cmd"],
    )


async def _send_final_summary(
    payload: JobRequest, failure_log: str, rounds: int, assertion_failed: bool = False
) -> None:
    """Stop generating tests: report the failure with a suggested patch.

    Used when a test failed an assertion (the code is the likely culprit) or when the
    last allowed round failed.
    """
    from app.services import orchestrator_client, patch_gen, rag_context, summary
    from app.services.repo_test_gen import load_repository_context

    pr = payload.pull_request
    patch = None
    try:
        source = await asyncio.to_thread(
            load_repository_context, _repository_url(pr), pr.head_sha, _priority_paths(payload)
        )
        context = await rag_context.build_context(failure_log)
        patch = await asyncio.to_thread(patch_gen.generate_patch, context, source, failure_log)
    except Exception:
        logger.exception("Could not generate a patch suggestion for wfid=%s", payload.wfid)
    await orchestrator_client.send_response(
        payload.wfid,
        pr.model_dump(by_alias=True),
        done=True,
        summary=summary.tests_still_failing(pr.number, rounds, failure_log, patch, assertion_failed),
    )


async def _handle_job(job_type: str, payload: JobRequest) -> None:
    from app.services import orchestrator_client, rag_context, summary

    pr = payload.pull_request
    pr_dict = pr.model_dump(by_alias=True)
    wfid = payload.wfid

    if job_type == "open":
        _failed_rounds.pop(wfid, None)
        await _send_generated_test(payload)
        # Seeding the vector store is slow and optional, so it runs after the callback.
        await rag_context.index_files(payload.changed_files)
        return

    if job_type in {"edit", "sync"}:
        _failed_rounds.pop(wfid, None)
        return

    if job_type == "init":
        await rag_context.index_files(payload.changed_files)
        return

    if job_type == "close":
        _failed_rounds.pop(wfid, None)
        await orchestrator_client.send_response(
            wfid, pr_dict, done=True, summary=summary.workflow_closed(wfid, pr.number)
        )
        return

    # job_type == "test_results"
    results = payload.test_results
    if not payload.error and results.exit_code == 0:
        _failed_rounds.pop(wfid, None)
        await orchestrator_client.send_response(
            wfid, pr_dict, done=True, summary=summary.tests_passed(pr.number)
        )
        return

    failure_log = payload.error or "\n".join(
        filter(None, [results.stdout, results.stderr, results.errors])
    )
    rounds = _failed_rounds.get(wfid, 0) + 1
    _failed_rounds[wfid] = rounds
    # A test that ran and failed an assertion points at the code under test, so
    # regenerating it would only risk hiding the bug: report it right away.
    assertion_failed = not payload.error and not results.oom_killed and is_assertion_failure(failure_log)
    if assertion_failed or rounds >= settings.max_test_patching_attempts:
        _failed_rounds.pop(wfid, None)
        await _send_final_summary(payload, failure_log, rounds, assertion_failed)
    else:
        await _send_generated_test(payload, failure_log)
    # Recorded last so this failure cannot show up as its own "similar incident".
    await rag_context.record_failure(failure_log)


async def _process_job(job_type: str, payload: JobRequest) -> None:
    """Background task: handle one orchestrator job and call back with the result.

    The orchestrator has already received its 200, and its response type has no
    way to carry an error, so failures can only be logged here.
    """
    try:
        await _handle_job(job_type, payload)
    except Exception:
        logger.exception("Job %r for wfid=%s failed; the orchestrator was not notified", job_type, payload.wfid)


@app.post("/")
async def job_handler(request: Request, background_tasks: BackgroundTasks) -> dict:
    """Receive a job from the orchestrator, acknowledge immediately, process in background."""
    job_type = request.headers.get("Job-Type", "")
    if job_type not in VALID_JOB_TYPES:
        raise HTTPException(status_code=400, detail=f"Unknown Job-Type: {job_type!r}")

    body = await request.body()
    if not _verify_hmac(body, request.headers.get("HMAC-Signature-256", "")):
        raise HTTPException(status_code=401, detail="Invalid or missing HMAC-Signature-256")

    try:
        payload = JobRequest.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc

    background_tasks.add_task(_process_job, job_type, payload)
    return {"status": "accepted"}


@app.get("/health")
async def health_check():
    """Liveness probe — returns 200 when the service is running."""
    return {"status": "ok"}


@app.post("/analyze", status_code=202, response_model=AnalyzeAcceptedResponse)
async def analyze(payload: AnalyzeRequest) -> AnalyzeAcceptedResponse:
    """Queue log analysis for a Celery worker and return its task identifier."""
    task = analyze_log.delay(payload.raw_log)
    return AnalyzeAcceptedResponse(job_id=task.id, status="accepted")


@app.get("/result/{job_id}", response_model=AnalyzeResultResponse)
async def get_result(job_id: str) -> AnalyzeResultResponse:
    """Return a completed analysis result from the Celery Redis backend."""
    task = celery_app.AsyncResult(job_id)
    if task.state == "PENDING":
        raise HTTPException(status_code=202, detail="analysis task is still pending")
    if task.state == "FAILURE":
        raise HTTPException(status_code=500, detail="analysis task failed")
    if not task.ready():
        raise HTTPException(status_code=202, detail="analysis task is still running")
    return AnalyzeResultResponse(job_id=job_id, status="completed", result=task.result)


@app.post("/generate-tests", response_model=GeneratedTestsResponse)
async def generate_tests_endpoint(payload: GenerateTestsRequest) -> GeneratedTestsResponse:
    """Analyze a failure log and return a fixture package + pytest stub the user can run immediately."""
    from app.services.fixture_gen import generate_tests

    package = generate_tests(
        payload.raw_log,
        source=payload.source,
        fixture_name=payload.fixture_name,
    )
    return GeneratedTestsResponse(
        fixture_slug=package["fixture_slug"],
        expected_json=package["expected_json"],
        metadata_json=package["metadata_json"],
        test_stub=package["test_stub"],
        documentation=package["documentation"],
        saved_to_disk=package["saved_to_disk"],
        fixture_path=package["fixture_path"],
    )
