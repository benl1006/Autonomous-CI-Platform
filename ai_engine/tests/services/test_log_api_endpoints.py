import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.config import settings
from app.services.log_response import create_log_response


client = TestClient(app)


@pytest.fixture(autouse=True)
def celery_task(monkeypatch):
    job_id = "550e8400-e29b-41d4-a716-446655440000"
    tasks_by_job_id = {}

    def fake_delay(raw_log):
        task = SimpleNamespace(
            id=job_id,
            state="SUCCESS",
            ready=lambda: True,
            result=create_log_response(raw_log),
        )
        tasks_by_job_id[job_id] = task
        return task

    monkeypatch.setattr("app.main.analyze_log.delay", fake_delay)
    monkeypatch.setattr("app.main.celery_app.AsyncResult", lambda requested_job_id: tasks_by_job_id[requested_job_id])
    return tasks_by_job_id


def test_analyze_accepts_log_and_returns_job_id():
    payload = {
        "raw_log": "AssertionError: boom",
        "source": "user",
    }

    response = client.post("/analyze", json=payload)

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "accepted"
    assert isinstance(body["job_id"], str)
    assert len(body["job_id"]) > 10


def test_result_endpoint_returns_user_facing_schema():
    payload = {
        "raw_log": "Traceback (most recent call last):\nAssertionError: divide by zero\n",
        "source": "ci",
    }

    accepted = client.post("/analyze", json=payload)
    job_id = accepted.json()["job_id"]

    result_response = client.get(f"/result/{job_id}")
    assert result_response.status_code == 200

    body = result_response.json()
    assert body["status"] == "completed"
    assert body["job_id"] == job_id

    result = body["result"]
    required_keys = {
        "error_type",
        "failing_test",
        "stack_trace_lines",
        "error_signature",
        "language",
        "framework",
        "confidence",
        "root_cause_message",
        "parser_version",
        "fallback_reason",
    }
    assert required_keys.issubset(set(result.keys()))


def test_result_endpoint_redacts_sensitive_tokens():
    payload = {
        "raw_log": (
            "TypeError: secret=abc123 at /Users/demo/project/file.py "
            "request_id=550e8400-e29b-41d4-a716-446655440000"
        ),
        "source": "user",
    }

    accepted = client.post("/analyze", json=payload)
    job_id = accepted.json()["job_id"]

    result = client.get(f"/result/{job_id}").json()["result"]
    signature = result["error_signature"]

    assert "<secret>" in signature
    assert "<path>" in signature
    assert "<uuid>" in signature


# Bodies exactly as the Go orchestrator serialises types.AIEngineRequest
# (note the lower-camel keys and `null` for nil slices).
GO_PULL_REQUEST = {
    "repoName": "repo",
    "repoFullName": "owner",
    "number": 7,
    "action": "opened",
    "branch": "feat",
    "title": "t",
    "body": "b",
    "headsha": "abc1234",
    "basesha": "def5678",
    "merged": False,
    "url": "http://x/comments",
}
GO_TEST_RESULTS = {
    "stdout": "",
    "stderr": "",
    "startTime": "0001-01-01T00:00:00Z",
    "endTime": "0001-01-01T00:00:00Z",
    "errors": "",
    "status": "",
    "oomKilled": False,
    "exitCode": 0,
}
# A test that could not run (says nothing about the code) vs one that ran and failed an assertion.
BROKEN_TEST_LOG = "ModuleNotFoundError: No module named 'app.missing'"
ASSERTION_LOG = "AssertionError: boom"


def failed_run(stderr):
    return {"testResults": {**GO_TEST_RESULTS, "exitCode": 1, "stderr": stderr}}


def go_request(**overrides):
    request = {
        "wfid": 7,
        "pullRequest": GO_PULL_REQUEST,
        "changedFiles": None,
        "testResults": GO_TEST_RESULTS,
        "error": "",
    }
    request.update(overrides)
    return request


def post_job(job_type, request, secret="test-secret"):
    body = json.dumps(request).encode()
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post(
        "/",
        content=body,
        headers={"Job-Type": job_type, "HMAC-Signature-256": signature},
    )


