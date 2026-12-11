from __future__ import annotations

import shutil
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

    def __init__(self, workspace_root: str | Path) -> None:
        self._root = Path(workspace_root).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root(self) -> Path:
        return self._root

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
        target = self._resolve_safe(rel_path)
        if not target.is_file():
            raise FileNotFoundError(f'Not a file: {rel_path}')
        return target.read_text(encoding='utf-8')

    def write_lock(self):
        """Serialize cooperating writes with version checks on a stable resource."""
        from ms_agent.utils.file_lock import file_lock
        return file_lock(self._root, directory=True)

    def write_file(self, rel_path: str, content: str) -> None:
        with self.write_lock():
            target = self._resolve_safe(rel_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')

    def delete(self, rel_path: str) -> None:
        target = self._resolve_safe(rel_path)
        if not target.exists():
            raise FileNotFoundError(f'Path not found: {rel_path}')
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()

    def import_path(self, source: str) -> None:
        with self.write_lock():
            src = Path(source).resolve()
            if not src.exists():
                raise FileNotFoundError(f'Source not found: {source}')
            dest = self._root / src.name
            if src.is_dir():
                shutil.copytree(src, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dest)

    # -- binary / HTTP transfer (WebUI upload & packaged download) --

    def read_bytes(self, rel_path: str) -> bytes:
        target = self._resolve_safe(rel_path)
        if not target.is_file():
            raise FileNotFoundError(f'Not a file: {rel_path}')
        return target.read_bytes()

    def write_bytes(self, rel_path: str, data: bytes) -> None:
        with self.write_lock():
            target = self._resolve_safe(rel_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    def save_upload(self, filename: str, stream, subdir: str = '.') -> str:
        """HTTP upload: write a binary stream (file-like or bytes) into the
        workspace. ``filename`` is basename-only (dir components stripped);
        returns the stored path relative to the workspace root."""
        rel = str(Path(subdir) / Path(filename).name)
        with self.write_lock():
            target = self._resolve_safe(rel)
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

    def _resolve_safe(self, rel_path: str) -> Path:
        target = (self._root / rel_path).resolve()
        # Use relative_to() rather than str.startswith(): the latter would
        # wrongly accept sibling dirs sharing a name prefix (e.g. root
        # `/foo/bar` accepting `/foo/bar_baz`).
        try:
            target.relative_to(self._root)
        except ValueError:
            raise PermissionError(f'Path traversal blocked: {rel_path}')
        return target
