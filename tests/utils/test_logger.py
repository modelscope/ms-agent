# Copyright (c) ModelScope Contributors. All rights reserved.
"""_resolve_log_file must never crash logging setup (and thus the app) on a
filesystem error when opt-in file logging is enabled."""
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

from ms_agent.utils.logger import _resolve_log_file


@pytest.mark.parametrize('configure_at_startup', [True, False])
def test_file_logger_writes_unicode_as_utf8(tmp_path, configure_at_startup):
    path = tmp_path / 'agent.log'
    env = {**os.environ, 'PYTHONUTF8': '0', 'LOCAL_RANK': '0'}
    env.pop('MS_AGENT_LOG_FILE', None)
    env.pop('LOG_FILE', None)
    if configure_at_startup:
        env['MS_AGENT_LOG_FILE'] = str(path)
    code = (
        'import sys; from ms_agent.utils.logger import get_logger; '
        'get_logger(log_file=sys.argv[1]).warning("review \\U0001f680")')
    result = subprocess.run(
        [sys.executable, '-c', code, str(path)],
        env=env, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert 'review 🚀' in path.read_text(encoding='utf-8')


def test_default_console_only(monkeypatch):
    monkeypatch.delenv('MS_AGENT_LOG_FILE', raising=False)
    monkeypatch.delenv('LOG_FILE', raising=False)
    assert _resolve_log_file(None) is None


def test_explicit_arg_wins():
    assert _resolve_log_file('/tmp/custom.log') == '/tmp/custom.log'


def test_mkdir_failure_falls_back_to_console(monkeypatch):
    monkeypatch.setenv('MS_AGENT_LOG_FILE', 'true')
    fake_dir = MagicMock()
    fake_dir.mkdir.side_effect = OSError('read-only filesystem')
    with patch(
            'ms_agent.project.paths.global_logs_dir', return_value=fake_dir):
        # Must not raise; degrades to console-only (None).
        assert _resolve_log_file(None) is None
