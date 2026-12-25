# Copyright (c) ModelScope Contributors. All rights reserved.
import pytest

from ms_agent.llm.multimodal import IMAGE_TOKEN_ESTIMATE
from ms_agent.session.strategies.tool_pruner import ToolOutputPruner


@pytest.mark.parametrize('size', [32, 32000])
def test_inline_image_uses_flat_cost_in_tool_protection_window(size):
    image = {'type': 'image_url', 'image_url': {
        'url': 'data:image/png;base64,' + 'A' * size
    }}
    messages = [
        {'role': 'tool', 'content': 'older ' * 1000},
        {'role': 'tool', 'content': 'recent ' * 40},
        {'role': 'tool', 'content': [image]},
        {'role': 'user', 'content': 'continue'},
    ]
    config = dict(compression_threshold=1,
                  prune_protect=IMAGE_TOKEN_ESTIMATE + 200)
    visible, meta = ToolOutputPruner().apply(messages, [], config)
    assert meta['pruned_count'] == 1
    assert visible[0]['content'] == '[Output truncated to save context]'
    assert visible[1]['content'] == 'recent ' * 40
    assert visible[2]['content'] == [image]
