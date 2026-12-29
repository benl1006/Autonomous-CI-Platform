import asyncio
import base64
from types import SimpleNamespace

from app.services import rag_context

RAW_FAILURE = "Traceback (most recent call last):\n  File 'a.py', line 1\nAssertionError: boom at /Users/me/secret/a.py\n"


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
