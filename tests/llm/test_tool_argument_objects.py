# Copyright (c) ModelScope Contributors. All rights reserved.
import json

import pytest

from ms_agent.llm.utils import Message


@pytest.mark.parametrize('args', [{'query': '郑州', 'options': {'n': 2}}, {}])
def test_object_arguments_survive_wire_conversion(args):
    call = dict(id='a', type='function', tool_name='search', arguments=args)
    message = Message('assistant', tool_calls=[call])
    wire = message.to_dict_clean()['tool_calls'][0]['function']
    assert json.loads(wire['arguments']) == args
    assert call['arguments'] is args


@pytest.mark.parametrize('args, expected', [('{"x": 1}', '{"x": 1}'),
                                            ('{"x":', '{}')])
def test_string_argument_handling_is_unchanged(args, expected):
    call = dict(id='a', type='function', tool_name='search', arguments=args)
    wire = Message('assistant', tool_calls=[call]).to_dict_clean()
    assert wire['tool_calls'][0]['function']['arguments'] == expected
