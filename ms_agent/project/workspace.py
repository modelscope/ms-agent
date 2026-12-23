from __future__ import annotations

import shutil
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class FileEntry:
    name: str
    type: str
    size: int = 0
    modified: str = ''
    children_count: int = 0


class Workspace:
    """Project workspace file operations. All paths are validated against traversal."""

    def __init__(self, workspace_root: str | Path, *, create: bool = True) -> None:
        self._root = Path(workspace_root).resolve()
        if create:
            self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root(self) -> Path:
        return self._root

    def validate_attachments(self, files: list[dict]) -> None:
        """References name workspace paths. Uploads must also be present."""
        for file in files:
            raw = file['path']
            reference = file.get('reference') is True
            if reference and (not raw or Path(raw).is_absolute()
                              or '..' in Path(raw).parts):
                raise ValueError('Invalid workspace reference')
            try:
                path = self._resolve_safe(raw)
            except PermissionError:
                raise ValueError(
                    f'Attachment is outside the workspace: {raw}') from None
            try:
                mode = path.stat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                # A rename can happen even after admission. The agent can
                # still act on the original path at delivery time.
                if reference:
                    continue
                mode = 0
            except OSError:
                mode = 0
            check = stat.S_ISDIR if file.get('type') == 'folder' else stat.S_ISREG
            if not check(mode):
                raise ValueError(f'Attachment is no longer available: {raw}')

    def list_dir(self, rel_path: str = '.') -> list[FileEntry]:
        target = self._resolve_safe(rel_path)
        if not target.is_dir():
            raise FileNotFoundError(f'Not a directory: {rel_path}')
        entries: list[FileEntry] = []
        for item in sorted(target.iterdir()):
            if item.name.startswith('.'):
                continue
            if item.is_dir():
                children = sum(1 for c in item.iterdir()
                               if not c.name.startswith('.'))
                entries.append(
                    FileEntry(
                        name=item.name, type='dir', children_count=children))
            else:
                stat = item.stat()
                entries.append(
                    FileEntry(
                        name=item.name,
                        type='file',
                        size=stat.st_size,
                        modified=datetime.fromtimestamp(
                            stat.st_mtime, tz=timezone.utc).isoformat(),
                    ))
        return entries

    def read_file(self, rel_path: str) -> str:
        with self.write_lock():
            target = self._resolve_safe(rel_path)
            if not target.is_file():
                raise FileNotFoundError(f'Not a file: {rel_path}')
            return target.read_text(encoding='utf-8')

    @contextmanager
    def write_lock(self):
        """Serialize cooperating writes with version checks on a stable resource."""
        from ms_agent.utils.file_lock import file_lock
        with file_lock(self._root, directory=True):
            yield

    @contextmanager
    def mutation_lock(self, *rel_paths: str):
        """Acquire affected managed Skill gates before the workspace lock."""
        from ms_agent.project.paths import local_internal_dir, memory_dir
        from ms_agent.utils.file_lock import file_lock
        from ms_agent.skill.management.usage import (managed_skill_state_aliases,
                                                     managed_skill_trees,
                                                     skill_admission,
                                                     skill_mutation)

        state_aliases = managed_skill_state_aliases(self.root)
        targets = [self._resolve_mutation_safe(path, state_aliases)
                   for path in rel_paths]
        candidates = list(targets)
        for target in targets:
            if target.is_dir():
                for descendant in target.rglob('*'):
                    if descendant.name == 'skills':
                        candidates.append(descendant)
                    elif descendant.name.casefold() == 'skill-state' and descendant.is_dir():
                        candidates.append(descendant.parent / 'skills')
                    elif descendant.name in ('.ms_agent', '.ms-agent') and descendant.is_dir():
                        candidates.append(descendant / 'skills')
            # Include managed/global roots even before their first installation.
            if target.is_dir():
                candidates.append(target / 'skills')
        trees = managed_skill_trees(candidates)
        alias_gates = {(tree, state) for tree, state in state_aliases
                       if any(state.is_relative_to(target) or target.is_relative_to(tree)
                              or tree.is_relative_to(target) for target in targets)}
        trees.update(tree for tree, _ in alias_gates)
        with ExitStack() as stack:
            # Directory replacement can remove an alias while its first lease
            # is being registered. Ordinary file I/O needs only the local gates.
            if alias_gates or any(target.is_dir() for target in targets):
                stack.enter_context(skill_admission())
            for tree in sorted(trees):
                stack.enter_context(skill_mutation(tree))
            stack.enter_context(self.write_lock())
            latest_aliases = managed_skill_state_aliases(self.root)
            for path in rel_paths:
                target = self._resolve_mutation_safe(path, latest_aliases)
                if any(state.is_relative_to(target) or target.is_relative_to(tree)
                       or tree.is_relative_to(target)
                       for tree, state in latest_aliases - state_aliases):
                    from ms_agent.skill.management.models import SkillManagementError
                    raise SkillManagementError('SKILL_BUSY', 'Task running. Try again later.')
            # Editors outside Workspace use pathname locks for these files.
            # Coordinate replacement of a file or one of its parent folders.
            for resource in (local_internal_dir(self.root) / 'AGENTS.md',
                             memory_dir(self.root) / 'MEMORY.md'):
                if (any(resource.is_relative_to(t) for t in targets)
                        and resource.parent.is_dir()):
                    stack.enter_context(file_lock(resource))
            yield latest_aliases

    def write_file(self, rel_path: str, content: str) -> None:
        with self.mutation_lock(rel_path) as state_aliases:
            target = self._resolve_mutation_safe(rel_path, state_aliases)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')

    def delete(self, rel_path: str) -> None:
        if self._resolve_safe(rel_path) == self._root:
            raise PermissionError('Cannot delete the workspace root')
        with self.mutation_lock(rel_path) as state_aliases:
            target = self._resolve_mutation_safe(rel_path, state_aliases)
            if target == self._root:
                raise PermissionError('Cannot delete the workspace root')
            if not target.exists():
                raise FileNotFoundError(f'Path not found: {rel_path}')
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()

    def import_path(self, source: str) -> None:
        with self.mutation_lock(Path(source).resolve().name) as state_aliases:
            src = Path(source).resolve()
            if not src.exists():
                raise FileNotFoundError(f'Source not found: {source}')

            def validate_target(source: Path, relative: Path) -> Path:
                target = self._resolve_mutation_safe(str(relative), state_aliases)
                if source.is_dir():
                    for child in source.iterdir():
                        validate_target(child, relative / child.name)
                elif target.is_dir():
                    # copy2 appends the source name to directory targets, including copytree leaves.
                    relative = relative / source.name
                    target = self._resolve_mutation_safe(str(relative), state_aliases)
                    if target.is_dir():
                        raise IsADirectoryError(
                            f'Import target is a directory: {relative}')
                return target

            dest = validate_target(src, Path(src.name))
            if src.is_dir():
                shutil.copytree(src, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dest)

    # -- binary / HTTP transfer (WebUI upload & packaged download) --

    def read_bytes(self, rel_path: str) -> bytes:
        with self.write_lock():
            target = self._resolve_safe(rel_path)
            if not target.is_file():
                raise FileNotFoundError(f'Not a file: {rel_path}')
            return target.read_bytes()

    def write_bytes(self, rel_path: str, data: bytes) -> None:
        with self.mutation_lock(rel_path) as state_aliases:
            target = self._resolve_mutation_safe(rel_path, state_aliases)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    def save_upload(self, filename: str, stream, subdir: str = '.') -> str:
        """HTTP upload: write a binary stream (file-like or bytes) into the
        workspace. ``filename`` is basename-only (dir components stripped);
        returns the stored path relative to the workspace root."""
        rel = str(Path(subdir) / Path(filename).name)
        with self.mutation_lock(rel) as state_aliases:
            target = self._resolve_mutation_safe(rel, state_aliases)
            target.parent.mkdir(parents=True, exist_ok=True)
            if hasattr(stream, 'read'):
                with open(target, 'wb') as f:
                    shutil.copyfileobj(stream, f)
            else:
                target.write_bytes(bytes(stream))
            return str(target.relative_to(self._root))

    def zip_download(self, rel_path: str = '.') -> bytes:
        """Package a workspace file/dir into a zip and return the bytes."""
        import io
        import zipfile
        target = self._resolve_safe(rel_path)
        if not target.exists():
            raise FileNotFoundError(f'Path not found: {rel_path}')
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            if target.is_file():
                zf.write(target, target.name)
            else:
                for p in sorted(target.rglob('*')):
                    if p.is_relative_to(self._root / '.locks'):
                        continue
                    if p.is_file():
                        # Skip entries that resolve outside the workspace: a
                        # planted symlink (e.g. -> /etc/passwd) would otherwise
                        # be followed by is_file() and packaged (info leak).
                        try:
                            p.resolve().relative_to(self._root)
                        except ValueError:
                            continue
                        zf.write(p, p.relative_to(target))
        return buf.getvalue()

    def _resolve_mutation_safe(self, rel_path: str, state_aliases=None) -> Path:
        """Keep user mutations away from OS-locked Skill bookkeeping."""
        from ms_agent.skill.management.usage import (_admission_directory,
                                                     is_managed_state_parent,
                                                     managed_skill_state_aliases)

        # Check lexical and resolved paths so symlink aliases cannot hide reserved state.
        target = self._resolve_safe(rel_path)
        admission = _admission_directory().resolve()
        admission_locks = (admission / '.locks').resolve()
        if any(target.is_relative_to(path) or path.is_relative_to(target)
               for path in (admission, admission_locks)):
            raise PermissionError(
                f'Reserved Skill state cannot be modified: {rel_path}')
        for path in (self.root / rel_path, target):
            for candidate in (path, *path.parents):
                if candidate.name.casefold() != 'skill-state':
                    continue
                parent = candidate.parent
                if is_managed_state_parent(parent):
                    raise PermissionError(
                        f'Reserved Skill state cannot be modified: {rel_path}')
        if state_aliases is None:
            state_aliases = managed_skill_state_aliases(self.root)
        if any(target.is_relative_to(state) for _, state in state_aliases):
            raise PermissionError(
                f'Reserved Skill state cannot be modified: {rel_path}')
        return target

    def _resolve_safe(self, rel_path: str) -> Path:
        target = (self.root / rel_path).resolve()
        # Use relative_to() rather than str.startswith(): the latter would
        # wrongly accept sibling dirs sharing a name prefix (e.g. root
        # `/foo/bar` accepting `/foo/bar_baz`).
        try:
            target.relative_to(self.root)
        except ValueError:
            raise PermissionError(f'Path traversal blocked: {rel_path}')
        return target