@pytest.fixture
def orchestrator_calls(monkeypatch):
    """Fake everything external (Gemini, git, vector store, the callback to Go), recording the calls."""
    monkeypatch.setattr(settings, "ai_engine_secret", "test-secret")
    monkeypatch.setattr(settings, "github_repository_url", "")
    monkeypatch.setattr(settings, "max_test_patching_attempts", 10)
    calls = {"generated": [], "responses": [], "recorded": [], "indexed": [], "patches": []}

    def fake_generate_initial_test(repo_url, head_sha, pull_request, failure_log="", **kwargs):
        calls["generated"].append(
            {"repo_url": repo_url, "head_sha": head_sha, "failure_log": failure_log, **kwargs}
        )
        return {
            "test_name": "tests/generated/test_pr.py",
            "test_cmd": ["pytest", "tests/generated/test_pr.py"],
            "test_code": "def test_pr():\n    assert True\n",
        }

    async def fake_send_response(wfid, pull_request, done, **kwargs):
        calls["responses"].append({"wfid": wfid, "pull_request": pull_request, "done": done, **kwargs})

    async def fake_retrieve_history(failure_log):
        return "  [1] type=error_log distance=0.1000\n      AssertionError | old | boom"

    async def fake_record_failure(failure_log):
        calls["recorded"].append(failure_log)

    async def fake_index_files(files):
        calls["indexed"].append(files)

    async def fake_build_context(failure_log, failing_code=""):
        return "[Error Summary]"

    def fake_generate_patch(context_window, failing_code, error_logs):
        calls["patches"].append({"context": context_window, "source": failing_code, "logs": error_logs})
        return "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-bad\n+good\n"

    monkeypatch.setattr("app.services.repo_test_gen.generate_initial_test", fake_generate_initial_test)
    monkeypatch.setattr("app.services.repo_test_gen.load_repository_context", lambda *a, **k: "SOURCE")
    monkeypatch.setattr("app.services.orchestrator_client.send_response", fake_send_response)
    monkeypatch.setattr("app.services.rag_context.retrieve_history", fake_retrieve_history)
    monkeypatch.setattr("app.services.rag_context.record_failure", fake_record_failure)
    monkeypatch.setattr("app.services.rag_context.index_files", fake_index_files)
    monkeypatch.setattr("app.services.rag_context.build_context", fake_build_context)
    monkeypatch.setattr("app.services.patch_gen.generate_patch", fake_generate_patch)
    monkeypatch.setattr("app.main._failed_rounds", {})
    return calls


@pytest.mark.parametrize("job_type", ["open", "close", "test_results", "edit", "sync", "init"])
def test_go_request_is_accepted_for_every_go_job_type(job_type, orchestrator_calls):
    response = post_job(job_type, go_request())

    assert response.status_code == 200
    assert response.json() == {"status": "accepted"}


def test_unknown_job_type_is_rejected(orchestrator_calls):
    assert post_job("seed", go_request()).status_code == 400


def test_open_generates_test_and_echoes_go_pull_request_unchanged(orchestrator_calls):
    post_job("open", go_request())

    # Go drops callbacks whose PR differs by value, so every field must survive.
    (response,) = orchestrator_calls["responses"]
    assert response["pull_request"] == GO_PULL_REQUEST
    assert response["wfid"] == 7
    assert response["done"] is False
    assert response["test_cmd"] == ["pytest", "tests/generated/test_pr.py"]
    assert response["tests"] == [("tests/generated/test_pr.py", b"def test_pr():\n    assert True\n")]
    assert orchestrator_calls["generated"][0]["repo_url"] == "https://github.com/owner/repo.git"
    assert orchestrator_calls["generated"][0]["head_sha"] == "abc1234"


def test_configured_repository_url_wins_over_derived_one(orchestrator_calls, monkeypatch):
    monkeypatch.setattr(settings, "github_repository_url", "https://git.example.com/o/r.git")

    post_job("open", go_request())

    assert orchestrator_calls["generated"][0]["repo_url"] == "https://git.example.com/o/r.git"


def test_passing_test_results_finish_the_workflow(orchestrator_calls):
    post_job("test_results", go_request())

    (response,) = orchestrator_calls["responses"]
    assert response["done"] is True
    # Go posts `summary` verbatim as the body of GitHub's create-comment request.
    assert "passed on PR #7" in json.loads(response["summary"])["body"]
    assert orchestrator_calls["generated"] == []


@pytest.mark.parametrize(
    ("overrides", "expected_in_log"),
    [
        (failed_run(BROKEN_TEST_LOG), BROKEN_TEST_LOG),
        ({"error": "Failed to create test file: no such file or directory"}, "no such file or directory"),
    ],
    ids=["test-could-not-run", "workflow-error"],
)
def test_failed_test_results_trigger_another_generation_round(overrides, expected_in_log, orchestrator_calls):
    post_job("test_results", go_request(**overrides))

    assert expected_in_log in orchestrator_calls["generated"][0]["failure_log"]
    (response,) = orchestrator_calls["responses"]
    assert response["done"] is False
    assert response["pull_request"] == GO_PULL_REQUEST


