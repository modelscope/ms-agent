"""Snapshot and lease regressions through mock and native Windows handles."""
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.backends.errors import Conflict, NotFound
from app.backends.ms_agent import workspace
from app.schemas.workspace import WorkspaceFileCreate, WorkspaceFileUpdate
from test_windows_workspace import environment  # noqa: F401


@pytest.mark.parametrize('operation', ['update', 'upload'])
def test_windows_commit_rechecks_same_inode_content(environment, monkeypatch, operation):
    root, _ = environment
    workspace.save_upload('p', 'a.txt', b'original')
    version = workspace.get_file('p', 'a.txt').version
    target = root / 'a.txt'
    inode = target.stat().st_ino
    real_fsync = os.fsync

    def change(fd):
        real_fsync(fd)
        target.write_text('external')
        assert target.stat().st_ino == inode

    monkeypatch.setattr(workspace.os, 'fsync', change)
    with pytest.raises(Conflict):
        if operation == 'update':
            workspace.update_file('p', 'a.txt', WorkspaceFileUpdate(
                content='replacement', expected_version=version))
        else:
            workspace.save_upload('p', 'a.txt', b'replacement')
    assert target.read_bytes() == b'external'
    assert not list(root.glob(f'{workspace._WRITE_PREFIX}*'))


def test_windows_get_waits_for_sdk_upload(environment, monkeypatch):
    from ms_agent.project.workspace import Workspace

    root, _ = environment
    paused, proceed, attempted = (Event() for _ in range(3))
    data = b'A' * (128 * 1024) + b'\r\ncomplete tail'

    class Stream:
        calls = 0

        def read(self, _size):
            self.calls += 1
            if self.calls == 1:
                return data[:-15]
            if self.calls == 2:
                paused.set()
                assert proceed.wait(5)
                return data[-15:]
            return b''

    original_lock = Workspace.write_lock

    def observed_lock(self):
        attempted.set()
        return original_lock(self)

    with ThreadPoolExecutor(max_workers=2) as pool:
        upload = pool.submit(Workspace(root).save_upload, 'a.txt', Stream())
        assert paused.wait(5)
        monkeypatch.setattr(Workspace, 'write_lock', observed_lock)
        read = pool.submit(workspace.get_file, 'p', 'a.txt')
        try:
            assert attempted.wait(5)
            assert not read.done()
        finally:
            proceed.set()
        upload.result(timeout=5)
        got = read.result(timeout=5)
    assert got.content == data.decode()
    assert got.version == hashlib.sha256(data).hexdigest()


def test_windows_managed_tree_mutations_reject_lease(environment):
    from ms_agent.skill.management.usage import SkillUseLease

    root, _ = environment
    relative = '.ms_agent/skills/demo/SKILL.md'
    workspace.save_upload('p', relative, b'original')
    with SkillUseLease([root / '.ms_agent/skills']):
        for operation in (
            lambda: workspace.save_upload('p', relative, b'replacement'),
            lambda: workspace.delete_file('p', '.ms_agent'),
            lambda: workspace.move_file('p', '.ms_agent/skills', 'relocated'),
        ):
            with pytest.raises(Conflict) as error:
                operation()
            assert error.value.status_code == 409
    assert (root / relative).read_bytes() == b'original'


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
@pytest.mark.parametrize('separator', ['/', '\\'])
def test_windows_skill_state_paths_cannot_remove_live_lease(environment, internal, separator):
    from ms_agent.skill.management.usage import SkillUseLease

    root, _ = environment
    container = f'outer/{internal}'
    relative = f'{container}/skills/demo/SKILL.md'
    workspace.save_upload('p', relative, b'original')
    workspace.save_upload('p', 'incoming.txt', b'incoming')
    with SkillUseLease([root / container / 'skills']) as lease:
        path, _ = lease.files[0]
        for target in (path, path.parent, path.parent.parent, path.parent / 'new.lease'):
            rel = target.relative_to(root).as_posix().replace('/', separator)
            # Win32 case aliases must be checked before opening any target.
            for spelling in (rel, rel.upper()):
                for action in (
                    lambda: workspace.get_file('p', spelling),
                    lambda: workspace.raw_file('p', spelling),
                    lambda: workspace.archive('p', spelling),
                    lambda: workspace.delete_file('p', spelling),
                    lambda: workspace.save_upload('p', spelling, b'replacement', dedup=True),
                    lambda: workspace.update_file('p', spelling, WorkspaceFileUpdate(
                        content='replacement', expected_version=hashlib.sha256(b'1').hexdigest())),
                    lambda: workspace.create_file('p', WorkspaceFileCreate(path=spelling)),
                    lambda: workspace.create_file('p', WorkspaceFileCreate(path=spelling, kind='folder')),
                    lambda: workspace.move_file('p', spelling, 'relocated'),
                    lambda: workspace.move_file('p', 'incoming.txt', spelling),
                ):
                    with pytest.raises(NotFound):
                        action()
            assert path.read_bytes() == b'1'
        for action in (
            lambda: workspace.delete_file('p', relative),
            lambda: workspace.delete_file('p', container),
            lambda: workspace.delete_file('p', 'outer'),
            lambda: workspace.move_file('p', container, 'relocated'),
            lambda: workspace.move_file('p', 'outer', 'relocated'),
        ):
            with pytest.raises(Conflict):
                action()
    workspace.save_upload('p', relative, b'released')
    assert (root / relative).read_bytes() == b'released'
    assert (root / 'incoming.txt').read_bytes() == b'incoming'
