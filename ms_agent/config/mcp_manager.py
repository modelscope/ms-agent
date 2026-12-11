# Copyright (c) ModelScope Contributors. All rights reserved.
"""Persistent CRUD for global and project MCP server definitions."""
from __future__ import annotations

import copy
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from contextlib import contextmanager, ExitStack
from typing import Any, Dict, Literal, Optional

from ms_agent.utils.file_lock import file_lock
from ms_agent.utils.json_store import read_json
from ms_agent.utils.atomic_file import atomic_write_json
from ms_agent.config.env import Env
from ms_agent.config.mcp_schema import normalize_mcp_server_entry

MCPScope = Literal['global', 'project', 'merged']


class MCPConfigManager:
    """Global / project two-level MCP configuration persistence."""

    def __init__(
        self,
        global_root: Path | str,
        project_root: Path | str | None = None,
    ):
        self.global_root = Path(global_root).expanduser()
        self.project_root = (
            Path(project_root).expanduser() if project_root else None)

    # ── paths ──────────────────────────────────────────────────────────

    @property
    def global_settings_path(self) -> Path:
        return self.global_root / 'settings.json'

    @property
    def global_mcp_path(self) -> Path:
        return self.global_root / 'mcp.json'

    @property
    def project_mcp_path(self) -> Path:
        if self.project_root is None:
            raise ValueError('project_root is required for project scope')
        from ms_agent.project.paths import project_internal_file
        return project_internal_file(self.project_root, 'mcp.json')

    @contextmanager
    def transaction_lock(self):
        # Workspace content precedes settings and project config, for reads as
        # well as writes. Raw Workspace edits must serialize with SDK snapshots.
        with ExitStack() as stack:
            if self.project_root is not None:
                stack.enter_context(
                    file_lock(self.project_root, directory=True))
            stack.enter_context(file_lock(self.global_settings_path))
            stack.enter_context(file_lock(self.global_mcp_path))
            if self.project_root is not None:
                stack.enter_context(file_lock(self.project_mcp_path))
            yield

    @contextmanager
    def edit_scope(self, scope: Literal['global', 'project'], *,
                   companion_paths=()):
        """Publish one ordered snapshot and restore companion files on failure."""
        if scope not in ('global', 'project'):
            raise ValueError(f'Invalid MCP scope: {scope}')
        companion_paths = sorted({Path(path) for path in companion_paths})
        with self.transaction_lock(), ExitStack() as stack:
            for path in companion_paths:
                stack.enter_context(file_lock(path))
            with self._rollback_files(companion_paths):
                raw = copy.deepcopy(self._load_scope_raw(scope))
                yield raw
                self._save_scope_raw(scope, raw)

    def _read_json(self, path: Path) -> Dict[str, Any]:
        return read_json(path)

    def _write_json(self, path: Path, data: Dict[str, Any]) -> None:
        with file_lock(path):
            if path == self.global_settings_path:
                from .secrets import write_managed_config
                write_managed_config(path, data, home=self.global_root)
            else:
                atomic_write_json(path, data)

    def _load_scope_raw(
            self, scope: Literal['global',
                                 'project']) -> Dict[str, Dict[str, Any]]:
        if scope == 'global':
            servers: Dict[str, Dict[str, Any]] = {}
            settings = self._read_json(self.global_settings_path)
            if isinstance(settings.get('mcp_servers'), dict):
                servers.update(settings['mcp_servers'])
            mcp_file = self._read_json(self.global_mcp_path)
            file_servers = mcp_file.get('mcpServers', mcp_file)
            if isinstance(file_servers, dict):
                for name, entry in file_servers.items():
                    servers.setdefault(name, entry)
            return servers

        assert self.project_root is not None
        mcp_file = self._read_json(self.project_mcp_path)
        file_servers = mcp_file.get('mcpServers', mcp_file)
        return dict(file_servers) if isinstance(file_servers, dict) else {}

    def _save_scope_raw(
        self,
        scope: Literal['global', 'project'],
        servers: Dict[str, Dict[str, Any]],
    ) -> None:
        if scope == 'global':
            # Keep the compatibility mirror and unrelated settings together.
            settings = self._read_json(self.global_settings_path)
            settings['mcp_servers'] = copy.deepcopy(servers)
            writes = [(self.global_settings_path, settings),
                      (self.global_mcp_path, {'mcpServers': servers})]
        else:
            writes = [(self.project_mcp_path, {'mcpServers': servers})]

        with self._rollback_files(path for path, _ in writes):
            for path, data in writes:
                self._write_json(path, data)

    @contextmanager
    def _rollback_files(self, paths):
        # Preallocate rollback bytes so ENOSPC after publication remains reversible.
        with ExitStack() as cleanup:
            backups = {}
            retained = set()

            def remove_backup(backup):
                if backup not in retained:
                    backup.unlink(missing_ok=True)

            for value in dict.fromkeys(paths):
                path = Path(value)
                if not path.exists():
                    backups[path] = None
                    continue
                fd, name = tempfile.mkstemp(dir=path.parent,
                                           prefix=f'.{path.name}.rollback-')
                backup = Path(name)
                cleanup.callback(remove_backup, backup)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(path.read_bytes())
                backup.chmod(path.stat().st_mode & 0o777)
                backups[path] = backup
            try:
                yield
            except BaseException as error:
                failures = []
                for path, backup in reversed(list(backups.items())):
                    try:
                        if backup is None:
                            path.unlink(missing_ok=True)
                        elif (not path.exists()
                              or path.read_bytes() != backup.read_bytes()):
                            os.replace(backup, path)
                    except OSError as rollback_error:
                        if backup is not None:
                            retained.add(backup)
                        failures.append(rollback_error)
                if failures:
                    raise RuntimeError('MCP commit and rollback failed; '
                                       'configuration recovery is required') from error
                raise

    def _normalize_scope(
        self,
        servers: Dict[str, Dict[str, Any]],
        *,
        source: Literal['global', 'project'],
    ) -> Dict[str, Dict[str, Any]]:
        result: Dict[str, Dict[str, Any]] = {}
        for name, entry in servers.items():
            normalized = normalize_mcp_server_entry(entry, source=source)
            if normalized is not None:
                result[name] = normalized
        return result

    # ── CRUD ───────────────────────────────────────────────────────────

    def list(self, scope: MCPScope = 'merged') -> Dict[str, Dict[str, Any]]:
        with self.transaction_lock():
            if scope == 'global':
                return self._normalize_scope(
                    self._load_scope_raw('global'), source='global')
            if scope == 'project':
                return self._normalize_scope(
                    self._load_scope_raw('project'), source='project')
            global_servers = self._normalize_scope(
                self._load_scope_raw('global'), source='global')
            project_servers: Dict[str, Dict[str, Any]] = {}
            if self.project_root is not None:
                project_servers = self._normalize_scope(
                    self._load_scope_raw('project'), source='project')
            from ms_agent.config.mcp_schema import merge_mcp_layers
            return merge_mcp_layers(global_servers, project_servers)

    def get(self,
            name: str,
            scope: MCPScope = 'merged') -> Optional[Dict[str, Any]]:
        servers = self.list(scope)
        entry = servers.get(name)
        return copy.deepcopy(entry) if entry else None

    def add(
        self,
        name: str,
        server: Dict[str, Any],
        scope: Literal['global', 'project'] = 'project',
    ) -> None:
        with self.transaction_lock():
            raw = self._load_scope_raw(scope)
            entry = copy.deepcopy(server)
            entry.setdefault('enabled', True)
            entry.setdefault(
                'meta',
                {
                    'added_at': datetime.now(timezone.utc).isoformat(),
                },
            )
            raw[name] = entry
            self._save_scope_raw(scope, raw)

    def update(
        self,
        name: str,
        patch: Dict[str, Any],
        scope: Literal['global', 'project'] = 'project',
    ) -> None:
        with self.transaction_lock():
            raw = self._load_scope_raw(scope)
            if name not in raw:
                raise KeyError(
                    f'MCP server not found in {scope} scope: {name}')
            merged = copy.deepcopy(raw[name])
            merged.update(copy.deepcopy(patch))
            raw[name] = merged
            self._save_scope_raw(scope, raw)

    def remove(self,
               name: str,
               scope: Literal['global', 'project'] = 'project',
               *, mask_global: bool = True) -> None:
        """Remove or mask a server.

        Project scope masks a global server (``enabled: false``) without
        deleting the global definition. Set ``mask_global=False`` to remove
        only a project override. Global scope deletes the entry.
        """
        with self.transaction_lock():
            raw = self._load_scope_raw(scope)
            if scope == 'project' and mask_global:
                raw[name] = {'enabled': False, '_removed': True}
            elif name in raw:
                del raw[name]
            else:
                raise KeyError(f'MCP server not found in global scope: {name}')
            self._save_scope_raw(scope, raw)

    def set_enabled(
        self,
        name: str,
        enabled: bool,
        scope: Literal['global', 'project'] = 'project',
    ) -> None:
        with self.transaction_lock():
            raw = self._load_scope_raw(scope)
            if name not in raw:
                if scope == 'project':
                    raw[name] = {'enabled': enabled}
                else:
                    raise KeyError(
                        f'MCP server not found in {scope} scope: {name}')
            else:
                raw[name]['enabled'] = enabled
                raw[name].pop('_removed', None)
            self._save_scope_raw(scope, raw)

    # ── import / export ──────────────────────────────────────────────────

    def import_cursor_format(self,
                             path: Path | str,
                             merge: bool = True) -> int:
        path = Path(path).expanduser()
        data = self._read_json(path)
        incoming = data.get('mcpServers', data)
        if not isinstance(incoming, dict):
            return 0
        with self.transaction_lock():
            raw = self._load_scope_raw('global') if merge else {}
            count = 0
            for name, entry in incoming.items():
                if not isinstance(entry, dict):
                    continue
                raw[name] = copy.deepcopy(entry)
                raw[name].setdefault('enabled', True)
                count += 1
            self._save_scope_raw('global', raw)
            return count

    def export_mcp_json(
        self,
        path: Path | str,
        scope: MCPScope = 'merged',
        *,
        redact_secrets: bool = True,
    ) -> None:
        servers = self.list(scope)
        if redact_secrets:
            servers = self._redact_servers(servers)
        self._write_json(Path(path).expanduser(), {'mcpServers': servers})

    @staticmethod
    def _redact_servers(
            servers: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        redacted: Dict[str, Dict[str, Any]] = {}
        secret_keys = {
            'api_key', 'token', 'secret', 'password', 'authorization'
        }
        for name, entry in servers.items():
            item = copy.deepcopy(entry)
            env = item.get('env')
            if isinstance(env, dict):
                item['env'] = {
                    k: '***' if any(s in k.lower() for s in secret_keys) else v
                    for k, v in env.items()
                }
            headers = item.get('headers')
            if isinstance(headers, dict):
                item['headers'] = {
                    k: '***' if any(s in k.lower() for s in secret_keys) else v
                    for k, v in headers.items()
                }
            redacted[name] = item
        return redacted

    def resolve_env(self, server: Dict[str, Any]) -> Dict[str, str]:
        """Fill empty env values from ``Env.load_env()`` (same as MCPClient)."""
        envs = Env.load_env()
        env_dict = copy.deepcopy(server.get('env') or {})
        return {
            key: value if value else envs.get(key, '')
            for key, value in env_dict.items()
        }
