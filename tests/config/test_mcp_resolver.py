# Copyright (c) ModelScope Contributors. All rights reserved.
"""Tests for MCP config merge rules (design doc §5.4)."""
from __future__ import annotations

import errno
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from omegaconf import OmegaConf

from ms_agent.config.mcp_manager import MCPConfigManager
from ms_agent.config.mcp_schema import merge_mcp_layers, normalize_mcp_server_entry
from ms_agent.config.resolver import ConfigResolver


@pytest.fixture
def tmp_roots(tmp_path: Path):
    global_root = tmp_path / 'global'
    project_root = tmp_path / 'project'
    global_root.mkdir()
    project_root.mkdir()
    return global_root, project_root


class TestNormalizeMcpServerEntry:
    def test_strips_agent_yaml_metadata(self):
        entry = {
            'mcp': True,
            'command': 'npx',
            'args': ['-y', 'pkg'],
            'implementation': 'builtin',
            'trust_remote_code': True,
        }
        normalized = normalize_mcp_server_entry(entry, source='agent_yaml')
        assert normalized is not None
        assert normalized['command'] == 'npx'
        assert 'implementation' not in normalized
        assert normalized['source'] == 'agent_yaml'
        assert normalized['enabled'] is True

    def test_mcp_false_excluded(self):
        assert normalize_mcp_server_entry({'mcp': False, 'command': 'x'}) is None


