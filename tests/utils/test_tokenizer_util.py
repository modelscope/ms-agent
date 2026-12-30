# Copyright (c) ModelScope Contributors. All rights reserved.
from types import SimpleNamespace

import pytest

from ms_agent.utils.tokenizer_util import TokenizerUtil


@pytest.mark.parametrize(('contents', 'expected'), [
    ('one', 1),
    (['one'], [1]),
    ([' '], [0]),
    (['one', 'two words'], [1, 2]),
    ([], []),
])
def test_count_tokens_preserves_input_shape(contents, expected):
    util = TokenizerUtil.__new__(TokenizerUtil)
    util.tokenizer = SimpleNamespace(encode=str.split)

    assert util.count_tokens(contents) == expected
