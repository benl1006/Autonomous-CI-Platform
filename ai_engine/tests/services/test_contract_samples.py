"""The JSON files in tests/contract_samples are the wire format shared with the Go
orchestrator (types.AIEngineRequest / types.AIEngineResponse). Go-side tests can
load the same files; these tests keep the Python side from drifting from them.
"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.core.config import settings
from app.main import JobRequest
from app.services import orchestrator_client, summary

SAMPLES = Path(__file__).resolve().parents[1] / "contract_samples"


def _sample(name):
    return json.loads((SAMPLES / name).read_text())


def _sent_body(monkeypatch, **kwargs):
    sent = {}

    async def fake_post(self, url, *, content, headers):
        sent["body"] = json.loads(content)
        return httpx.Response(200)

    monkeypatch.setattr(settings, "ai_engine_secret", "test-secret")
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    asyncio.run(orchestrator_client.send_response(**kwargs))
    return sent["body"]


@pytest.mark.parametrize("name", ["request_open.json", "request_test_results_failed.json"])
def test_go_request_samples_parse_and_the_pull_request_round_trips(name):
    sample = _sample(name)

    request = JobRequest.model_validate_json(json.dumps(sample))

    assert request.wfid == sample["wfid"]
    assert request.pull_request.model_dump(by_alias=True) == sample["pullRequest"]


def test_run_tests_response_sample_is_what_the_ai_engine_sends(monkeypatch):
    pr = _sample("request_open.json")["pullRequest"]

    body = _sent_body(
        monkeypatch,
        wfid=7,
        pull_request=pr,
        done=False,
        tests=[("tests/generated/test_pr.py", b"def test_pr():\n    assert True\n")],
        test_cmd=["pytest", "tests/generated/test_pr.py"],
    )

    assert body == _sample("response_run_tests.json")


def test_done_response_sample_is_what_the_ai_engine_sends(monkeypatch):
    pr = _sample("request_open.json")["pullRequest"]

    body = _sent_body(monkeypatch, wfid=7, pull_request=pr, done=True, summary=summary.tests_passed(7))

    assert body == _sample("response_done.json")
    assert json.loads(body["summary"]) == {"body": "### Automated test generation\n\nGenerated tests passed on PR #7."}