class TestConfigMergeCases:
    def test_case1_global_only(self, tmp_roots):
        global_root, project_root = tmp_roots
        mgr = MCPConfigManager(global_root, project_root)
        mgr.add('fetch', {'command': 'A'}, scope='global')
        resolver = ConfigResolver(global_root, project_root)
        resolved = resolver.resolve_mcp()
        assert resolved.mcp_servers['fetch']['enabled'] is True
        assert resolved.mcp_servers['fetch']['command'] == 'A'

    def test_case2_project_reenables(self, tmp_roots):
        global_root, project_root = tmp_roots
        mgr = MCPConfigManager(global_root, project_root)
        mgr.add('fetch', {'command': 'A', 'enabled': False}, scope='global')
        mgr.set_enabled('fetch', True, scope='project')
        resolver = ConfigResolver(global_root, project_root)
        resolved = resolver.resolve_mcp()
        assert resolved.mcp_servers['fetch']['enabled'] is True
        assert resolved.mcp_servers['fetch']['command'] == 'A'

    def test_case3_agent_yaml_overrides_command(self, tmp_roots):
        global_root, project_root = tmp_roots
        mgr = MCPConfigManager(global_root, project_root)
        mgr.add('fetch', {'command': 'A'}, scope='global')
        agent_cfg = OmegaConf.create({
            'tools': {
                'fetch': {'mcp': True, 'command': 'B'},
            },
        })
        resolver = ConfigResolver(global_root, project_root, agent_config=agent_cfg)
        resolved = resolver.resolve_mcp()
        assert resolved.mcp_servers['fetch']['command'] == 'B'

    def test_case4_project_overrides_command(self, tmp_roots):
        global_root, project_root = tmp_roots
        mgr = MCPConfigManager(global_root, project_root)
        mgr.add('fetch', {'command': 'A'}, scope='global')
        mgr.add('fetch', {'command': 'C'}, scope='project')
        resolver = ConfigResolver(global_root, project_root)
        resolved = resolver.resolve_mcp()
        assert resolved.mcp_servers['fetch']['command'] == 'C'

    def test_case5_project_remove_masks_global(self, tmp_roots):
        global_root, project_root = tmp_roots
        mgr = MCPConfigManager(global_root, project_root)
        mgr.add('fetch', {'command': 'A'}, scope='global')
        mgr.remove('fetch', scope='project')
        resolver = ConfigResolver(global_root, project_root)
        resolved = resolver.resolve_mcp()
        assert resolved.mcp_servers['fetch']['enabled'] is False

    def test_case6_session_reenables(self, tmp_roots):
        global_root, project_root = tmp_roots
        mgr = MCPConfigManager(global_root, project_root)
        mgr.add('fetch', {'command': 'A', 'enabled': False}, scope='global')
        resolver = ConfigResolver(global_root, project_root)
        resolved = resolver.resolve_mcp(
            session_override={'fetch': {'enabled': True}})
        assert resolved.mcp_servers['fetch']['enabled'] is True

    def test_case7_mcp_false_not_in_mcp_servers(self, tmp_roots):
        global_root, project_root = tmp_roots
        mgr = MCPConfigManager(global_root, project_root)
        mgr.add('filesystem', {'command': 'A'}, scope='global')
        agent_cfg = OmegaConf.create({
            'tools': {
                'filesystem': {'mcp': False, 'command': 'B'},
            },
        })
        resolver = ConfigResolver(global_root, project_root, agent_config=agent_cfg)
        resolved = resolver.resolve_mcp()
        assert 'filesystem' not in resolved.mcp_servers

    def test_merge_enabled_inheritance(self):
        base = {'command': 'A', 'enabled': False}
        override = {'command': 'B'}
        merged = merge_mcp_layers({'fetch': base}, {'fetch': override})
        assert merged['fetch']['command'] == 'B'
        assert merged['fetch']['enabled'] is False

    def test_resolve_mcp_all_layers_builtin_shadow(self, tmp_roots):
        global_root, project_root = tmp_roots
        mgr = MCPConfigManager(global_root, project_root)
        mgr.add('filesystem', {'command': 'A'}, scope='global')
        agent_cfg = OmegaConf.create({
            'tools': {
                'filesystem': {'mcp': False, 'command': 'B'},
            },
        })
        resolver = ConfigResolver(global_root, project_root, agent_config=agent_cfg)
        merged = resolver.resolve_mcp_all_layers()
        assert 'filesystem' not in merged


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('first', ['workspace', 'manager'])
def test_mcp_transactions_share_workspace_lock(tmp_roots, monkeypatch, legacy, first):
    from ms_agent.project.workspace import Workspace

    home, root = tmp_roots
    internal = root / ('.ms-agent' if legacy else '.ms_agent')
    internal.mkdir()
    path = internal / 'mcp.json'
    path.write_text(json.dumps({'mcpServers': {'original': {'command': 'old'}}}))
    manager = MCPConfigManager(home, root)
    workspace = Workspace(root)
    relative = str(path.relative_to(root))
    paused, proceed, attempted = (Event() for _ in range(3))
    original_load = manager._load_scope_raw
    original_lock = workspace.write_lock

    def observed_lock():
        attempted.set()
        return original_lock()

    def paused_load(scope):
        result = original_load(scope)
        if scope == 'project':
            paused.set()
            assert proceed.wait(5)
        return result

    editor_content = json.dumps({'mcpServers': {'user-first': {'command': 'edited'}}})
    with ThreadPoolExecutor(max_workers=2) as pool:
        if first == 'manager':
            monkeypatch.setattr(manager, '_load_scope_raw', paused_load)
            monkeypatch.setattr(workspace, 'write_lock', observed_lock)
            managed = pool.submit(manager.add, 'added', {'command': 'new'})
            assert paused.wait(5)
            edited = pool.submit(workspace.write_file, relative, editor_content)
            try:
                assert attempted.wait(5)
                assert not edited.done()
            finally:
                proceed.set()
        else:
            def edit():
                with workspace.write_lock():
                    paused.set()
                    assert proceed.wait(5)
                    workspace.write_file(relative, editor_content)

            # Probe admission, not a guessed sleep: no settings lock may precede
            # the canonical root lock in the manager transaction.
            import ms_agent.config.mcp_manager as module
            original_file_lock = module.file_lock

            def observed_file_lock(resource, *args, **kwargs):
                if kwargs.get('directory'):
                    attempted.set()
                return original_file_lock(resource, *args, **kwargs)

            monkeypatch.setattr(module, 'file_lock', observed_file_lock)
            edited = pool.submit(edit)
            assert paused.wait(5)
            managed = pool.submit(manager.add, 'added', {'command': 'new'})
            try:
                assert attempted.wait(5)
                assert not managed.done()
            finally:
                proceed.set()
        managed.result(timeout=5)
        edited.result(timeout=5)
    saved = json.loads(path.read_text())['mcpServers']
    assert list(saved) == (['user-first', 'added'] if first == 'workspace' else ['user-first'])
    assert saved['user-first']['command'] == 'edited'


