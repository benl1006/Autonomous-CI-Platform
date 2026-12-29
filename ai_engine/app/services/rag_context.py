"""Best-effort RAG helpers used by the job handler.

Postgres, pgvector and the embedding model are optional extras for the
test-generation loop. Everything here logs and degrades instead of raising, so
a database or model problem can never stall the orchestrator's workflow.
"""

from __future__ import annotations

import asyncio
import base64
import logging

from app.database.session import AsyncSessionLocal
from app.database.vector_store import embedding_exists, save_embedding
from app.services.log_analyzer import parse_log
from app.services.rag_pipeline import build_context_window, embed_text, retrieve_similar_incidents

logger = logging.getLogger(__name__)

# Retrieval sits on the critical path of a workflow round; asyncpg alone would wait
# up to 60 s to connect to an unreachable database.
RETRIEVAL_TIMEOUT_SECONDS = 15

# Index at most this many files, and only the start of each, to bound embedding cost.
MAX_INDEXED_FILES = 200
MAX_INDEXED_CHARS = 2000

_INDEXABLE_SUFFIXES = (".py", ".go", ".js", ".jsx", ".ts", ".tsx", ".java", ".rs", ".rb", ".php", ".cs")


async def retrieve_history(failure_log: str) -> str:
    """Formatted similar past failures for the test-generation prompt, or "" if unavailable."""
    if not failure_log.strip():
        return ""
    parsed = parse_log(failure_log)

    async def retrieve() -> str:
        async with AsyncSessionLocal() as session:
            return await retrieve_similar_incidents(parsed, session)

    try:
        return await asyncio.wait_for(retrieve(), RETRIEVAL_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("Vector store unavailable, continuing without history: %r", exc)
        return ""


async def build_context(failure_log: str, failing_code: str = "") -> str:
    """Full context window for patch generation; falls back to one without history."""
    parsed = parse_log(failure_log)

    async def build() -> str:
        async with AsyncSessionLocal() as session:
            return await build_context_window(parsed, session, failing_code=failing_code)

    try:
        return await asyncio.wait_for(build(), RETRIEVAL_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("Vector store unavailable, building context without history: %r", exc)
        return await build_context_window(parsed, None, failing_code=failing_code)


async def record_failure(failure_log: str) -> None:
    """Remember this failure's error signature so later runs can find it."""
    parsed = parse_log(failure_log)
    if parsed["error_type"] == "UnknownError":
        return  # nothing distinctive enough to retrieve against
    signature = parsed["error_signature"]
    try:
        vector = await asyncio.to_thread(embed_text, signature)
        async with AsyncSessionLocal() as session:
            if await embedding_exists(session, signature, "error_log"):
                return
            await save_embedding(session, signature, "error_log", vector)
            await session.commit()
    except Exception as exc:
        logger.warning("Could not record failure in the vector store: %r", exc)


def _indexable(files) -> list[tuple[str, str]]:
    """(path, text) for source files the orchestrator sent, skipping .git and binary content."""
    selected: list[tuple[str, str]] = []
    for file in files or []:
        if file.path.startswith(".git/") or not file.path.lower().endswith(_INDEXABLE_SUFFIXES):
            continue
        try:
            raw = base64.b64decode(file.contents or "", validate=True)
        except ValueError:
            continue
        if not raw or b"\x00" in raw:
            continue
        selected.append((file.path, raw.decode(errors="replace")[:MAX_INDEXED_CHARS]))
        if len(selected) >= MAX_INDEXED_FILES:
            break
    return selected


async def index_files(files) -> int:
    """Embed the orchestrator's files as ``source_file`` rows. Returns how many were new."""
    snippets = _indexable(files)
    if not snippets:
        return 0
    added = 0
    try:
        async with AsyncSessionLocal() as session:
            for path, text in snippets:
                content = f"{path}\n{text}"
                if await embedding_exists(session, content, "source_file"):
                    continue
                vector = await asyncio.to_thread(embed_text, content)
                await save_embedding(session, content, "source_file", vector)
                added += 1
            await session.commit()
    except Exception as exc:
        logger.warning("Could not index repository files in the vector store: %r", exc)
        return 0
    logger.info("Indexed %s new source files in the vector store", added)
    return added
