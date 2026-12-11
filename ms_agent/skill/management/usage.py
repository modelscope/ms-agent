"""Short mutation gates and crash-safe, cross-process leases for Skill readers.

No thread-owned configuration lock is held across an await. Each running turn
owns a separate OS-locked lease file; a process crash releases that lock. The
gate serializes admission with a synchronous filesystem commit.
"""
from __future__ import annotations

import os
import asyncio
import uuid
import json
import hashlib
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ms_agent.utils.file_lock import file_lock

from .models import SkillManagementError


def managed_skill_trees(paths, *, global_dir=None):
    """Identify managed ancestors without writing state in ordinary sources."""
    from ms_agent.project.paths import global_home

    homes = {global_home().resolve()}
    if global_dir is not None:
        homes.add(Path(global_dir).expanduser().resolve())
    trees = set()
    for value in paths:
        if not isinstance(value, (str, Path)):
            continue
        path = Path(value).expanduser().resolve()
        for candidate in (path, *path.parents):
            if candidate.name == 'skills' and (
                    candidate.parent.name in ('.ms_agent', '.ms-agent')
                    or candidate.parent in homes
                    or (candidate.parent / 'skill-installs.json').exists()):
                trees.add(candidate)
                break
    return trees


def _admission_directory():
    return Path.home() / '.cache' / 'ms-agent' / 'skill-admission'


@contextmanager
def skill_admission():
    """Keep admission locks outside replaceable project and profile state."""
    from ms_agent.project.paths import global_home

    key = hashlib.sha256(os.path.normcase(
        str(global_home().resolve())).encode()).hexdigest()
    with file_lock(_admission_directory() / key):
        yield


def _alias_directory():
    from ms_agent.project.paths import global_home

    return global_home() / 'skill-state' / 'active-aliases'


def _ownership_directory():
    from ms_agent.project.paths import global_home

    key = hashlib.sha256(os.path.normcase(
        str(global_home().resolve())).encode()).hexdigest()
    return _admission_directory() / key / 'readers'


def _active_state_aliases():
    aliases = set()
    for directory in {_alias_directory().resolve(), _ownership_directory()}:
        if not directory.exists():
            continue
        with file_lock(directory / 'index-gate'):
            for path in directory.glob('*.json'):
                try:
                    fd = os.open(path, os.O_RDWR)
                except FileNotFoundError:
                    continue
                stale = False
                try:
                    try:
                        _lock(fd)
                    except OSError:
                        # Windows byte locks deny reads of the locked ownership byte.
                        os.lseek(fd, 1, os.SEEK_SET)
                        with os.fdopen(os.dup(fd), encoding='utf-8') as stream:
                            data = json.load(stream)
                        aliases.add((Path(data['tree']), Path(data['state']),
                                     Path(data['readers']),
                                     Path(data.get('directory', directory))))
                    else:
                        stale = True
                finally:
                    os.close(fd)
                if stale:
                    path.unlink(missing_ok=True)
    return aliases


def managed_skill_state_aliases(root: Path):
    from ms_agent.project.paths import global_home

    states = {root / internal / 'skill-state'
              for internal in ('.ms_agent', '.ms-agent')}
    states.add(global_home() / 'skill-state')
    if (root.name.casefold() in ('.ms_agent', '.ms-agent')
            or root == global_home().resolve()
            or (root / 'skill-installs.json').exists()):
        states.add(root / 'skill-state')
    aliases = set()
    for state in states:
        tree, resolved = (state.parent / 'skills').resolve(), state.resolve()
        if state != resolved:
            aliases.add((tree, resolved))
        for name in ('readers', 'active-aliases'):
            child = (state / name).resolve()
            if child != resolved / name:
                aliases.add((tree, child))
    for tree, state, readers, directory in _active_state_aliases():
        protected = (state, readers, directory)
        if (tree.is_relative_to(root) or root.is_relative_to(tree)
                or any(path.is_relative_to(root) or root.is_relative_to(path)
                       for path in protected)):
            aliases.update((tree, path) for path in protected)
    return aliases


