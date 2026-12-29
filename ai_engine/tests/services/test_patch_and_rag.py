import asyncio
import base64
import json
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import patch_gen, rag_context, summary

RAW_FAILURE = "Traceback (most recent call last):\n  File 'a.py', line 1\nAssertionError: boom at /Users/me/secret/a.py\n"


@pytest.fixture
def fake_gemini(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    state = SimpleNamespace(answers=[], prompts=[])

    class FakeClient:
        def __init__(self, api_key):
            self.models = SimpleNamespace(generate_content=self.generate_content)

        def generate_content(self, model, contents):
            state.prompts.append(contents)
            return SimpleNamespace(text=state.answers.pop(0))

    monkeypatch.setattr("app.services.patch_gen.genai.Client", FakeClient)
    return state


GOOD_DIFF = "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"


def test_generate_patch_extracts_the_diff_from_a_chatty_fenced_answer(fake_gemini):
    fake_gemini.answers = [f"Here is the fix:\n```diff\n{GOOD_DIFF}```\nHope this helps!"]

    assert patch_gen.generate_patch("ctx", "src", "logs") == GOOD_DIFF


def test_generate_patch_retries_once_then_gives_up(fake_gemini):
    fake_gemini.answers = ["I can't fix that.", "--- a/../etc/passwd\n+++ b/../etc/passwd\n@@ -1 +1 @@\n-a\n+b\n"]

    with pytest.raises(RuntimeError, match="invalid patch: unsafe file path"):
        patch_gen.generate_patch("ctx", "src", "logs")

    assert "rejected: no unified diff was found" in fake_gemini.prompts[1]


def test_generate_patch_requires_an_api_key(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "")

    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        patch_gen.generate_patch("ctx", "src", "logs")


def test_final_summary_is_a_github_comment_body_without_leaking_paths():
    comment = json.loads(summary.tests_still_failing(7, 3, RAW_FAILURE, GOOD_DIFF))

    assert set(comment) == {"body"}
    assert "after 3 rounds" in comment["body"]
    assert "+    return a + b" in comment["body"]
    assert "/Users/me/secret" not in comment["body"]


def test_index_files_skips_git_internals_binaries_and_non_source():
    def file(path, data):
        return SimpleNamespace(path=path, contents=base64.b64encode(data).decode())

    indexable = rag_context._indexable(
        [
            file(".git/config", b"x"),
            file("logo.png", b"x"),
            file("blob.py", b"\x00\x01"),
            file("main.py", b"print(1)"),
            SimpleNamespace(path="empty.py", contents=None),
        ]
    )

    assert indexable == [("main.py", "print(1)")]


def test_vector_store_outage_degrades_to_no_history(monkeypatch):
    class Unreachable:
        async def __aenter__(self):
            raise ConnectionRefusedError("postgres is down")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(rag_context, "AsyncSessionLocal", Unreachable)
    # record_failure embeds first; stub the model so only the database is "down".
    monkeypatch.setattr(rag_context, "embed_text", lambda text: [0.0])

    async def scenario():
        assert await rag_context.retrieve_history(RAW_FAILURE) == ""
        assert "no historical matches found" in await rag_context.build_context(RAW_FAILURE)
        await rag_context.record_failure(RAW_FAILURE)  # must not raise
        assert await rag_context.index_files([SimpleNamespace(path="a.py", contents="eA==")]) == 0

    asyncio.run(scenario())
