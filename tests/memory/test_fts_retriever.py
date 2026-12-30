"""Session index updates must preserve the last searchable snapshot."""
import asyncio
import sqlite3

import pytest

from ms_agent.memory.unified.config import MemoryConfig
from ms_agent.memory.unified.retrieval.fts import FTSRetriever


def test_failed_reindex_does_not_commit_partial_session(tmp_path):
    retriever = FTSRetriever(MemoryConfig(base_dir=str(tmp_path)))
    try:
        retriever.index_session('chat', [{'content': 'original'}])
        with pytest.raises(sqlite3.IntegrityError):
            retriever.index_session('chat', [
                {'content': 'partial'},
                {'content': 'missing role', 'role': None},
            ])

        retriever.index_session('other', [{'content': 'independent'}])
        retriever.close()
        hits = asyncio.run(retriever.search('original partial independent'))
        assert {hit.content for hit in hits} == {'original', 'independent'}
    finally:
        retriever.close()
