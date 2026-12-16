"""Debounce writes to managed Skill directories independently of remote checks."""
from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path
from queue import Empty, SimpleQueue

from watchfiles import watch

from ms_agent.skill.management import SkillManagementError, SkillScope
from ms_agent.skill.management.content import IGNORED

logger = logging.getLogger(__name__)
QUIET_SECONDS = 15


class SkillHistoryMonitor:
    """One watcher for managed trees only. Never watch external Skill sources."""

    def __init__(self, service, scopes, changed):
        self.service = service
        self.scopes = scopes
        self.changed = changed
        self.stop_event = threading.Event()
        self.refresh = threading.Event()
        self.finished = SimpleQueue()
        self.pending = {}
        self.thread = threading.Thread(target=self._run, name="skill-history", daemon=True)

    def _roots(self):
        roots = {}
        for _, path in self.scopes():
            scope = SkillScope(path)
            config = self.service.config
            tree = config.project_skills_tree(path) if path else config.global_skills_tree()
            if tree.is_dir() and not tree.is_symlink():
                roots[tree.resolve()] = scope
        return roots

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join()

    def _flush(self, now):
        while True:
            try:
                trees = self.finished.get_nowait()
            except Empty:
                break
            for key in self.pending:
                if self.service.tree(key[0]) in trees:
                    self.pending[key] = now

        changed = set()
        for key, due in list(self.pending.items()):
            if due > now:
                continue
            scope, name = key
            del self.pending[key]
            try:
                if self.service.checkpoint(scope, [name]):
                    changed.add(scope)
            except SkillManagementError as exc:
                if exc.code in ("SKILL_BUSY", "PLAN_STALE"):
                    self.pending[key] = now + 1
                else:
                    logger.warning("Skill checkpoint skipped (%s)", exc.code)
            except Exception:
                logger.warning("Cannot checkpoint local Skill", exc_info=True)
        for scope in changed:
            self.changed(scope)

    def _run(self):
        previous = set()
        while not self.stop_event.is_set():
            try:
                self.refresh.clear()
                roots = self._roots()
                # Seed existing files at startup, including edits made offline.
                for tree in roots.keys() - previous:
                    for path in tree.iterdir():
                        if (not path.name.startswith(".") and not path.is_symlink()
                                and (path / "SKILL.md").is_file()):
                            self.pending[roots[tree], path.name] = 0
                previous = set(roots)
                self._flush(time.monotonic())
                if not roots:
                    self.stop_event.wait(2)
                    continue
                rescan = time.monotonic() + 15
                for batch in watch(*roots, watch_filter=None, stop_event=self.stop_event,
                                   force_polling=True if sys.platform == "darwin" else None,
                                   debounce=100, rust_timeout=500, yield_on_timeout=True):
                    now = time.monotonic()
                    for _, raw in batch:
                        path = Path(raw)
                        for tree in path.parents:
                            if tree in roots:
                                parts = path.relative_to(tree).parts
                                if not parts[0].startswith(".") and not IGNORED.intersection(parts):
                                    self.pending[roots[tree], parts[0]] = now + QUIET_SECONDS
                                break
                    self._flush(now)
                    if self.refresh.is_set() or now >= rescan:
                        rescan = now + 15
                        self.refresh.clear()
                        if self._roots() != roots:
                            break
            except Exception:
                logger.warning("Restarting local Skill history watcher", exc_info=True)
                previous.clear()
                self.stop_event.wait(2)
