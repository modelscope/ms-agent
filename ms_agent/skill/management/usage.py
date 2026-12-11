"""Short mutation gates and crash-safe, cross-process leases for Skill readers.

No thread-owned configuration lock is held across an await. Each running turn
owns a separate OS-locked lease file; a process crash releases that lock. The
gate serializes admission with a synchronous filesystem commit.
"""
from __future__ import annotations

import os
import asyncio
import uuid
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


def managed_skill_state_aliases(root: Path):
    from ms_agent.project.paths import global_home

    states = {root / 'skill-state', global_home() / 'skill-state'}
    for parent, directories, _ in os.walk(root):
        states.update(Path(parent) / name for name in directories
                      if name.casefold() == 'skill-state')
    aliases = {}
    for state in states:
        if not state.is_symlink():
            continue
        tree = state.parent / 'skills'
        if (state.parent.name.casefold() in ('.ms_agent', '.ms-agent')
                or tree.resolve() in managed_skill_trees([tree])):
            aliases[tree.resolve()] = state
    return aliases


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

    def __enter__(self):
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
                    readers = _readers(tree)
                    readers.mkdir(parents=True, exist_ok=True)
                    path = readers / (uuid.uuid4().hex + '.lease')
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
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        while self.files:
            path, fd = self.files.pop()
            os.close(fd)
            path.unlink(missing_ok=True)

    def __exit__(self, *args):
        self.close()


@contextmanager
def skill_mutation(tree: Path, *, allow_busy=False):
    """Reject active readers and serialize all cooperating mutations."""
    with file_lock(_gate(tree)):
        readers = _readers(tree)
        for path in readers.glob('*.lease') if readers.exists() else ():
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

    def release(self):
        if self.skill_lease is not None:
            self.skill_lease.close()
            self.skill_lease = None
        super().release()
