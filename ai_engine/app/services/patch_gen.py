"""Phase 4: Patch Generator.

Sends the RAG context window to Google Gemini and extracts the resulting
unified diff. The patch is a *suggestion* shown to the developer in the PR
comment; it is never applied automatically.

The model is instructed to fix only the failing logic, output only the diff,
and avoid new imports unless strictly necessary.
"""

from __future__ import annotations

import re

from google import genai

from app.core.config import settings

_MAX_ATTEMPTS = 2
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.MULTILINE)
# Every line of a unified diff starts with one of these (blank lines are context
# lines whose trailing space was stripped).
_DIFF_LINE_PREFIXES = (
    " ", "+", "-", "@@", "\\", "diff --git ", "index ", "new file", "deleted file",
    "old mode", "new mode", "similarity", "rename ",
)


def _strip_code_fence(raw: str) -> str:
    return re.sub(r"^```(?:diff|patch)?[ \t]*\n|\n?```\s*$", "", raw.strip(), flags=re.IGNORECASE)


def _clean_path(header_line: str) -> str:
    path = header_line[4:].split("\t")[0].strip()
    return path[2:] if path.startswith(("a/", "b/")) else path


def extract_diff(raw: str) -> str:
    """Return the unified diff inside a model answer ("" if there isn't one)."""
    text = _strip_code_fence(raw)
    start = re.search(r"^(?:diff --git |--- )", text, re.MULTILINE)
    if not start:
        return ""
    diff = text[start.start():].rstrip()
    # Drop prose the model may have appended after the last hunk line.
    kept: list[str] = []
    for line in diff.splitlines():
        if kept and line and not line.startswith(_DIFF_LINE_PREFIXES):
            break
        kept.append(line)
    return "\n".join(kept) + "\n"


def diff_problem(diff: str) -> str | None:
    """Why *diff* is not a usable unified diff, or None."""
    if not diff:
        return "no unified diff was found"
    lines = diff.splitlines()
    old = [l for l in lines if l.startswith("--- ")]
    new = [l for l in lines if l.startswith("+++ ")]
    if not old or len(old) != len(new) or not _HUNK_RE.search(diff):
        return "it must contain ---/+++ file headers and @@ hunks"
    for header in old + new:
        path = _clean_path(header)
        if path == "/dev/null":
            continue
        if path.startswith("/") or ".." in path.split("/") or ".git" in path.split("/"):
            return f"unsafe file path {path!r}"
    return None


def generate_patch(context_window: str, failing_code: str, error_logs: str) -> str:
    """Ask Gemini for a unified diff that fixes the failure.

    Raises RuntimeError when no valid diff could be produced.
    """
    if not settings.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY is required for patch generation")

    prompt = f"""
You are fixing a failing test run in a pull request.
Return ONLY a unified diff (--- a/file, +++ b/file, @@ hunks), no prose and no code fences.

Rules:
- Fix only the failing assertion/logic; do not rewrite unrelated code.
- Do not introduce new imports unless strictly necessary.
- Only touch files that appear in the source below, using their exact relative paths.

Failure context:
{context_window}

Source files:
{failing_code}

Raw error output:
{error_logs}
"""
    client = genai.Client(api_key=settings.gemini_api_key)
    problem = ""
    for _ in range(_MAX_ATTEMPTS):
        attempt_prompt = prompt
        if problem:
            attempt_prompt += f"\nYour previous answer was rejected: {problem}.\nReturn the corrected diff only.\n"
        response = client.models.generate_content(model=settings.gemini_model, contents=attempt_prompt)
        diff = extract_diff(response.text or "")
        problem = diff_problem(diff)
        if problem is None:
            return diff
    raise RuntimeError(f"Gemini returned an invalid patch: {problem}")
