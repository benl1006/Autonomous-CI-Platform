"""Generate an initial regression test from a checked-out PR context."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator
import base64

from google import genai

from app.core.config import settings


@contextmanager
def _checkout_repository(repo_url: str, head_sha: str) -> Iterator[Path]:
    """Fetch one immutable PR commit into a temporary directory."""
    if not repo_url:
        raise RuntimeError("RepoUrl is required for initial PR test generation")
    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", head_sha):
        raise RuntimeError("PullRequest.headsha must be a valid commit SHA")

    path = Path(tempfile.mkdtemp(prefix="ai-pr-"))
    env = os.environ.copy()
    if settings.github_pat:
        auth = base64.b64encode(f":{settings.github_pat}".encode()).decode()
        env.update(
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {auth}",
            }
        )
    try:
        commands = [
            ["git", "init", str(path)],
            ["git", "-C", str(path), "remote", "add", "origin", repo_url],
            ["git", "-C", str(path), "fetch", "--depth", "1", "origin", head_sha],
            ["git", "-C", str(path), "checkout", "--detach", "FETCH_HEAD"],
        ]
        try:
            for command in commands:
                subprocess.run(command, check=True, capture_output=True, text=True, env=env, timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            detail = (getattr(exc, "stderr", None) or "").strip()[-300:]
            if settings.github_pat:
                detail = detail.replace(settings.github_pat, "***")
            raise RuntimeError(f"Failed to clone the PR commit for test generation: {detail or exc}") from exc
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


_SOURCE_SUFFIXES = {
    ".py", ".go", ".js", ".jsx", ".ts", ".tsx", ".java", ".rs", ".rb", ".php", ".cs",
}
_CONTEXT_SUFFIXES = _SOURCE_SUFFIXES | {".json", ".toml", ".yaml", ".yml", ".md"}
_MAX_GEMINI_ATTEMPTS = 2


def _tracked_files(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.stdout.splitlines()


def _repository_context(
    root: Path,
    max_bytes: int = 1_000_000,
    priority_paths: Iterable[str] = (),
) -> str:
    """Read tracked source/config files from the local PR checkout for Gemini.

    ``priority_paths`` (the PR's changed files) are read first so they survive
    the byte cap on large repositories.
    """
    tracked = _tracked_files(root)
    priority = {p for p in priority_paths if not p.startswith(".git/")}
    ordered = [n for n in tracked if n in priority] + [n for n in tracked if n not in priority]

    chunks: list[str] = []
    total = 0
    for relative_name in ordered:
        path = root / relative_name
        if path.suffix.lower() not in _CONTEXT_SUFFIXES and path.name not in {"Dockerfile", "Makefile"}:
            continue
        try:
            content = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in content:
            continue
        remaining = max_bytes - total
        if remaining <= 0:
            break
        content = content[:remaining]
        chunks.append(f"\n--- {relative_name} ---\n{content.decode(errors='replace')}\n")
        total += len(content)
    return "".join(chunks)


def load_repository_context(repo_url: str, head_sha: str, priority_paths: Iterable[str] = ()) -> str:
    """Clone the PR commit and return its source/config files as prompt context."""
    with _checkout_repository(repo_url, head_sha) as repository:
        return _repository_context(repository, priority_paths=priority_paths)


def _existing_dirs(tracked: list[str]) -> set[str]:
    """Every directory that exists in the checkout ("" is the repository root)."""
    dirs = {""}
    for name in tracked:
        parent = PurePosixPath(name).parent
        while str(parent) != ".":
            dirs.add(str(parent))
            parent = parent.parent
    return dirs


def _package_problem(result: object, tracked: set[str], existing_dirs: set[str]) -> str | None:
    """Why a Gemini answer can't be used, or None if it is a safe, insertable test package."""
    if not isinstance(result, dict):
        return "the answer must be a JSON object"
    test_name = result.get("test_name")
    test_cmd = result.get("test_cmd")
    test_code = result.get("test_code")

    if not isinstance(test_name, str) or not test_name:
        return "test_name must be a non-empty string"
    path = PurePosixPath(test_name)
    if "\\" in test_name or path.is_absolute() or any(part in {"", ".", "..", ".git"} for part in test_name.split("/")):
        return "test_name must be a clean relative path inside the repository"
    if path.suffix.lower() not in _SOURCE_SUFFIXES:
        return f"test_name must end in a source file extension ({', '.join(sorted(_SOURCE_SUFFIXES))})"
    if test_name in tracked:
        return "test_name must be a new file; it would overwrite an existing repository file"
    # The orchestrator writes the file with os.Create, which cannot create directories.
    if str(path.parent) != "." and str(path.parent) not in existing_dirs:
        return f"directory {str(path.parent)!r} does not exist in the repository; use an existing directory"
    if not isinstance(test_cmd, list) or not test_cmd or not all(isinstance(i, str) and i for i in test_cmd):
        return "test_cmd must be a non-empty array of non-empty strings"
    if not isinstance(test_code, str) or not test_code.strip():
        return "test_code must be a non-empty string"
    return None


def _strip_code_fence(raw: str) -> str:
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)


