# Copyright (c) ModelScope Contributors. All rights reserved.
from unittest.mock import Mock

import pytest

from ms_agent.llm.stream_retry import retry_on_first_chunk


@pytest.mark.parametrize('chunks_to_read', [1, 2])
def test_closing_wrapper_closes_provider_stream(chunks_to_read):
    closed = []

    def provider_stream():
        try:
            yield 'first'
            yield 'second'
            yield 'third'
        finally:
            closed.append(True)

    source = provider_stream()
    repair = Mock()
    stream = retry_on_first_chunk(source, repair)
    for chunk in ('first', 'second')[:chunks_to_read]:
        assert next(stream) == chunk

    stream.close()

    assert closed == [True]
    repair.assert_not_called()