def test_callback_body_matches_go_ai_engine_response(monkeypatch):
    import asyncio
    import base64

    import httpx

    from app.services import orchestrator_client

    monkeypatch.setattr(settings, "ai_engine_secret", "test-secret")
    sent = {}

    async def fake_post(self, url, *, content, headers):
        sent.update(url=url, content=content, headers=headers)
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    asyncio.run(
        orchestrator_client.send_response(
            7,
            GO_PULL_REQUEST,
            done=False,
            tests=[("tests/generated/test_pr.py", b"def test_pr(): pass")],
            test_cmd=["pytest", "tests/generated/test_pr.py"],
        )
    )

    body = json.loads(sent["content"])
    assert set(body) == {"wfid", "pullRequest", "testCmd", "tests", "done", "summary"}
    assert body["tests"] == [
        {
            "path": "tests/generated/test_pr.py",
            "contents": base64.b64encode(b"def test_pr(): pass").decode(),
        }
    ]
    assert sent["url"].endswith("/aiengine")
    expected_signature = hmac.new(b"test-secret", sent["content"], hashlib.sha256).hexdigest()
    assert sent["headers"]["HMAC-Signature-256"] == expected_signature


def test_requests_are_rejected_when_secret_is_unset(orchestrator_calls, monkeypatch):
    monkeypatch.setattr(settings, "ai_engine_secret", "")

    # An empty key lets anyone compute a valid signature, so this must still fail.
    assert post_job("edit", go_request(), secret="").status_code == 401


def test_open_seeds_the_vector_store_with_the_files_go_sent(orchestrator_calls):
    files = [{"path": "a.py", "contents": "cHJpbnQoMSk="}]

    post_job("open", go_request(changedFiles=files))

    assert [[f.path for f in indexed] for indexed in orchestrator_calls["indexed"]] == [["a.py"]]
    assert orchestrator_calls["generated"][0]["priority_paths"] == ["a.py"]


def test_changed_files_inside_dot_git_are_ignored(orchestrator_calls):
    files = [{"path": ".git/HEAD", "contents": "eA=="}, {"path": "a.py", "contents": "eA=="}]

    post_job("open", go_request(changedFiles=files))

    assert orchestrator_calls["generated"][0]["priority_paths"] == ["a.py"]


def test_failed_round_uses_history_and_records_the_failure(orchestrator_calls):
    post_job("test_results", go_request(**failed_run(BROKEN_TEST_LOG)))

    assert "AssertionError | old | boom" in orchestrator_calls["generated"][0]["history"]
    assert orchestrator_calls["recorded"] == [BROKEN_TEST_LOG]


def test_assertion_failure_is_reported_immediately_instead_of_regenerating_the_test(orchestrator_calls):
    post_job("test_results", go_request(**failed_run(ASSERTION_LOG)))

    # The test ran and failed an assertion: the code is the likely culprit, so a new test
    # could only hide the bug. Go gets the report on the first round.
    (response,) = orchestrator_calls["responses"]
    assert response["done"] is True and "tests" not in response
    body = json.loads(response["summary"])["body"]
    assert "failed an assertion (round 1)" in body
    assert "still failing after" not in body
    assert "+good" in body
    assert orchestrator_calls["generated"] == []
    assert orchestrator_calls["recorded"] == [ASSERTION_LOG]


def test_assertion_failure_resets_the_round_counter(orchestrator_calls, monkeypatch):
    monkeypatch.setattr(settings, "max_test_patching_attempts", 2)

    post_job("test_results", go_request(**failed_run(BROKEN_TEST_LOG)))  # round 1
    post_job("test_results", go_request(**failed_run(ASSERTION_LOG)))  # round 2: report
    post_job("test_results", go_request(**failed_run(BROKEN_TEST_LOG)))  # new run: round 1 again

    assert [r["done"] for r in orchestrator_calls["responses"]] == [False, True, False]


def test_workflow_error_is_never_treated_as_an_assertion_failure(orchestrator_calls):
    post_job("test_results", go_request(error=ASSERTION_LOG))

    (response,) = orchestrator_calls["responses"]
    assert response["done"] is False


def test_last_allowed_round_sends_a_summary_with_a_suggested_patch(orchestrator_calls, monkeypatch):
    monkeypatch.setattr(settings, "max_test_patching_attempts", 2)
    failing = go_request(**failed_run(BROKEN_TEST_LOG))

    post_job("test_results", failing)  # round 1: another test
    post_job("test_results", failing)  # round 2 == limit: Go would reject a third test

    first, final = orchestrator_calls["responses"]
    assert first["done"] is False
    assert final["done"] is True and "tests" not in final
    body = json.loads(final["summary"])["body"]
    assert "after 2 rounds" in body and "+good" in body and "```diff" in body
    assert orchestrator_calls["patches"][0]["source"] == "SOURCE"
    assert len(orchestrator_calls["generated"]) == 1


