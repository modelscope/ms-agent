# Copyright (c) ModelScope Contributors. All rights reserved.
"""Tests for WorkspacePolicyKernel."""

import tempfile
from pathlib import Path

import pytest

from ms_agent.utils.workspace_policy import WorkspacePolicyError, WorkspacePolicyKernel


def test_default_root_is_output_dir():
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / 'out'
        out.mkdir()
        k = WorkspacePolicyKernel(out)
        p = k.resolve_under_roots('foo/bar')
        assert p == (out / 'foo' / 'bar').resolve()


def test_rejects_escape():
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / 'out'
        out.mkdir()
        k = WorkspacePolicyKernel(out)
        with pytest.raises(WorkspacePolicyError):
            k.resolve_under_roots('../../etc/passwd')


def test_extra_allow_root():
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / 'out'
        other = Path(td) / 'other'
        out.mkdir()
        other.mkdir()
        k = WorkspacePolicyKernel(out, extra_allow_roots=[str(other)])
        assert k.resolve_under_roots(str(other / 'x')) == (other / 'x').resolve()


def test_read_only_blocks_redirect():
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / 'out'
        out.mkdir()
        k = WorkspacePolicyKernel(
            out,
            shell_default_mode='read_only',
        )
        with pytest.raises(WorkspacePolicyError):
            k.assert_shell_command_allowed('echo x > file.txt')


def test_workspace_write_allows_redirect_but_blocks_network():
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / 'out'
        out.mkdir()
        k = WorkspacePolicyKernel(
            out,
            shell_default_mode='workspace_write',
            shell_network_enabled=False,
        )
        k.assert_shell_command_allowed('echo x > file.txt')
        with pytest.raises(WorkspacePolicyError):
            k.assert_shell_command_allowed('curl https://example.com')


def test_artifact_manager_spill(tmp_path):
    from ms_agent.utils.artifact_manager import ArtifactManager

    am = ArtifactManager(tmp_path, max_combined_bytes=32)
    big = 'a' * 100
    packed = am.pack_text_result(
        tool_name='t',
        call_id='c1',
        stdout=big,
        stderr='',
    )
    assert packed.get('truncated') is True
    assert 'artifact_path' in packed


def test_default_git_deny_glob_blocks_root_and_nested_git(tmp_path):
    from ms_agent.utils.workspace_policy import iter_files_under

    (tmp_path / '.git' / 'hooks').mkdir(parents=True)
    (tmp_path / '.git' / 'config').write_text('[core]\n', encoding='utf-8')
    (tmp_path / '.git' / 'hooks' / 'pre-commit').write_text('echo hi\n', encoding='utf-8')
    (tmp_path / 'sub' / '.git').mkdir(parents=True)
    (tmp_path / 'sub' / '.git' / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
    (tmp_path / '.github' / 'workflows').mkdir(parents=True)
    (tmp_path / '.github' / 'workflows' / 'ci.yml').write_text('name: ci\n', encoding='utf-8')
    (tmp_path / 'src.py').write_text('x = 1\n', encoding='utf-8')

    k = WorkspacePolicyKernel(tmp_path)
    assert not k.path_is_allowed(tmp_path / '.git')
    assert not k.path_is_allowed(tmp_path / '.git' / 'config')
    assert not k.path_is_allowed(tmp_path / 'sub' / '.git' / 'HEAD')
    assert k.path_is_allowed(tmp_path / '.github' / 'workflows' / 'ci.yml')
    with pytest.raises(WorkspacePolicyError):
        k.resolve_under_roots('.git')
    with pytest.raises(WorkspacePolicyError):
        k.resolve_under_roots('.git/hooks/pre-commit')

    walked = {
        p.relative_to(tmp_path).as_posix()
        for p in iter_files_under(tmp_path, deny_globs=k.deny_globs)
    }
    assert walked == {'src.py', '.github/workflows/ci.yml'}


@pytest.mark.asyncio
async def test_filesystem_glob_and_grep_honor_recursive_deny_globs(
        tmp_path, monkeypatch):
    import json
    from omegaconf import OmegaConf
    from ms_agent.tools.filesystem_tool import FileSystemTool

    (tmp_path / '.git').mkdir()
    (tmp_path / '.git' / 'config').write_text('SECRET_TOKEN = 1\n', encoding='utf-8')
    (tmp_path / 'sub' / '.git').mkdir(parents=True)
    (tmp_path / 'sub' / '.git' / 'config').write_text('SECRET_TOKEN = 2\n', encoding='utf-8')
    (tmp_path / '.env').write_text('SECRET_TOKEN = 3\n', encoding='utf-8')
    (tmp_path / 'app.py').write_text('SECRET_TOKEN = 4\n', encoding='utf-8')

    cfg = OmegaConf.create({
        'output_dir': str(tmp_path),
        'tools': {
            'workspace_policy': {
                'deny_globs': ['**/.git/**', '**/*.env'],
            },
            'file_system': {},
        },
    })
    tool = FileSystemTool(cfg)

    glob_outer = json.loads(await tool.glob('**/*'))
    glob_res = json.loads(glob_outer['output'])
    assert glob_res['filenames'] == ['app.py']

    grep_rg_outer = json.loads(
        await tool.grep(pattern='SECRET_TOKEN', output_mode='content'))
    assert 'SECRET_TOKEN = 4' in grep_rg_outer['output']
    assert '.git' not in grep_rg_outer['output']
    assert '.env' not in grep_rg_outer['output']

    monkeypatch.setattr('shutil.which', lambda _name: None)
    grep_py_outer = json.loads(
        await tool.grep(pattern='SECRET_TOKEN', output_mode='content'))
    assert 'SECRET_TOKEN = 4' in grep_py_outer['output']
    assert '.git' not in grep_py_outer['output']
    assert '.env' not in grep_py_outer['output']

    denied_file_outer = json.loads(
        await tool.grep(pattern='SECRET_TOKEN', path='.env'))
    assert denied_file_outer['output'] == ''
