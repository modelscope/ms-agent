"""WebUI-only field store (``<home>/webui_meta.json``).

Holds fields the SDK does not model so the frontend keeps working unchanged:
project description / auto-attach toggles, session preview, profile
agent_calls_user, agent-settings auto-attach masters, provider enabled /
generation params, model display/advanced params, and per-project memory items.

Generic nested store: section -> key -> value. Read-modify-write under a lock
(management routes run in the threadpool)."""
from __future__ import annotations

from pathlib import Path

from ms_agent.utils.atomic_file import atomic_write_json
from ms_agent.utils.file_lock import file_lock
from ms_agent.utils.json_store import read_json

from app.backends.ms_agent.common import home


def _path() -> Path:
    return Path(home()) / "webui_meta.json"


def transaction_lock():
    return file_lock(_path())


def _load() -> dict:
    data = read_json(_path())
    # Never rewrite a malformed recovery record, even during unrelated
    # startup migrations. Memory can be a legacy list or a settings object.
    for name in ("projects", "memory", "pending_project_deletes"):
        if not isinstance(data.get(name, {}), dict):
            raise ValueError(f"Invalid {name} section in webui_meta.json")
    for pid, saved in data.get("pending_project_deletes", {}).items():
        if (not isinstance(saved, dict) or not isinstance(saved.get("created_at"), str)
                or not saved["created_at"] or not isinstance(saved.get("projects", {}), dict)
                or not isinstance(saved.get("memory", {}), (dict, list))
                or not isinstance(data.get("projects", {}).get(pid, {}), dict)
                or not isinstance(data.get("memory", {}).get(pid, {}), (dict, list))):
            raise ValueError("Invalid project deletion record in webui_meta.json")
    return data


def _save(data: dict) -> None:
    atomic_write_json(_path(), data)


def get(section: str, key: str, default=None):
    with transaction_lock():
        return _load().get(section, {}).get(key, default)


def section(name: str) -> dict:
    with transaction_lock():
        return dict(_load().get(name, {}))


def put(section: str, key: str, value) -> None:
    with transaction_lock():
        data = _load()
        data.setdefault(section, {})[key] = value
        _save(data)


def merge(section: str, key: str, patch: dict) -> None:
    """Deep-merge a dict patch into section[key] (creating it as {})."""
    with transaction_lock():
        data = _load()
        current = data.setdefault(section, {}).setdefault(key, {})
        if not isinstance(current, dict):
            current = {}
        current.update(patch)
        data[section][key] = current
        _save(data)


def drop(section: str, key: str) -> None:
    with transaction_lock():
        data = _load()
        if section in data and key in data[section]:
            del data[section][key]
            _save(data)


def stage_project_drop(project) -> bool:
    """Remove both sections atomically, keeping undo data until the SDK commits."""
    with transaction_lock():
        data = _load()
        removed = {name: data[name].pop(project.id) for name in ("projects", "memory")
                   if project.id in data.get(name, {})}
        if not removed:
            return False
        data.setdefault("pending_project_deletes", {})[project.id] = {
            "created_at": project.created_at, **removed,
        }
        _save(data)
        return True


def reconcile_project_drops(manager) -> None:
    """Run after SDK recovery, or after exiting a deletion transaction."""
    with file_lock(manager.base_dir / manager.PROJECTS_DIR), transaction_lock():
        data = _load()
        pending = data.get("pending_project_deletes", {})
        if not pending:
            return
        changed = False
        for pid, saved in list(pending.items()):
            if Path(pid).name != pid or pid in ("", "..") or manager.has_pending_delete(pid):
                continue  # Keep the undo record if storage could not be restored.
            project = manager.get(pid)
            # Reopening a mounted folder may reuse its ID.
            if project and saved["created_at"] == project.created_at:
                # Another worker may already have saved a partial update after
                # a crash. Keep its changes and restore all untouched fields.
                for name in ("projects", "memory"):
                    if name not in saved:
                        continue
                    rows = data.setdefault(name, {})
                    if isinstance(saved[name], dict) and isinstance(rows.get(pid), dict):
                        rows[pid] = {**saved[name], **rows[pid]}
                    else:
                        rows.setdefault(pid, saved[name])
            del pending[pid]
            changed = True
        if not pending:
            del data["pending_project_deletes"]
        if changed:
            _save(data)
