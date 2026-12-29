# Copyright (c) ModelScope Contributors. All rights reserved.
import pytest

from ms_agent.llm.transport import (AnthropicMessagesTransport,
                                    OpenAICompatTransport)
from ms_agent.llm.utils import Message


@pytest.mark.parametrize('transport_cls', [OpenAICompatTransport,
                                           AnthropicMessagesTransport])
@pytest.mark.parametrize('ids, expected', [
    (['a', None], ['a', 'b']),
    ([None, 'a'], ['b', 'a']),
    ([None, None], ['a', 'b']),
    (['b', 'a'], ['b', 'a']),
])
def test_parallel_result_ids(transport_cls, ids, expected):
    transport = transport_cls.__new__(transport_cls)
    transport._vision = None
    transport._vision_supported = False
    transport._prefix_cache_provider = None
    transport._prefix_cache_enabled = False
    calls = [
        dict(id=key, type='function', tool_name='read', arguments='{}')
        for key in ('a', 'b')
    ]
    results = [Message('tool', 'ok', tool_call_id=key) for key in ids]
    wire = transport._format_input_message(
        [Message('assistant', tool_calls=calls), *results])
    if transport_cls is AnthropicMessagesTransport:
        actual = [block['tool_use_id'] for block in wire[1]['content']]
    else:
        actual = [row['tool_call_id'] for row in wire[1:]]
    assert actual == expected
    assert [row.tool_call_id for row in results] == ids