def test_round_counter_restarts_when_go_restarts_the_workflow(orchestrator_calls, monkeypatch):
    monkeypatch.setattr(settings, "max_test_patching_attempts", 2)
    failing = go_request(testResults={**GO_TEST_RESULTS, "exitCode": 1, "stderr": "boom"})

    post_job("test_results", failing)
    post_job("sync", go_request())  # Go resets its attempt count on sync
    post_job("test_results", failing)

    assert [r["done"] for r in orchestrator_calls["responses"]] == [False, False]


def test_final_summary_still_sent_when_patch_generation_fails(orchestrator_calls, monkeypatch):
    monkeypatch.setattr(settings, "max_test_patching_attempts", 1)

    def broken(*args, **kwargs):
        raise RuntimeError("Gemini returned an invalid patch")

    monkeypatch.setattr("app.services.patch_gen.generate_patch", broken)

    post_job("test_results", go_request(error="Failed to insert tests"))

    (final,) = orchestrator_calls["responses"]
    assert final["done"] is True
    assert "No patch suggestion could be generated" in json.loads(final["summary"])["body"]


def test_job_failure_is_logged_and_does_not_crash_the_request(orchestrator_calls, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("clone failed")

    monkeypatch.setattr("app.services.repo_test_gen.generate_initial_test", broken)

    response = post_job("open", go_request())

    assert response.status_code == 200
    assert orchestrator_calls["responses"] == []
    assert "the orchestrator was not notified" in caplog.text


def _callback_transport(monkeypatch, outcomes):
    """Make send_response's HTTP calls pop `outcomes` (an Exception to raise or a status code)."""
    import httpx

    from app.services import orchestrator_client

    monkeypatch.setattr(settings, "ai_engine_secret", "test-secret")
    monkeypatch.setattr(orchestrator_client, "_BACKOFF_SECONDS", 0)
    attempts = []

    async def fake_post(self, url, *, content, headers):
        attempts.append(url)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(outcome, text="nope")

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return attempts


def _send(**kwargs):
    import asyncio

    from app.services import orchestrator_client

    return asyncio.run(orchestrator_client.send_response(7, GO_PULL_REQUEST, done=True, summary="s"))


def test_callback_is_retried_while_the_orchestrator_is_unreachable(monkeypatch):
    import httpx

    attempts = _callback_transport(monkeypatch, [httpx.ConnectError("down"), httpx.ConnectError("down"), 200])

    assert _send() is True
    assert len(attempts) == 3


@pytest.mark.parametrize(
    ("outcomes", "expected_attempts"),
    [
        ([415], 1),  # Go rejected the body; resending it cannot help
        ([401], 1),
        ([503, 503, 503, 503], 4),  # still failing after every attempt
    ],
)
def test_callback_gives_up_without_pointless_retries(monkeypatch, outcomes, expected_attempts):
    attempts = _callback_transport(monkeypatch, list(outcomes))

    assert _send() is False
    assert len(attempts) == expected_attempts


def test_callback_is_not_retried_after_a_read_timeout(monkeypatch):
    import httpx

    # The orchestrator may already have queued it; a retry could run the tests twice.
    attempts = _callback_transport(monkeypatch, [httpx.ReadTimeout("slow")])

    assert _send() is False
    assert len(attempts) == 1


def test_startup_reports_missing_configuration(monkeypatch):
    from app.main import _config_problems

    monkeypatch.setattr(settings, "ai_engine_secret", "")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "github_repository_url", "")

    problems = " ".join(_config_problems())

    assert "INTERNAL_SECRET" in problems and "GEMINI_API_KEY" in problems and "GITHUB_REPOSITORY_URL" in problems


@pytest.fixture
def fixtures_root(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.fixture_gen._FIXTURES_ROOT", tmp_path)
    return tmp_path


def test_generate_tests_does_not_write_into_the_source_tree_by_default(fixtures_root, monkeypatch):
    monkeypatch.setattr(settings, "allow_fixture_writes", False)

    response = client.post("/generate-tests", json={"raw_log": "AssertionError: boom", "fixture_name": "demo"})

    assert response.status_code == 200
    assert response.json()["saved_to_disk"] is False
    assert list(fixtures_root.iterdir()) == []


def test_generate_tests_writes_fixtures_only_when_enabled(fixtures_root, monkeypatch):
    monkeypatch.setattr(settings, "allow_fixture_writes", True)

    response = client.post("/generate-tests", json={"raw_log": "AssertionError: boom", "fixture_name": "demo"})

    assert response.json()["saved_to_disk"] is True
    assert (fixtures_root / "demo" / "expected.json").exists()