def _register_state_alias(tree: Path):
    from ms_agent.project.paths import global_home

    state = tree.parent / 'skill-state'
    resolved = state.resolve()
    readers = (state / 'readers').resolve()
    parent = state.parent
    if (state == resolved and readers == resolved / 'readers'
            and (parent.name.casefold() in ('.ms_agent', '.ms-agent')
                 or parent == global_home().resolve()
                 or (parent / 'skill-installs.json').exists())):
        return None
    return _register_record(_alias_directory().resolve(), tree, resolved,
                            readers)


def _register_record(directory, tree, state, readers, *, alias_directory=None):
    with file_lock(directory / 'index-gate'):
        path = directory / (uuid.uuid4().hex + '.json')
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            data = {'tree': str(tree), 'state': str(state),
                    'readers': str(readers)}
            if alias_directory is not None:
                data['directory'] = str(alias_directory)
            os.write(fd, b'1' + json.dumps(data).encode())
            _lock(fd)
            return path.resolve(), fd
        except BaseException:
            os.close(fd)
            path.unlink(missing_ok=True)
            raise


def scope_skill_trees(manager, paths, project_path=None):
    """Include both possible managed layouts before the first installation."""
    global_tree = manager.global_skills_tree().resolve()
    if project_path is None:
        defaults = {global_tree}
    else:
        root = Path(project_path).expanduser().resolve()
        defaults = {root / internal / 'skills'
                    for internal in ('.ms_agent', '.ms-agent')}
    return defaults | managed_skill_trees(paths, global_dir=global_tree.parent)


@contextmanager
def skill_scope_read(manager, project_path=None, *, include_global=False,
                     input_paths=()):
    """Gate configured and input managed trees before locking configuration."""
    from ms_agent.skill.sources import SkillSourceType, parse_skill_source

    input_paths = tuple(input_paths)

    def settings():
        return (manager.load_project(project_path) if project_path else
                manager.load_global())

    def trees_for(data):
        sources = [parse_skill_source(str(raw))
                   for raw in data.get('sources', [])]
        paths = [source.path for source in sources
                 if source.type == SkillSourceType.LOCAL_DIR and source.path]
        return scope_skill_trees(manager, [*paths, *input_paths], project_path)

    defaults = scope_skill_trees(manager, [], project_path)
    config_paths = {tree.parent / 'skills.json' for tree in defaults}
    if include_global:
        config_paths.add(manager.global_skills_tree().resolve().parent
                         / 'skills.json')
    while True:
        trees = trees_for(settings())
        with skill_read(trees), ExitStack() as stack:
            for path in sorted(config_paths):
                stack.enter_context(file_lock(path))
            current = settings()
            if trees_for(current) <= trees:
                yield current
                return


def _lock(fd):
    if os.name == 'nt':
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _gate(tree: Path) -> Path:
    return tree.parent / 'skill-state' / 'content-gate'


def _readers(tree: Path) -> Path:
    return tree.parent / 'skill-state' / 'readers'


