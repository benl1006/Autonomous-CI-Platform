#!/usr/bin/env python3
"""End-to-end smoke check for the AI engine, playing the Go orchestrator's role.

It starts a tiny fake orchestrator that listens for the /aiengine callback, sends
the AI engine a signed `open` request shaped exactly like Go's AIEngineRequest,
and checks the callback it gets back. It uses the real AI engine, git clone and
Gemini, so it needs a running ai-service with a valid GEMINI_API_KEY.

    # ai-service must be started with ORCHESTRATOR_URL pointing at this listener
    # (e.g. http://host.docker.internal:8080 in docker compose) and the same INTERNAL_SECRET.
    INTERNAL_SECRET=... python ai_engine/tools/smoke_check.py \\
        --repo-url https://github.com/<owner>/<repo>.git --failing-round

Standard library only.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Empty, Queue

DEFAULT_PR = {
    "repoName": "smoke",
    "repoFullName": "smoke-owner",
    "number": 1,
    "action": "opened",
    "branch": "smoke",
    "title": "Smoke test PR",
    "body": "",
    "headsha": "",
    "basesha": "",
    "merged": False,
    "url": "http://example.invalid/comments",
}


def sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def go_request(pr: dict, **overrides) -> dict:
    """A request shaped like Go's json.Marshal(types.AIEngineRequest)."""
    request = {
        "wfid": pr["number"],
        "pullRequest": pr,
        "changedFiles": None,
        "testResults": {
            "stdout": "",
            "stderr": "",
            "startTime": "0001-01-01T00:00:00Z",
            "endTime": "0001-01-01T00:00:00Z",
            "errors": "",
            "status": "",
            "oomKilled": False,
            "exitCode": 0,
        },
        "error": "",
    }
    request.update(overrides)
    return request


def listen_for_callbacks(secret: str, port: int, callbacks: Queue) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            valid = hmac.compare_digest(sign(secret, body), self.headers.get("HMAC-Signature-256", ""))
            self.send_response(200 if valid else 401)
            self.end_headers()
            callbacks.put((self.path, valid, body))

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def post_job(ai_url: str, secret: str, job_type: str, request: dict) -> int:
    body = json.dumps(request).encode()
    http_request = urllib.request.Request(
        ai_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Job-Type": job_type,
            "HMAC-Signature-256": sign(secret, body),
        },
    )
    try:
        with urllib.request.urlopen(http_request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        print(f"  AI engine answered {exc.code}: {exc.read().decode()[:300]}")
        return exc.code


def expect_callback(callbacks: Queue, timeout: int, pr: dict) -> dict:
    try:
        path, valid, body = callbacks.get(timeout=timeout)
    except Empty:
        sys.exit(f"FAIL: no callback within {timeout}s (check the ai-service logs)")
    checks = {
        "callback path is /aiengine": path == "/aiengine",
        "HMAC signature is valid": valid,
    }
    try:
        response = json.loads(body)
    except json.JSONDecodeError:
        sys.exit("FAIL: callback body is not JSON")
    checks["pullRequest echoed unchanged (Go compares it by value)"] = response.get("pullRequest") == pr
    checks["only Go's AIEngineResponse keys"] = set(response) == {
        "wfid", "pullRequest", "testCmd", "tests", "done", "summary",
    }
    for name, ok in checks.items():
        print(f"  [{'ok' if ok else 'FAIL'}] {name}")
    if not all(checks.values()):
        sys.exit(f"FAIL: unexpected callback: {body[:500]!r}")
    return response


def show_tests(response: dict) -> None:
    print(f"  done={response['done']} testCmd={response['testCmd']}")
    for file in response["tests"]:
        print(f"  --- {file['path']} ---")
        print("\n".join("  " + line for line in base64.b64decode(file["contents"]).decode().splitlines()))
    if response["summary"]:
        print(f"  summary: {response['summary'][:300]}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ai-url", default="http://localhost:8000/", help="AI engine job endpoint")
    parser.add_argument("--secret", default=os.environ.get("INTERNAL_SECRET", ""), help="shared INTERNAL_SECRET")
    parser.add_argument("--repo-url", default=os.environ.get("GITHUB_REPOSITORY_URL", ""))
    parser.add_argument("--sha", default="", help="commit to test (default: remote HEAD)")
    parser.add_argument("--listen-port", type=int, default=8080, help="port for the fake orchestrator callback")
    parser.add_argument("--timeout", type=int, default=180, help="seconds to wait for each callback")
    parser.add_argument("--failing-round", action="store_true", help="also send a failing test_results job")
    args = parser.parse_args()

    if not args.secret:
        sys.exit("Set INTERNAL_SECRET (or pass --secret); it must match the ai-service's value.")
    sha = args.sha
    if not sha:
        if not args.repo_url:
            sys.exit("Pass --repo-url (or GITHUB_REPOSITORY_URL) so a commit can be resolved.")
        sha = subprocess.check_output(["git", "ls-remote", args.repo_url, "HEAD"], text=True).split()[0]

    pr = {**DEFAULT_PR, "headsha": sha, "basesha": sha}
    callbacks: Queue = Queue()
    server = listen_for_callbacks(args.secret, args.listen_port, callbacks)
    try:
        print(f"1. open  (commit {sha[:10]}) -> ai-service")
        if post_job(args.ai_url, args.secret, "open", go_request(pr)) != 200:
            sys.exit("FAIL: the ai-service did not accept the open job")
        response = expect_callback(callbacks, args.timeout, pr)
        if response["done"] or not response["tests"] or not response["testCmd"]:
            sys.exit("FAIL: expected a callback with a generated test and its command")
        show_tests(response)

        if args.failing_round:
            print("2. test_results (failing) -> ai-service")
            failing = go_request(pr)
            failing["testResults"].update(exitCode=1, status="exited", stderr="AssertionError: smoke failure")
            if post_job(args.ai_url, args.secret, "test_results", failing) != 200:
                sys.exit("FAIL: the ai-service did not accept the test_results job")
            response = expect_callback(callbacks, args.timeout, pr)
            show_tests(response)
        print("PASS")
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
