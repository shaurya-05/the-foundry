"""
agent_retrieval.build_context must not cache or search with a zero vector.

embed_text() returns [0.0]*1024 on ANY provider failure. build_context used to
cache that for 300s and then run the pgvector search with it (cosine distance of
a zero vector is NaN, so the ordering is noise). A transient Voyage outage
therefore degraded retrieval for five minutes after it ended.

Run:  python -m unittest tests.test_agent_retrieval_embedding -v
No DB / network required.
"""
from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

from app.services import agent_retrieval as ar

ZERO = [0.0] * 1024
GOOD = [0.01] * 1024


def _patches(embed, cached, search):
    return [
        patch.object(ar, "embed_text", embed),
        patch.object(ar, "cache_get", AsyncMock(return_value=cached)),
        patch.object(ar, "cache_set", AsyncMock()),
        patch.object(ar.graph_repo, "semantic_search_docs", search),
        patch.object(ar.graph_repo, "recent_events", AsyncMock(return_value=[])),
        patch.object(ar, "_list_ventures", AsyncMock(return_value=[])),
        patch.object(ar, "_open_tasks", AsyncMock(return_value=[])),
    ]


class TestEmbeddingFailureIsNotCached(unittest.IsolatedAsyncioTestCase):
    async def _run(self, embed, cached, search):
        ps = _patches(embed, cached, search)
        mocks = [p.start() for p in ps]
        try:
            out = await ar.build_context(None, "ws", "what is the seed round status?")
        finally:
            for p in ps:
                p.stop()
        return out, mocks

    async def test_failed_embedding_is_not_cached_and_not_searched(self):
        search = AsyncMock(return_value=[])
        out, mocks = await self._run(AsyncMock(return_value=ZERO), None, search)
        cache_set = mocks[2]
        cache_set.assert_not_called()
        search.assert_not_called()
        self.assertEqual(out["doc_hits"], [])

    async def test_poisoned_cache_entry_is_treated_as_a_miss(self):
        embed = AsyncMock(return_value=GOOD)
        search = AsyncMock(return_value=[{"similarity": 0.9, "title": "t", "body": "b", "source_kind": "doc"}])
        out, mocks = await self._run(embed, ZERO, search)
        embed.assert_awaited_once()               # re-embedded instead of reusing the zeros
        mocks[2].assert_awaited_once()            # and the good vector was cached
        self.assertEqual(len(out["doc_hits"]), 1)

    async def test_healthy_path_is_unchanged(self):
        embed = AsyncMock(return_value=GOOD)
        search = AsyncMock(return_value=[])
        _, mocks = await self._run(embed, None, search)
        embed.assert_awaited_once()
        mocks[2].assert_awaited_once()
        search.assert_awaited_once()

    async def test_cache_hit_skips_the_provider(self):
        embed = AsyncMock(return_value=GOOD)
        search = AsyncMock(return_value=[])
        await self._run(embed, GOOD, search)
        embed.assert_not_called()
        search.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
