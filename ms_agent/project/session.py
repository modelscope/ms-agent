from __future__ import annotations

import shutil
import uuid
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING

from ms_agent.project.store import JSONFileStore
from ms_agent.project.types import Project, Session, SessionStatus, _now_iso
from ms_agent.utils.file_lock import locked

if TYPE_CHECKING:
    from ms_agent.session.session_log import SessionLog


class SessionManager:
    """Session lifecycle management, bound to a Project.

    Responsibility split:
    - SessionManager: CRUD + metadata (create/list/status/delete)
    - SessionLog (feat/memory_update): message persistence + context assembly
    - Linked via session_key
    """

    META_FILE = 'session.json'

    def __init__(self,
                 project: Project,
                 *,
                 base_dir: str | Path | None = None,
                 auto_initialize: bool = True,
                 require_project: bool = False) -> None:
        from ms_agent.project.paths import global_home
        self._project = project
        self._base = Path(base_dir).expanduser().resolve(
        ) if base_dir is not None else global_home().resolve()
        self._projects_root = self._base / 'projects'
        self._sessions_dir = self._projects_root / project.id / 'sessions'
        self._legacy_dir = Path(project.path) / '.ms-agent' / 'sessions'
        self._migration_marker = self._projects_root / project.id / '.sessions-migrated'
        self._require_project = require_project
        if auto_initialize:
            self.initialize()

    def _check_project(self) -> None:
        if self._require_project:
            from ms_agent.project.manager import ProjectManager
            if ProjectManager(
                    str(self._base), auto_initialize=False).get(
                        self._project.id) is None:
                raise ValueError(f'Project {self._project.id} not found')

    @locked(lambda self: self._projects_root)
    def initialize(self) -> None:
        """Prepare session storage and resume legacy copies without overwrites."""
        self._check_project()
        if not self._migration_marker.exists() and self._legacy_dir.is_dir():
            import os
            import tempfile
            for source in self._legacy_dir.rglob('*'):
                if not source.is_file():
                    continue
                target = self._sessions_dir / source.relative_to(
                    self._legacy_dir)
                if target.exists():
                    if source.read_bytes() != target.read_bytes():
                        raise ValueError(
                            'Conflicting legacy session data; originals were preserved'
                        )
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(
                    dir=target.parent, prefix='.migration-')
                os.close(fd)
                try:
                    shutil.copyfile(source, temporary)
                    os.replace(temporary, target)
                finally:
                    Path(temporary).unlink(missing_ok=True)
        self._sessions_dir.mkdir(parents=True, exist_ok=True)
        if not self._migration_marker.exists():
            JSONFileStore(self._migration_marker).write({'version': 1})

    @property
    def project(self) -> Project:
        return self._project

    @property
    def sessions_dir(self) -> Path:
        return self._sessions_dir

    def session_id_for_request(self, request_id: str) -> str:
        return uuid.uuid5(uuid.NAMESPACE_URL,
                          f'ms-agent:{self._project.id}:{request_id}').hex[:24]

    @locked(lambda self, *args, **kwargs: self._projects_root)
    def create(self,
               name: str = '',
               model: str | None = None,
               model_provider: str | None = None,
               execution_mode: str | None = None,
               reasoning_efforts: dict | None = None,
               request_id: str | None = None) -> Session:
        self.initialize()
        session_id = (self.session_id_for_request(request_id)
                      if request_id else uuid.uuid4().hex[:12])
        if request_id:
            existing = self.get(session_id)
            if existing is not None:
                return existing
        from ms_agent.config.decision import DecisionSettings, mode
        decision_settings = DecisionSettings(self._base)
        execution_mode = mode(execution_mode or decision_settings.get()['default_execution_mode'])
        if execution_mode == 'decision':
            decision_settings.snapshot()
        session_key = f'session_{session_id}'
        session = Session(
            id=session_id,
            project_id=self._project.id,
            name=name or f'Session {session_id[:6]}',
            model=model,
            model_provider=model_provider,
            reasoning_efforts=reasoning_efforts or {},
            session_key=session_key,
            execution_mode=execution_mode,
        )
        self._save_meta(session)
        return session

    def execution_locked(self, session: Session) -> bool:
        if session.execution_mode_locked_at:
            return True
        path = self._sessions_dir / session.id / f'{session.session_key}.jsonl'
        if not path.exists():
            return False
        from ms_agent.session.replay import read_records
        return self.has_execution_history(read_records(path))

    @staticmethod
    def has_execution_history(records) -> bool:
        """Legacy sessions lack a lock timestamp. Reuse an existing journal read."""
        return any(r.get('role') and r.get('_source') != 'compaction'
                   for r in records)

    @locked(lambda self, *args, **kwargs: self._projects_root)
    def set_execution_mode(self, session_id: str, value: str) -> Session:
        from ms_agent.config.decision import DecisionSettings, mode
        value = mode(value)
        current = self.get(session_id)
        if current is None:
            raise ValueError('Conversation not found')
        if self.execution_locked(current):
            if current.execution_mode != value:
                raise ExecutionModeLocked('execution_mode_locked')
            return current
        settings = DecisionSettings(self._base)
        from ms_agent.utils.file_lock import file_lock
        with file_lock(settings.path):
            if value == 'decision':
                settings.snapshot()
            updated = replace(
                current, execution_mode=value, updated_at=_now_iso())
            self._save_meta(updated)
            try:
                settings.update(default_execution_mode=value)
            except Exception:
                self._save_meta(current)
                raise
        return updated

    @locked(lambda self, *args, **kwargs: self._projects_root)
    def prepare_execution(self, session_id: str) -> Session:
        """Freeze an execution profile before work starts; never update defaults."""
        from ms_agent.config.decision import DecisionSettings
        current = self.get(session_id)
        if current is None:
            raise ValueError('Conversation not found')
        if current.execution_mode_locked_at:
            if current.execution_profile_version != 1:
                raise ValueError('Unsupported execution profile version')
            return current
        cfg = DecisionSettings(self._base).snapshot(
        ) if current.execution_mode == 'decision' else None
        # Never apply a saved experimental route to a new conversation.
        # Already locked sessions above retain their original model selection.
        if cfg and cfg.get('routing', {}).get('enabled'):
            from ms_agent.config.decision import profile
            cfg['routing']['enabled'] = False
            cfg = profile(cfg)
        updated = replace(
            current,
            execution_mode_locked_at=_now_iso(),
            execution_profile=cfg)
        self._save_meta(updated)
        return updated

    def fork(self,
             session_id: str,
             *,
             after_seq: int,
             name: str | None = None,
             request_id: str | None = None) -> Session:
        """Branch after a completed reply without changing its source session."""
        from ms_agent.project.fork import fork_session
        return fork_session(
            self,
            session_id,
            after_seq=after_seq,
            name=name,
            request_id=request_id)

    def get(self, session_id: str) -> Session | None:
        store = self._meta_store(session_id)
        if not store.exists():
            return None
        data = store.read()
        if not data:
            return None
        if 'status' in data and isinstance(data['status'], str):
            data['status'] = SessionStatus(data['status'])
        session = Session(**{
            k: v
            for k, v in data.items() if k in Session.__dataclass_fields__
        })
        # An empty WebUI draft may receive its first messages through the
        # standard-only terminal. Neither restore nor fork may attach today's
        # provider to that history when no decision profile was frozen.
        if (session.execution_mode == 'decision' and not session.execution_profile
                and self.execution_locked(session)):
            return replace(session, execution_mode='standard', execution_profile=None)
        return session

    def list(self) -> list[Session]:
        sessions: list[Session] = []
        try:
            entries = list(self._sessions_dir.iterdir())
        except FileNotFoundError:
            return sessions
        for entry in entries:
            if not entry.is_dir():
                continue
            meta = entry / self.META_FILE
            if meta.exists():
                store = JSONFileStore(meta)
                data = store.read()
                try:
                    if 'status' in data and isinstance(data['status'], str):
                        data['status'] = SessionStatus(data['status'])
                    session = self.get(entry.name)
                    if session is not None:
                        sessions.append(session)
                except (TypeError, KeyError, ValueError):
                    pass
        sessions.sort(key=lambda s: s.created_at, reverse=True)
        return sessions

    def update_status(self, session_id: str, status: SessionStatus) -> Session:
        return self.update(session_id, status=status)

    @locked(lambda self, *args, **kwargs: self._projects_root)
    def update(self,
               session_id: str,
               *,
               preserve_updated_at: bool = False,
               **kwargs: object) -> Session:
        self._check_project()
        old = self.get(session_id)
        if old is None:
            raise ValueError(f'Session {session_id} not found')
        if any(key.startswith('execution_') for key in kwargs):
            raise ValueError(
                'Use set_execution_mode or prepare_execution to change execution settings'
            )
        kwargs['updated_at'] = (
            old.updated_at if preserve_updated_at else _now_iso())
        if 'status' in kwargs and isinstance(kwargs['status'], str):
            kwargs['status'] = SessionStatus(kwargs['status'])
        new = replace(old, **kwargs)
        self._save_meta(new)
        return new

    @locked(lambda self, *args, **kwargs: self._projects_root)
    def update_if(self, session_id: str, *, expected: dict,
                  **kwargs) -> Session | None:
        with self.transaction_lock():
            current = self.get(session_id)
            if current is None:
                return None
            if any(
                    getattr(current, key) != value
                    for key, value in expected.items()):
                return current
            return self.update(session_id, **kwargs)

    def transaction_lock(self):
        from ms_agent.utils.file_lock import file_lock
        return file_lock(self._projects_root)

    @locked(lambda self, *args, **kwargs: self._projects_root)
    def delete(self, session_id: str) -> None:
        session_dir = self._sessions_dir / session_id
        if session_dir.exists():
            shutil.rmtree(session_dir)

    def mark_model_manual(self, session: Session) -> None:
        """An explicit model choice overrides a pending/restored initial route."""
        log = self.get_session_log(session)
        log.commit_initial_model_route({**log.initial_model_route, 'manual': True})

    def routed_model_selection(self, session: Session) -> dict | None:
        """Display the fixed routing result without changing the user's default."""
        if not (session.execution_profile or {}).get('routing', {}).get('enabled'):
            return None
        route = self.get_session_log(session).initial_model_route
        requested = {'provider': session.model_provider, 'model': session.model}
        if route.get('manual') or route.get('requested') != requested:
            return None
        if route.get('reason') == 'selection_pending':
            return None
        selected = route.get('selected') or {}
        return selected if selected.get('provider') and selected.get('model') else None

    def get_session_log(self, session: Session) -> 'SessionLog':
        """Get a SessionLog instance for message read/write.

        Delegates to ms_agent.session.SessionLog from feat/memory_update.
        Falls back to a lightweight stub if that module is not available.
        """
        try:
            from ms_agent.session.session_log import SessionLog
            return SessionLog(
                session_dir=str(self._sessions_dir / session.id),
                session_key=session.session_key,
            )
        except ImportError:
            raise ImportError(
                'ms_agent.session.SessionLog is not available. '
                'Ensure the feat/memory_update branch (PR#912) is merged.')

    # -- internal --

    def _meta_store(self, session_id: str) -> JSONFileStore:
        return JSONFileStore(self._sessions_dir / session_id / self.META_FILE)

    def _save_meta(self, session: Session) -> None:
        session_dir = self._sessions_dir / session.id
        session_dir.mkdir(parents=True, exist_ok=True)
        store = JSONFileStore(session_dir / self.META_FILE)
        data = store.read()
        data.update(asdict(session))
        data['status'] = session.status.value
        store.write(data)


class ExecutionModeLocked(ValueError):
    pass


def persist_logged_session_model(config, model: str,
                                 provider: str | None) -> bool:
    """Write this conversation's model onto its ``session.json``.

    The global default (``settings.json`` ``default_model``) is a separate
    write. New chats copy that default; reopening this chat reads the fields
    stored here and does not change the default. Returns False when ``config``
    is not pointed at a SessionManager directory.
    """
    from omegaconf import OmegaConf

    raw = OmegaConf.select(config, 'session_log.dir', default='') or ''
    session_dir = Path(str(raw)).expanduser()
    if (not raw or session_dir.parent.name != 'sessions'
            or session_dir.parent.parent.parent.name != 'projects'):
        return False
    project_id = session_dir.parent.parent.name
    home = session_dir.parent.parent.parent.parent
    from ms_agent.project.manager import ProjectManager
    project = ProjectManager(str(home), auto_initialize=False).get(project_id)
    if project is None:
        return False
    manager = SessionManager(project, base_dir=home, auto_initialize=False)
    if manager.get(session_dir.name) is None:
        return False
    manager.update(
        session_dir.name,
        model=model or None,
        model_provider=provider or None,
    )
    return True
