# Copyright (c) ModelScope Contributors. All rights reserved.
import pytest

from ms_agent.utils.markdown_converter import MarkdownConverter


def test_pptx_keeps_short_text_before_and_after_a_table(tmp_path):
    pptx = pytest.importorskip('pptx')
    source = tmp_path / 'report.md'
    source.write_text(
        '# Results\n\nBuild passed.\n\n'
        '| Suite | Status |\n| --- | --- |\n| Unit | OK |\n\n'
        '- Deploy tomorrow.\n', encoding='utf-8')
    output = tmp_path / 'report.pptx'
    MarkdownConverter.markdown_to_pptx(str(source), str(output))

    slides = pptx.Presentation(output).slides
    assert any(shape.text == 'Build passed.' for shape in slides[0].shapes
               if shape.has_text_frame)
    assert any(shape.has_table for slide in slides for shape in slide.shapes)
    assert any(shape.text == 'Deploy tomorrow.' for shape in slides[-1].shapes
               if shape.has_text_frame)
