import pytest

from ms_agent.utils.markdown_converter import MarkdownConverter

docx = pytest.importorskip('docx')
pytest.importorskip('bs4')


@pytest.mark.parametrize('copies', [0, 2])
def test_docx_exports_each_markdown_table_once(tmp_path, copies):
    source = tmp_path / 'report.md'
    output = tmp_path / 'report.docx'
    table = '| Name | Status |\n| --- | --- |\n| | A \\| B |\n\n'
    source.write_text('Left | Right\n\n' + table * copies, encoding='utf-8')

    MarkdownConverter.markdown_to_docx(str(source), str(output))

    document = docx.Document(output)
    assert len(document.tables) == copies
    assert 'Left | Right' in [p.text for p in document.paragraphs]
    for item in document.tables:
        assert [cell.text for cell in item.rows[1].cells] == ['', 'A | B']
