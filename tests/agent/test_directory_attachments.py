"""Directory attachments retain the workspace and regular-file boundaries."""
import os
from unittest.mock import AsyncMock

import pytest

from ms_agent.project.workspace import Workspace
from ms_agent.session.input_controller import SessionInputController
from ms_agent.session.session_log import SessionLog


@pytest.fixture
def controller(tmp_path):
    return SessionInputController(
        SessionLog(tmp_path / 'logs', session_key='directory-attachments'),
        workspace=Workspace(tmp_path / 'workspace'))


def _request(path, **metadata):
    return {'message': {'files': [{'path': path, **metadata}]}}


@pytest.mark.parametrize('name', ['docs', 'gallery.png'])
def test_explicit_folder_is_valid(controller, name):
    (controller.workspace.root / name).mkdir()
    controller.validate_files(_request(name, type='folder'))


@pytest.mark.asyncio
async def test_folder_is_accepted_and_deleted_folder_blocks_delivery(controller):
    folder = controller.workspace.root / 'docs'
    folder.mkdir()
    request = _request('docs', type='folder')
    prepare = AsyncMock(return_value={'prompt': 'inspect directory'})
    accepted = await controller.accept('folder-input', request, prepare)
    assert accepted['state'] == 'pending'
    assert accepted['request'] == request
    prepare.assert_awaited_once_with(request)

    folder.rmdir()
    with pytest.raises(ValueError, match='no longer available: docs'):
        controller.validate_files(request)
    with pytest.raises(ValueError, match='no longer available: docs'):
        controller.start_next()
    assert controller.active_turn is None
    assert controller.pending()[0]['held'] == 'unavailable'


@pytest.mark.parametrize('metadata', [
    {}, {'type': None}, {'type': 'file'}, {'type': 'image'},
    {'type': 'audio'}, {'type': 'video'}, {'type': 'unknown'},
])
def test_folder_cannot_impersonate_a_file(controller, metadata):
    (controller.workspace.root / 'docs').mkdir()
    with pytest.raises(ValueError, match='no longer available: docs'):
        controller.validate_files(_request('docs', **metadata))


def test_file_cannot_impersonate_a_folder(controller):
    (controller.workspace.root / 'notes.txt').write_text('notes')
    with pytest.raises(ValueError, match='no longer available: notes.txt'):
        controller.validate_files(_request('notes.txt', type='folder'))


@pytest.mark.parametrize('metadata', [
    {}, {'type': None}, {'type': 'file'}, {'type': 'image'},
    {'type': 'audio'}, {'type': 'video'}, {'type': 'unknown'},
])
def test_regular_files_remain_valid(controller, metadata):
    (controller.workspace.root / 'notes.txt').write_text('notes')
    controller.validate_files(_request('notes.txt', **metadata))


@pytest.mark.parametrize('file_type', ['folder', 'file'])
def test_missing_attachments_are_rejected(controller, file_type):
    with pytest.raises(ValueError, match='no longer available: missing'):
        controller.validate_files(_request('missing', type=file_type))


@pytest.mark.parametrize('file_type', ['folder', 'file'])
@pytest.mark.parametrize('escape', ['relative', 'absolute', 'symlink'])
def test_attachments_cannot_escape_workspace(controller, tmp_path, file_type,
                                           escape):
    outside = tmp_path / 'workspace-other'
    outside.mkdir()
    target = outside / 'attachment'
    if file_type == 'folder':
        target.mkdir()
    else:
        target.write_text('outside')
    if escape == 'relative':
        path = '../workspace-other/attachment'
    elif escape == 'absolute':
        path = str(target)
    else:
        (controller.workspace.root / 'escape').symlink_to(
            target, target_is_directory=file_type == 'folder')
        path = 'escape'
    with pytest.raises(ValueError, match='outside the workspace'):
        controller.validate_files(_request(path, type=file_type))


@pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason='Requires FIFO support')
@pytest.mark.parametrize('file_type', ['folder', 'file', None])
def test_special_files_are_not_attachments(controller, file_type):
    os.mkfifo(controller.workspace.root / 'pipe')
    with pytest.raises(ValueError, match='no longer available: pipe'):
        controller.validate_files(_request('pipe', type=file_type))