def generate_initial_test(
    repo_url: str,
    head_sha: str,
    pull_request: dict,
    failure_log: str = "",
    *,
    priority_paths: Iterable[str] = (),
    history: str = "",
) -> dict[str, str | list[str]]:
    """Ask Gemini for one executable test file and its command.

    ``priority_paths`` are the PR's changed files (read first when the context
    is truncated) and ``history`` is retrieved context about similar past failures.
    """
    if not settings.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY is required for initial PR test generation")

    with _checkout_repository(repo_url, head_sha) as repository:
        repo_context = _repository_context(repository, priority_paths=priority_paths)
        tracked = _tracked_files(repository)
    existing_dirs = _existing_dirs(tracked)
    directory_listing = "\n".join(sorted(d for d in existing_dirs if d)[:200]) or "(repository root only)"

    prompt = f"""
You are generating a regression test for a pull request.
Return JSON only with exactly these keys:
  test_name: relative path of the new test file
  test_cmd: array of command strings that runs only this generated test
  test_code: complete test file contents

Rules:
- Use the repository's existing language, test framework, and import paths.
- Test behavior changed or introduced by the pull request, not the AI platform.
- Do not modify application files or require network access.
- Keep the test deterministic and self-contained.
- If a previous test failed, fix the test only when it could not run (wrong import, path,
  command or syntax). Never weaken or remove an assertion to make it pass: a failing
  assertion means the code is wrong, not the test.
- Use pytest when the repository is Python; otherwise use the repository's existing test runner.
- test_name must be a new file with a source file extension, inside a directory from the
  list below (or the repository root). Directories cannot be created, so prefer
  tests/generated/ when it is listed.

Existing directories:
{directory_listing}

Pull request:
{json.dumps(pull_request, indent=2)}

Repository context:
{repo_context}

Similar past incidents (may be empty):
{history}

Previous test failure (empty for the first test):
{failure_log}
"""
    client = genai.Client(api_key=settings.gemini_api_key)
    tracked_files = set(tracked)
    problem = ""
    for _ in range(_MAX_GEMINI_ATTEMPTS):
        attempt_prompt = prompt
        if problem:
            attempt_prompt += f"\nYour previous answer was rejected: {problem}.\nReturn corrected JSON only.\n"
        response = client.models.generate_content(model=settings.gemini_model, contents=attempt_prompt)
        try:
            result = json.loads(_strip_code_fence(response.text or ""))
        except json.JSONDecodeError:
            problem = "it was not valid JSON"
            continue
        problem = _package_problem(result, tracked_files, existing_dirs)
        if problem is None:
            return {
                "test_name": result["test_name"],
                "test_cmd": result["test_cmd"],
                "test_code": result["test_code"],
            }
    raise RuntimeError(f"Gemini returned an invalid initial test package: {problem}")