class SkillUseLease:

    def __init__(self, trees=(), *, manager=None, project_path=None,
                 input_paths=()):
        global_dir = (manager.global_skills_tree().resolve().parent
                      if manager is not None else None)
        self.trees = sorted({Path(p).resolve() for p in trees}
                            | managed_skill_trees(input_paths,
                                                  global_dir=global_dir))
        self.manager = manager
        self.project_path = project_path
        self.files = []
        self.aliases = []
        self.ownerships = []

    def __enter__(self):
        with skill_admission():
            if self.manager is not None:
                return self._enter_scope()
            return self._enter_trees()

    def _enter_scope(self):
        from ms_agent.skill.sources import SkillSourceType, parse_skill_source

        manager = self.manager
        defaults = (scope_skill_trees(manager, [])
                    | scope_skill_trees(manager, [], self.project_path))
        explicit_trees = set(self.trees)
        config_paths = {tree.parent / 'skills.json' for tree in defaults}

        def trees_for(data):
            sources = [parse_skill_source(str(raw))
                       for raw in data.get('sources', [])]
            paths = [source.path for source in sources
                     if source.type == SkillSourceType.LOCAL_DIR and source.path]
            return defaults | explicit_trees | managed_skill_trees(
                paths, global_dir=manager.global_skills_tree().resolve().parent)

        while True:
            trees = trees_for(manager.load_merged(self.project_path))
            with skill_read(trees), ExitStack() as stack:
                for path in sorted(config_paths):
                    stack.enter_context(file_lock(path))
                current = manager.load_merged(self.project_path)
                if trees_for(current) <= trees:
                    self.trees = sorted(trees)
                    return self._enter_trees()

    def _enter_trees(self):
        try:
            for tree in self.trees:
                with file_lock(_gate(tree)):
                    alias = _register_state_alias(tree)
                    if alias is not None:
                        self.aliases.append(alias)
                    readers = _readers(tree)
                    readers.mkdir(parents=True, exist_ok=True)
                    path = readers.resolve() / (uuid.uuid4().hex + '.lease')
                    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL,
                                 0o600)
                    try:
                        os.write(fd, b'1')
                        _lock(fd)
                    except BaseException:
                        os.close(fd)
                        path.unlink(missing_ok=True)
                        raise
                    self.files.append((path, fd))
                    self.ownerships.append(_register_record(
                        _ownership_directory(), tree,
                        (tree.parent / 'skill-state').resolve(), readers.resolve(),
                        alias_directory=_alias_directory().resolve()))
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        while self.files:
            path, fd = self.files.pop()
            os.close(fd)
            path.unlink(missing_ok=True)
        for records in (self.aliases, self.ownerships):
            while records:
                path, fd = records[-1]
                with file_lock(path.parent / 'index-gate'):
                    records.pop()
                    os.close(fd)
                    path.unlink(missing_ok=True)

    def release_ownership(self):
        # Leave stale records for the locked registry sweep if cleanup timed out.
        for records in (self.files, self.aliases, self.ownerships):
            while records:
                _, fd = records.pop()
                os.close(fd)

    def __exit__(self, *args):
        self.close()


def close_skill_lease(lease):
    try:
        lease.close()
    except Exception:
        from ms_agent.utils.logger import get_logger

        get_logger().warning('Skill lease cleanup failed', exc_info=True)
        lease.release_ownership()


@contextmanager
def skill_mutation(tree: Path, *, allow_busy=False):
    """Reject active readers and serialize all cooperating mutations."""
    tree = Path(tree).resolve()
    with file_lock(_gate(tree)):
        aliases = _active_state_aliases()
        if not allow_busy and any(owner == tree for owner, _, _, _ in aliases):
            raise SkillManagementError('SKILL_BUSY',
                                       'Task running. Try again later.')
        readers = {_readers(tree).resolve()}
        readers.update(actual for owner, _, actual, _ in aliases if owner == tree)
        for directory in sorted(readers):
            for path in directory.glob('*.lease') if directory.exists() else ():
                try:
                    fd = os.open(path, os.O_RDWR)
                except FileNotFoundError:
                    continue
                stale = False
                try:
                    try:
                        _lock(fd)
                    except OSError:
                        if not allow_busy:
                            raise SkillManagementError(
                                'SKILL_BUSY',
                                'Task running. Try again later.') from None
                    else:
                        # No live owner: a crashed process may have left the path.
                        stale = True
                finally:
                    os.close(fd)
                if stale:
                    path.unlink(missing_ok=True)
        yield


@contextmanager
def skill_read(trees):
    """Protect short catalog/file reads against the two-rename commit gap."""
    with ExitStack() as stack:
        for tree in sorted({Path(p).resolve() for p in trees}):
            stack.enter_context(file_lock(_gate(tree)))
        yield


class SkillTurnLock(asyncio.Lock):
    """A host's existing turn lock can own the startup-to-completion lease."""

    def __init__(self):
        super().__init__()
        self.skill_lease = None

    def release_skill_lease(self):
        if self.skill_lease is None:
            return
        close_skill_lease(self.skill_lease)
        self.skill_lease = None

    def release(self):
        try:
            self.release_skill_lease()
        finally:
            super().release()
