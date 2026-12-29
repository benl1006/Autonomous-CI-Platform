"""HTTP client for posting AIEngineResponse callbacks back to the orchestrator.

The body mirrors the Go ``types.AIEngineResponse`` struct exactly: lower-camel
keys, ``tests`` as a list of ``{"path", "contents"}`` objects (Go's
``[]FileDiff``), and file contents base64-encoded because Go decodes ``[]byte``
from base64.  ``pullRequest`` must be the PR exactly as the orchestrator sent
it: Go drops any response whose PR differs by value from the workflow's PR.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

_AI_ENGINE_CALLBACK_PATH = "/aiengine"


def _sign(body: bytes) -> str:
    return hmac.new(settings.ai_engine_secret.encode(), body, hashlib.sha256).hexdigest()


async def send_response(
    wfid: int,
    pull_request: dict,
    done: bool,
    *,
    tests: list[tuple[str, bytes]] | None = None,
    test_cmd: list[str] | None = None,
    summary: str = "",
) -> None:
    """POST an AIEngineResponse to the orchestrator /aiengine endpoint.

    ``tests`` is a list of ``(relative_path, contents)`` pairs.
    """
    payload = {
        "wfid": wfid,
        "pullRequest": pull_request,
        "testCmd": test_cmd or [],
        "tests": [
            {"path": path, "contents": base64.b64encode(contents).decode()}
            for path, contents in (tests or [])
        ],
        "done": done,
        "summary": summary,
    }
    body = json.dumps(payload).encode()

    url = f"{settings.orchestrator_url}{_AI_ENGINE_CALLBACK_PATH}"
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            url,
            content=body,
            headers={
                "Content-Type": "application/json",
                "HMAC-Signature-256": _sign(body),
            },
        )
    if resp.status_code != 200:
        logger.error(
            "Orchestrator callback failed: status=%s body=%s",
            resp.status_code,
            resp.text,
        )
