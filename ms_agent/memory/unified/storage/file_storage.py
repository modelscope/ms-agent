"""FileMemoryStorage — MEMORY.md backed storage with atomic writes,
character budget, and entry-level add / replace / remove operations.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ms_agent.skill.management.io import complete_io
from ms_agent.skill.management.usage import skill_admission
from ms_agent.utils.atomic_file import atomic_write_text
from ms_agent.utils.file_lock import locked
from ms_agent.utils.logger import get_logger
from ..config import MemoryConfig
from ..protocols import MemoryEntry
from ..security import scan_content

logger = get_logger()


class MemoryContentConflict(ValueError):
    pass


class FileMemoryStorage:
    """Phase 1 default storage — all state lives in a single MEMORY.md file.

    Supports two write modes:

    * **entry ops** (``add`` / ``replace`` / ``remove``) — fine-grained edits
      triggered by the interactive ``memory`` tool.
    * **full replace** — overwrites the entire file, used by the consolidation
      ``save_memory`` tool.

    All writes are *atomic* (write-to-temp then ``os.replace``).
    """

    def __init__(self, config: MemoryConfig):
        self.base_dir = Path(config.base_dir)
        self.memory_path = self.base_dir / config.memory_path
        self.char_limit = config.char_limit
        self.security_scan = config.security_scan
        self.user_notice: Optional[str] = None
        self._content_cache: Optional[str] = None
        # (mtime_ns, size) of the file the cache was read from. External
        # writers exist (the WebUI memory editor, hand edits) and MEMORY.md
        # rides in the system prompt — a never-expiring cache made those
        # edits invisible to a running session.
        self._cache_stat: Optional[tuple] = None

    # ------------------------------------------------------------------
    # MemoryStorage protocol
    # ------------------------------------------------------------------

    async def save(self, entries: List[MemoryEntry]) -> List[str]:
        """Persist entries by appending to MEMORY.md (entry-level add)."""
        ids: List[str] = []
        for entry in entries:
            if self.security_scan:
                safe, reason = scan_content(entry.content)
                if not safe:
                    logger.warning(f'[file_storage] Skipped entry: {reason}')
                    continue
            if await complete_io(self._add_entry, entry.content):
                ids.append(entry.id)
        return ids

    async def load(self, ids: List[str]) -> List[MemoryEntry]:
        """Load by id — not directly applicable for markdown storage.

        Returns single entry wrapping the full MEMORY.md content.
        """
        content = self._read()
        if content:
            return [
                MemoryEntry(
                    id='memory_md', content=content, category='knowledge')
            ]
        return []

    async def delete(self, ids: List[str]) -> bool:
        return True

    async def list_all(
            self,
            filters: Optional[Dict[str, Any]] = None) -> List[MemoryEntry]:
        content = self._read()
        if content:
            return [
                MemoryEntry(
                    id='memory_md', content=content, category='knowledge')
            ]
        return []

    async def clear(self) -> bool:
        await complete_io(self.full_replace, '')
        return True

    # ------------------------------------------------------------------
    # Entry-level operations (used by the ``memory`` tool)
    # ------------------------------------------------------------------

    @skill_admission()
    @locked(lambda self, *args, **kwargs: self.memory_path)
    def _add_entry(self, content: str) -> bool:
        self.user_notice = None
        current = self._read()
        lines = [line for line in current.splitlines() if line.strip()]
        deduped = list(dict.fromkeys(lines + [content.strip()]))
        new_content = '\n'.join(deduped) + '\n'
        if len(new_content) > self.char_limit:
            from ms_agent.memory.unified.user_notice import CHAR_LIMIT_NOTICE
            self.user_notice = CHAR_LIMIT_NOTICE
            logger.warning(
                '[file_storage] MEMORY.md would exceed char limit '
                '(%s > %s), skipping add', len(new_content), self.char_limit)
            return False
        self._write(new_content)
        return True

    @skill_admission()
    @locked(lambda self, *args, **kwargs: self.memory_path)
    def replace_entry(self, old_content: str, new_content: str) -> bool:
        self.user_notice = None
        if self.security_scan:
            safe, reason = scan_content(new_content)
            if not safe:
                logger.warning(f'[file_storage] Replace blocked: {reason}')
                return False
        current = self._read()
        if old_content.strip() not in current:
            logger.warning('[file_storage] Old content not found for replace')
            return False
        updated = current.replace(old_content.strip(), new_content.strip(), 1)
        if len(updated) > self.char_limit:
            from ms_agent.memory.unified.user_notice import CHAR_LIMIT_NOTICE
            self.user_notice = CHAR_LIMIT_NOTICE
            logger.warning('[file_storage] Replace would exceed char limit')
            return False
        self._write(updated)
        return True

    @skill_admission()
    @locked(lambda self, *args, **kwargs: self.memory_path)
    def remove_entry(self, content: str) -> bool:
        self.user_notice = None
        current = self._read()
        target = content.strip()
        lines = current.splitlines()
        new_lines = [line for line in lines if line.strip() != target]
        if len(new_lines) == len(lines):
            # try substring match
            new_lines = [line for line in lines if target not in line]
        self._write('\n'.join(new_lines) + '\n' if new_lines else '')
        return True

    # Admission must precede the pathname lock, not be acquired inside _write.
    @skill_admission()
    @locked(lambda self, *args, **kwargs: self.memory_path)
    def full_replace(self, content: str, *,
                     expected_content: Optional[str] = None) -> bool:
        """Overwrite MEMORY.md entirely (used by consolidation)."""
        if expected_content is not None:
            self.invalidate_cache()
            if self._read() != expected_content:
                raise MemoryContentConflict('Memory document changed elsewhere.')
        if self.security_scan:
            safe, reason = scan_content(content)
            if not safe:
                logger.warning(
                    f'[file_storage] Full replace blocked: {reason}')
                return False
        if len(content) > self.char_limit:
            from ms_agent.memory.unified.user_notice import CHAR_LIMIT_NOTICE
            content = content[:self.char_limit]
            self.user_notice = CHAR_LIMIT_NOTICE
            logger.error(CHAR_LIMIT_NOTICE)
        self._write(content)
        return True

    def get_content(self) -> str:
        return self._read()

    # ------------------------------------------------------------------
    # Raw archive fallback
    # ------------------------------------------------------------------

    def append_archive(self, content: str) -> None:
        """Append to ``.memory/archive.md`` when LLM consolidation fails."""
        archive_dir = self.base_dir / '.memory'
        archive_dir.mkdir(parents=True, exist_ok=True)
        archive_path = archive_dir / 'archive.md'
        ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        block = f'\n---\n### Archive {ts}\n\n{content}\n'
        with open(archive_path, 'a', encoding='utf-8') as f:
            f.write(block)
        logger.info(f'[file_storage] Appended to raw archive: {archive_path}')

    # ------------------------------------------------------------------
    # Internal I/O (atomic writes)
    # ------------------------------------------------------------------

    def _read(self) -> str:
        try:
            st = self.memory_path.stat()
            stat_key = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._content_cache = None
            self._cache_stat = None
            return ''
        if self._content_cache is not None and self._cache_stat == stat_key:
            return self._content_cache
        content = self.memory_path.read_text(encoding='utf-8')
        self._content_cache = content
        self._cache_stat = stat_key
        return content

    @locked(lambda self, *args, **kwargs: self.memory_path)
    def _write(self, content: str) -> None:
        try:
            atomic_write_text(self.memory_path, content)
        except OSError as exc:
            from ms_agent.memory.unified.user_notice import disk_notice
            self.user_notice = disk_notice(exc)
            raise
        else:
            self.user_notice = None
        self._content_cache = content
        try:
            st = self.memory_path.stat()
            self._cache_stat = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._cache_stat = None

    def invalidate_cache(self) -> None:
        self._content_cache = None
        self._cache_stat = None
