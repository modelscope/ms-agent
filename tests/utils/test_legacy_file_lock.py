"""Preserve POSIX lock names and coordinate Windows path aliases."""
import hashlib
import os

import pytest

from ms_agent.utils.utils import file_lock


@pytest.mark.skipif(os.name == 'nt', reason='POSIX lock naming contract')
def test_posix_lock_filename_stays_compatible(tmp_path):
    filename = '/project/session/plan.json'
    expected = tmp_path / (filename.replace(os.sep, '_') + '.lock')
    with file_lock(str(tmp_path), filename):
        assert expected.exists()
    assert not expected.exists()


@pytest.mark.skipif(os.name != 'nt', reason='Windows path aliases')
def test_windows_long_filename_is_bounded_and_aliases_share_lock(tmp_path):
    filename = 'C:\\Projects\\' + 'long-directory\\' * 20 + 'PLAN.json'
    alias = filename.replace('\\', '/').lower()
    expected = tmp_path / (hashlib.sha256(
        os.fsencode(os.path.normcase(filename))).hexdigest() + '.lock')
    with file_lock(str(tmp_path), filename):
        assert expected.exists()
        assert len(expected.name) == 69
        with pytest.raises(TimeoutError):
            with file_lock(str(tmp_path), alias, timeout=0.01):
                pytest.fail('Equivalent paths acquired separate locks')
    assert not expected.exists()
