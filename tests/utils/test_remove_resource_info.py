"""remove_resource_info must drop multi-line blocks too."""
from ms_agent.utils.utils import remove_resource_info


def test_remove_resource_info_removes_multiline_block():
    text = 'before\n<resource_info>\npath: a\nsize: 1\n</resource_info>\nafter'
    assert remove_resource_info(text) == 'before\n\nafter'


def test_remove_resource_info_removes_single_line_blocks():
    text = 'a <resource_info>x</resource_info> b <resource_info>y</resource_info>'
    assert remove_resource_info(text) == 'a  b '
