# Copyright (c) ModelScope Contributors. All rights reserved.
import pytest

from ms_agent.utils.markdown_converter import MarkdownConverter


def test_pptx_preserves_empty_table_columns(tmp_path):
    pptx = pytest.importorskip('pptx')
    source = tmp_path / 'report.md'
    source.write_text('# Report\n\n| Name | Status |\n| --- | --- |\n|  | Done |\n| Bob |  |\n')
    output = tmp_path / 'report.pptx'
    MarkdownConverter.markdown_to_pptx(str(source), str(output))
    deck = pptx.Presentation(output)
    table, = [shape.table for slide in deck.slides for shape in slide.shapes if shape.has_table]
    assert [[cell.text for cell in row.cells] for row in table.rows] == [
        ['Name', 'Status'], ['', 'Done'], ['Bob', '']]