@pytest.mark.parametrize('scope', ['global', 'project'])
@pytest.mark.parametrize('phase', ['first-before', 'first-after', 'last-before', 'last-after', 'backup'])
def test_scope_snapshot_io_failures_preserve_files(tmp_roots, monkeypatch, scope, phase):
    import ms_agent.config.mcp_manager as module

    home, root = tmp_roots
    manager = MCPConfigManager(home, root)
    manager.add('old', {'command': 'original', 'meta': {'custom': 'retained'}}, scope=scope)
    paths = ([manager.global_settings_path, manager.global_mcp_path] if scope == 'global'
             else [manager.project_mcp_path])
    before = {path: path.read_bytes() for path in paths}
    real_write = manager._write_json
    failed_path = paths[0] if phase.startswith('first') else paths[-1]

    def fail_write(path, data):
        if path == failed_path and phase.endswith('before'):
            raise OSError(errno.ENOSPC, 'injected full disk')
        real_write(path, data)
        if path == failed_path and phase.endswith('after'):
            raise OSError(errno.ENOSPC, 'injected full disk')

    if phase == 'backup':
        monkeypatch.setattr(module.tempfile, 'mkstemp', lambda **_kw:
                            (_ for _ in ()).throw(OSError(errno.ENOSPC, 'backup full disk')))
    else:
        monkeypatch.setattr(manager, '_write_json', fail_write)
    with pytest.raises(OSError):
        with manager.edit_scope(scope) as raw:
            raw.clear()
            raw['new'] = {'command': 'replacement'}
    assert {path: path.read_bytes() for path in paths} == before
    assert not list(home.rglob('*.rollback-*'))
    assert not list(root.rglob('*.rollback-*'))


@pytest.mark.parametrize('scope', ['global', 'project'])
def test_scope_snapshot_validation_and_order(tmp_roots, scope):
    home, root = tmp_roots
    manager = MCPConfigManager(home, root)
    manager.add('first', {'command': 'one'}, scope=scope)
    manager.add('mask', {'enabled': False, '_removed': True}, scope=scope)
    manager.add('last', {'command': 'two'}, scope=scope)
    before = manager._load_scope_raw(scope)
    with pytest.raises(ValueError):
        with manager.edit_scope(scope) as raw:
            raw.clear()
            raise ValueError('validation failed')
    assert manager._load_scope_raw(scope) == before
    with manager.edit_scope(scope) as raw:
        desired = {name: raw[name] for name in ['last', 'mask', 'first']}
        raw.clear()
        raw.update(desired)
    assert list(manager._load_scope_raw(scope)) == ['last', 'mask', 'first']
    assert manager._load_scope_raw(scope)['mask']['_removed'] is True


def test_global_mirror_failure_keeps_unrelated_settings(tmp_roots, monkeypatch):
    home, root = tmp_roots
    manager = MCPConfigManager(home, root)
    manager.global_settings_path.write_text(json.dumps({'providers': {'custom': {'base_url': 'kept'}}}))
    manager.add('original', {'command': 'old'}, scope='global')
    before = manager.global_settings_path.read_bytes()
    real_write = manager._write_json

    def fail_mirror(path, data):
        if path == manager.global_mcp_path:
            raise OSError(errno.ENOSPC, 'mirror full disk')
        real_write(path, data)

    monkeypatch.setattr(manager, '_write_json', fail_mirror)
    with pytest.raises(OSError):
        manager.update('original', {'command': 'replacement'}, scope='global')
    assert manager.global_settings_path.read_bytes() == before
    assert manager.get('original', 'global')['command'] == 'old'


def test_global_snapshot_preserves_legacy_only_entries_and_order(tmp_roots):
    home, root = tmp_roots
    manager = MCPConfigManager(home, root)
    manager.global_settings_path.write_text(json.dumps({
        'unrelated': {'retained': True},
        'mcp_servers': {'settings-first': {'command': 'primary'}},
    }))
    manager.global_mcp_path.write_text(json.dumps({'mcpServers': {
        'legacy-first': {'command': 'legacy'},
        'settings-first': {'command': 'must-not-win'},
    }}))
    with manager.edit_scope('global') as raw:
        assert list(raw) == ['settings-first', 'legacy-first']
        raw['new-last'] = {'command': 'new'}
    settings = json.loads(manager.global_settings_path.read_text())
    mirror = json.loads(manager.global_mcp_path.read_text())['mcpServers']
    assert settings['unrelated'] == {'retained': True}
    assert settings['mcp_servers'] == mirror
    assert list(mirror) == ['settings-first', 'legacy-first', 'new-last']
    assert mirror['settings-first']['command'] == 'primary'


def test_failed_first_global_snapshot_removes_new_mirrors(tmp_roots, monkeypatch):
    home, root = tmp_roots
    manager = MCPConfigManager(home, root)
    real_write = manager._write_json

    def fail_after_mirror(path, data):
        real_write(path, data)
        if path == manager.global_mcp_path:
            raise OSError(errno.ENOSPC, 'full disk after second new mirror')

    monkeypatch.setattr(manager, '_write_json', fail_after_mirror)
    with pytest.raises(OSError):
        with manager.edit_scope('global') as raw:
            raw['new'] = {'command': 'replacement'}
    assert not manager.global_settings_path.exists()
    assert not manager.global_mcp_path.exists()
