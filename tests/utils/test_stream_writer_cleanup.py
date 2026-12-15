# Copyright (c) ModelScope Contributors. All rights reserved.
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from ms_agent.utils import stream_writer


@pytest.mark.parametrize(('method', 'argument', 'status'), [
    ('on_end', [], 'complete'),
    ('on_error', 'cancelled', 'error'),
])
def test_finalizer_closes_file_when_flush_fails(tmp_path, monkeypatch, method,
                                                argument, status):
    writer = stream_writer.SubAgentStreamWriter(
        str(tmp_path), 'call-1', 'fixture')
    path = Path(writer.stream_path)
    with path.open('w', encoding='utf-8') as file:
        stream = Mock(wraps=file)
        monkeypatch.setattr(
            stream_writer,
            'open',
            lambda *args, **kwargs: stream,
            raising=False)
        writer.on_start('agent')
        stream.flush.side_effect = OSError('flush failed')

        finalize = getattr(writer, method)
        finalize(argument)
        finalize(argument)

        stream.close.assert_called_once_with()
        assert file.closed

    records = [
        json.loads(line)
        for line in path.read_text(encoding='utf-8').splitlines()
    ]
    assert [record['type'] for record in records] == ['header', 'footer']
    assert records[-1]['status'] == status
