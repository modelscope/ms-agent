"""Sessions adapter — SessionManager (+ cross-project find) + sidecar preview."""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from threading import Lock
from urllib.parse import quote

from app.backends.errors import NotFound, Conflict
from app.backends.ms_agent import sidecar
from app.backends.ms_agent.common import (
    _first_user_title,
    _is_default_name,
    _title_from_text,
    find_session,
    pm,
    resolve_project,
    sm_for,
)
from app.backends.ms_agent.mapping import session_to_schema
from app.core.filetypes import guess_type
from app.schemas.session import (
    Artifact,
    Session,
    SessionCreate,
    SessionFork,
    ForkOrigin,
    SessionFile,
    SessionMessage,
    SessionPart,
    SessionPlan,
    SessionStep,
    SessionTask,
    SessionUpdate,
)


def list_sessions(project_id: str | None = None) -> list[Session]:
    manager = pm()
    if project_id:
        proj = manager.get(project_id)
        projects = [proj] if proj is not None else []
    else:
        projects = manager.list()

    pairs = []
    for proj in projects:
        sm = sm_for(proj)
        pairs.extend((sm, session) for session in sm.list())
    pairs.sort(key=lambda p: p[1].updated_at, reverse=True)
    metadata = sidecar.section("sessions") if pairs else {}
    # Don't let a scan larger than the cache evict the most recent sessions.
    return [
        _session_summary(sm, session, backfill_title=True,
                         meta=metadata.get(session.id) or {}, cache=index < _RECENT_HISTORY)
        for index, (sm, session) in enumerate(pairs)
    ]


@dataclass(frozen=True)
class _HistorySummary:
    title: str = ""
    preview: str = ""
    pending: bool = False
    has_execution: bool = False


# Concurrent sidebar requests should share a cold read. Limit both locks and
# cache entries, and retain only the short display fields, never entire logs.
_history_locks = [Lock() for _ in range(32)]
_RECENT_HISTORY = 8192


@lru_cache(maxsize=_RECENT_HISTORY + 1024)  # room for changed and individually opened logs
def _cached_history(path: Path, fingerprint: tuple[int, ...]) -> _HistorySummary:
    return _read_history(path)


def _read_history(path: Path) -> _HistorySummary:
    from ms_agent.session.input_controller import SessionInputController
    from ms_agent.session.replay import context_messages, read_records
    from ms_agent.project.session import SessionManager

    with path.open("rb") as stream:
        records = read_records(stream)
        if not any("seq" in row for row in records):
            # A pre-journal transcript can still supply a display title.
            stream.seek(0)
            title = _first_user_title(stream)
            return _HistorySummary(title=title, has_execution=bool(title))

    first = next((row["content"] for row in records
                  if row.get("role") == "user" and row.get("content")), "")
    try:
        preview = _last_user_preview(context_messages(records, start=0))
    except (KeyError, TypeError, ValueError, AttributeError):
        # A damaged context event must not hide the session or its queue.
        preview = ""
    try:
        pending = bool(SessionInputController.pending_from_records(records))
    except (KeyError, TypeError, ValueError, AttributeError):
        # A malformed scheduling event should not break the entire sidebar.
        pending = False
    return _HistorySummary(_title_from_text(_message_text(first)), preview, pending,
                           SessionManager.has_execution_history(records))


def _history_summary(path: Path, *, cache: bool) -> _HistorySummary:
    # Also notice appends and atomic replacements made by the CLI or TUI.
    with _history_locks[hash(path) % len(_history_locks)]:
        try:
            if not cache:
                return _read_history(path)
            stat = path.stat()
            return _cached_history(path, (stat.st_dev, stat.st_ino, stat.st_size,
                                          stat.st_mtime_ns, stat.st_ctime_ns))
        except OSError:
            # New, concurrently deleted or unreadable log. Keep the sidecar.
            return _HistorySummary()


def _session_summary(sm, session, *, backfill_title: bool = False,
                     meta: dict | None = None, cache: bool = True) -> Session:
    from app.backends.ms_agent import conversations
    from app.backends.ms_agent.runtime import registry

    schema = session_to_schema(session, meta=meta)
    history = _history_summary(sm.sessions_dir / session.id / f"{session.session_key}.jsonl", cache=cache)
    if history.has_execution:
        schema.execution_mode_locked = True
    if backfill_title and _is_default_name(schema.title) and history.title:
        schema.title = history.title
    if history.preview:
        schema.preview = history.preview
    # Running, waiting and live admissions can change without a disk write.
    schema.running = registry.is_running(schema.id)
    schema.waiting_status = registry.waiting_status(schema.id)
    conversation = conversations.conversations.get(schema.id)
    if conversation is not None:
        schema.pending_status = conversations.pending_status(conversation.state())
    elif history.pending:
        # Recovered admissions wait for explicit resume; reading must not recover them.
        schema.pending_status = 'paused'
    return schema


def create_session(body: SessionCreate) -> Session:
    try:
        project = resolve_project(body.project_id)
    except KeyError:
        project = resolve_project(
            None)  # unknown id -> default (mock is lenient)
    from app.backends.ms_agent import session_models

    try:
        session = session_models.create(project, name=body.title, model_id=body.model_id,
                                        execution_mode=body.execution_mode, reasoning_effort=body.reasoning_effort)
    except ValueError as exc:
        from app.backends.errors import BadRequest
        raise BadRequest(str(exc)) from None
    if body.preview:
        sidecar.merge("sessions", session.id, {"preview": body.preview})
    return session_to_schema(session)


def fork_session(sid: str, body: SessionFork) -> Session:
    from ms_agent.session.replay import InvalidForkPoint

    found = find_session(sid)
    if not found:
        raise NotFound("Source conversation not found.")
    _project, _source, manager = found
    try:
        child = manager.fork(sid, after_seq=body.after_seq,
                             name=body.title, request_id=body.request_id)
    except FileNotFoundError:
        raise NotFound("Source conversation was deleted.") from None
    except InvalidForkPoint as exc:
        raise Conflict(str(exc)) from None
    return session_to_schema(child)


def get_session(sid: str) -> Session:
    found = find_session(sid)
    if not found:
        raise NotFound("Conversation not found.")
    _project, session, sm = found
    return _session_summary(sm, session)


def _history_step(
    tc: dict,
    errored: dict[str, str],
    results: dict[str, str],
    durations: dict[str, int],
    project=None,
    *,
    has_auth_card: bool = False,
    attachments: dict[str, list] | None = None,
) -> SessionStep | None:
    """Map one persisted assistant tool_call to a step card, or None to drop it.

    Reuses the live event mapping so history renders the same step cards. The
    log shape differs from the live event: the tool name is under ``tool_name``
    (or a nested ``function.name``) and ``arguments`` is a raw JSON string. The
    tool result is looked up by call id in ``results`` (and ``errored`` for a
    failed call), so the detail drawer shows the full invocation like a live
    step; ``durations`` supplies the persisted elapsed time (``duration_ms``);
    a failed call is marked ``status="error"``.

    For ``file_read``/``file_write``/``file_edit`` cards, ``meta["exists"]``
    records whether the referenced workspace file is still present so the
    frontend can open it (or render a non-clickable "deleted" card when it's
    gone).
    """
    from app.backends.ms_agent.chat import _apply_read_errors, _as_dict, _tool_step_meta

    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
    name = tc.get("tool_name") or fn.get("name") or ""
    args = _as_dict(tc.get("arguments", fn.get("arguments")))
    meta = _tool_step_meta(str(name), args)
    if meta is None:
        return None
    kind = str(meta.pop("kind"))
    # Full invocation for the detail drawer (mirrors the live _tool_step).
    meta["tool"] = str(name)
    meta["arguments"] = args
    call_id = str(tc.get("id") or "")
    if call_id and call_id in results:
        meta["result"] = results[call_id]
    if attachments and attachments.get(call_id):
        meta["attachments"] = attachments[call_id]
    if call_id and call_id in durations:
        meta["duration_ms"] = durations[call_id]
    if call_id and call_id in errored:
        meta["status"] = "error"
        meta["error"] = errored[call_id]
        # A user-rejected call is already rendered by its persisted permission
        # record (the rejected authorization card), so dropping the tool step
        # avoids two identical "rejected" cards. But only THEN: a call refused
        # by a rule was never asked about and has no such record, so dropping it
        # deleted the call from history entirely — the model narrated a refusal
        # the timeline never showed.
        if has_auth_card and "denied" in str(errored[call_id]).lower():
            return None
    elif kind == "file_read":
        _apply_read_errors(meta)
    # NOTE: an errored/interrupted file step used to be re-kinded to `tool_call`
    # here, to get the rich accordion (arguments + error) instead of the
    # simplified "wrote x" one-liner. The file card renders that accordion itself
    # now — keeping the file's glyph and "write file {path}" title — so re-kinding
    # only threw the identity away and replayed "call tool file_system---write_file"
    # where the live stream shows the file.
    if kind in ("file_read", "file_write",
                "file_edit") and project is not None:
        # Multi-file steps carry `paths: [...]`; the display `path` is a
        # comma-joined string that would never resolve. Check each real file
        # and mark existing only when ALL are present (single-file steps just
        # check their one `path`).
        multi = meta.get("paths")
        try:
            if isinstance(multi, list) and multi:
                meta["exists"] = all(
                    (Path(project.path) / str(p)).is_file() for p in multi
                )
            else:
                path = str(meta.get("path") or "")
                if path:
                    meta["exists"] = (Path(project.path) / path).is_file()
        except OSError:
            meta["exists"] = False
    return SessionStep(kind=kind, meta=meta)


def _permission_step(row: dict) -> SessionStep | None:
    """Build a replayed (read-only) authorization card from a persisted
    permission record, or None to drop it. Mirrors the live
    ``chat._permission_step`` meta shape, minus the live-only
    request_id/session_id (a replayed card is resolved, so it renders its
    ``state`` and shows no buttons).

    Asks folded into their tool's own card while live (``_AUTH_INLINE_KINDS``,
    e.g. a shell command) replay the same way, so a rejected command still shows
    its terminal code block. An APPROVED one is dropped: its tool step replayed
    right after says the same thing (that is what the live stream ends up
    showing too, the result card having replaced the ask in place).
    """
    tool = str(row.get("tool_name") or "")
    args = row.get("arguments") if isinstance(row.get("arguments"),
                                              dict) else {}
    preview = json.dumps(args, ensure_ascii=False)
    if len(preview) > 160:
        preview = preview[:160] + "…"
    from app.backends.ms_agent.chat import _inline_auth_meta, _tool_source

    state = str(row.get("state") or "approved")
    meta = _inline_auth_meta(
        {
            "kind": "authorization",
            "state": state,
            "tool_name": tool,
            "arguments": args,
            "desc": f"{tool} {preview}".strip(),
            "source": _tool_source(tool),
        }, tool, args)
    # A refusal nobody made (the ask expired) keeps saying so on reload — the
    # runtime persists it as ``reason`` for exactly that.
    reason = str(row.get("reason") or "")
    if reason:
        meta["reason"] = reason
    kind = str(meta.pop("kind"))
    if kind != "authorization" and state == "approved":
        return None
    return SessionStep(kind=kind, meta=meta)


def _question_step(row: dict) -> SessionStep | None:
    """Map recorded questions and outcomes to a question card."""
    questions = row.get("questions")
    answers = row.get("answers")
    return SessionStep(
        kind="question",
        meta={
            "state": str(row.get("status") or "answered"),
            "call_id": str(row.get("call_id") or ""),
            "questions": questions if isinstance(questions, list) else [],
            "answers": answers if isinstance(answers, list) else [],
        },
    )


def _plan_entries(tc: dict, results: dict[str, str]) -> list | None:
    """Extract the plan (todo) items from a persisted ``todo_list---todo_write``
    call, or None if this call isn't a plan write.

    Prefers the tool RESULT's ``todos`` (the authoritative full plan after the
    tool merges status updates), falling back to the call arguments. This lets
    history rebuild the plan the same way the live ``plan_updated`` event does.
    """
    from app.backends.ms_agent.chat import _as_dict

    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
    name = str(tc.get("tool_name") or fn.get("name") or "")
    base, _, leaf = name.partition("---")
    if base != "todo_list" or leaf != "todo_write":
        return None
    call_id = str(tc.get("id") or "")
    if call_id in results:
        try:
            data = json.loads(results[call_id])
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict) and isinstance(data.get("todos"), list):
            return data["todos"]
    todos = _as_dict(tc.get("arguments", fn.get("arguments"))).get("todos")
    return todos if isinstance(todos, list) else None


def _plan_part(entries: list) -> SessionPart:
    """Build the single ``tasks`` plan part from todo entries, mapping each
    todo status to the frontend task status (mirrors chat.py::_tasks)."""
    from app.backends.ms_agent.chat import _PLAN_STATUS

    tasks: list[SessionTask] = []
    for i, entry in enumerate(entries):
        entry = entry if isinstance(entry, dict) else {"content": str(entry)}
        tasks.append(
            SessionTask(
                id=str(i),
                label=str(entry.get("content", "")),
                status=_PLAN_STATUS.get(str(entry.get("status", "pending")),
                                        "pending"),
            ))
    return SessionPart(kind="tasks", tasks=tasks)


def _disk_plan(plan_path: str) -> list | None:
    """The todos in a ``plan.json`` — the agent's live plan file, which also
    captures any manual edits — or None if absent/unparseable."""
    try:
        with open(plan_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    todos = data.get("todos") if isinstance(data, dict) else None
    return todos if isinstance(todos, list) else None


def read_plan(session_id: str) -> SessionPlan:
    """The pinned composer plan box reflects the session's live ``plan.json``
    — the plan file written by the todo_list tool and by any manual edits. It
    deliberately ignores the chat/session log.

    Plans are SESSION-scoped: ``build_agent`` points the todo tool at
    ``<session_dir>/plan.json`` so concurrent sessions in one project no longer
    clobber each other's plans. Sessions created before that change fall back
    to the legacy project-shared ``<project.path>/plan.json``. Empty when
    neither exists or the file can't be parsed.

    ``active`` = a turn is in flight AND the plan file was written during it
    (mtime vs the runtime's wall-clock turn origin) — the server-side truth
    the frontend uses to animate "running" rows, stable across reloads and
    tab switch-backs."""
    found = find_session(session_id)
    if not found:
        return SessionPlan()
    project, session, _ = found
    from app.backends.ms_agent.config import session_dir

    plan_path = os.path.join(session_dir(project, session), "plan.json")
    todos = _disk_plan(plan_path)
    if todos is None and not getattr(session, "forked_from", None):
        # Only old, unbranched sessions may use the project-shared plan.
        plan_path = os.path.join(project.path, "plan.json")
        todos = _disk_plan(plan_path)
    if todos is None:
        return SessionPlan()

    active = False
    try:
        from app.backends.ms_agent.runtime import registry

        # `is_generating`, not `is_running`: only a turn already on the driver
        # has a `turn_started_wall` of its own. In the accepted-but-building
        # window the runtime still carries the PREVIOUS turn's origin, against
        # which a plan file written back then dates as "active now".
        if registry.is_generating(session_id):
            rt = registry.peek(session_id)
            started_wall = getattr(rt, "turn_started_wall", None)
            if started_wall is not None:
                # 1s slack: the tool may write the file in the same tick the
                # origin is stamped.
                active = os.path.getmtime(plan_path) >= started_wall - 1.0
    except Exception:
        active = False
    return SessionPlan(tasks=_plan_part(todos).tasks, active=active)


def list_messages(sid: str) -> list[SessionMessage]:
    found = find_session(sid)
    if not found:
        raise NotFound("Conversation not found.")
    project, session, sm = found
    rows: list[dict] = []
    extra: list[dict] = []
    log = None
    try:
        log = sm.get_session_log(session)
        rows = log.get_all_messages()
        for record in log.records():
            if record.get('_type') == 'decision_event':
                extra.append(record)
                continue
            if record.get('_type') == 'context_operation':
                # Manual boundaries time a committed step. No-ops stay hidden.
                status = record.get('status')
                if status in ('blocked', 'failed', 'cancelled') or (
                    record.get('trigger') == 'manual' and status in ('running', 'completed')
                ):
                    extra.append(record)
                continue
            if record.get('_type') != 'input_event':
                continue
            item = record.get('input') or {}
            if item.get('command_delivered'):
                content = item['request']['message']['content']
                extra.append({'role': 'user', 'seq': record['seq'],
                              'content': content, 'message_id': item['input_id'],
                              'turn_id': item.get('turn_id')})
            reply = record.get('command_reply')
            if reply:
                extra.append({**reply, 'role': 'assistant', 'seq': record['seq'],
                              'segment_id': reply['message_id']})
        # Display-only records (excluded from the LLM context) are read
        # separately and merged back into the timeline by seq: error records
        # (API/turn errors), permission records (restricted-mode auth cards) and
        # question records (what the model asked and what was chosen).
        if hasattr(log, "get_errors"):
            extra += log.get_errors()
        if hasattr(log, "get_notices"):
            extra += log.get_notices()
        if hasattr(log, "get_permissions"):
            extra += log.get_permissions()
        if hasattr(log, "get_questions"):
            extra += log.get_questions()
        if hasattr(log, "get_skill_invocations"):
            extra += log.get_skill_invocations()
        if hasattr(log, "get_loop_ends"):
            extra += log.get_loop_ends()
        if hasattr(log, "get_compaction_events"):
            extra += log.get_compaction_events()
    except Exception:
        rows, extra = [], []
    stream = sorted([*rows, *extra], key=lambda r: r.get("seq", 0))
    messages = _reconstruct(stream, project)
    try:
        from ms_agent.session.replay import fork_points
        points = {p.assistant_seq: p.after_seq for p in fork_points(log.records())} if log else {}
    except (ValueError, OSError):
        points = {}
    origin = session.forked_from
    for message in messages:
        if message.role != "assistant":
            continue
        message.fork_after_seq = points.get(message.log_seq)
        if origin and message.log_seq == origin.get("assistant_seq"):
            source = sm.get(origin["session_id"])
            message.fork_origin = ForkOrigin(
                session_id=origin["session_id"], project_id=project.id,
                title=source.name if source else origin["title"],
                assistant_seq=origin["assistant_seq"], available=source is not None)
        if origin and message.plan_file and message.log_seq is not None and message.log_seq <= origin["assistant_seq"]:
            # The branch only has a plan when the forked prefix carried a
            # todo_write snapshot (ms_agent.project.fork._copy_plan); a
            # render-only turn leaves none, and pointing at a missing file
            # would show an empty plan chip.
            inherited = sm.sessions_dir / session.id / "plan.md"
            message.plan_file = str(inherited) if inherited.exists() else None
    # A turn in flight has its finished rounds on disk AND replayed on the live
    # stream. Flag the trailing message so an attached viewer drops this copy
    # and renders the turn once, not twice.
    #
    # `is_generating` is the exact question: the event buffer holds the turn only
    # once it reaches the driver. A turn that is merely ACCEPTED (runtime still
    # building) has an empty buffer and the trailing row is the PREVIOUS turn,
    # complete — flagging it there makes an attached viewer drop a finished
    # answer with nothing to replay in its place.
    if messages and messages[-1].role == "assistant":
        try:
            from app.backends.ms_agent.runtime import registry

            messages[-1].partial = registry.is_generating(sid) and messages[-1].fork_after_seq is None
        except Exception:  # a history read must never fail over a live check
            messages[-1].partial = False
    return messages


# Marker prefixed to the enqueued prompt by chat._compose_prompt when the user
# attached files. Reconstruction splits it back out so replay shows file cards
# instead of the raw path list.
_ATTACHED_MARKER = "[Attached files]"

# Framework <system-reminder> blocks riding on persisted user rows (single
# source of truth for the pattern lives in the SDK).
try:
    from ms_agent.prompting.workspace_files import \
        REMINDER_BLOCK_RE as _REMINDER_RE
except ImportError:  # older SDK without the shared constant
    _REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>\s*",
                              re.DOTALL)


def _message_text(content) -> str:
    """Readable text of a message content of any shape (see the SDK helper)."""
    try:
        from ms_agent.llm.message_text import flatten_message_text

        return flatten_message_text(content)
    except ImportError:  # older SDK
        return content if isinstance(content, str) else str(content)


def _split_attached(content: str) -> tuple[str, list[str]]:
    """Split a persisted user message into (display_text, attached_paths).

    The attachment block (see chat._compose_prompt) lists ``- <path>`` lines
    after the marker. Everything before the marker is the user's typed text.
    """
    idx = content.find(_ATTACHED_MARKER)
    if idx == -1:
        return content, []
    text = content[:idx].strip()
    paths: list[str] = []
    for line in content[idx:].splitlines():
        line = line.strip()
        if line.startswith("- "):
            p = line[2:].strip()
            if p:
                paths.append(p)
    return text, paths


def _last_user_preview(rows: list[dict]) -> str:
    """First line of the LAST user message in the session log — the recent-
    conversations subtitle. Read live so it tracks the newest thing the user
    typed and grows with the conversation (the sidecar snapshot only held the
    first message). Strips the framework <system-reminder> blocks and the
    attached-files block so the subtitle shows the typed text, not machinery,
    and skips a trailing attachment-only turn (no typed text) so it falls back
    to the last thing actually said; "" when there is no user text yet."""
    for msg in reversed(rows):
        if msg.get("role") != "user" or not msg.get("content"):
            continue
        text, _paths = _split_attached(_message_text(msg["content"]))
        text = _REMINDER_RE.sub("", text).strip()
        if text:
            return text.splitlines()[0][:120]
    return ""


def _file_kind(name: str) -> str:
    ct = guess_type(name) or ""
    if ct.startswith("image/"):
        return "image"
    if ct.startswith("audio/"):
        return "audio"
    if ct.startswith("video/"):
        return "video"
    return "file"


def _raw_url(pid: str, path: str) -> str:
    enc = "/".join(quote(seg) for seg in path.split("/"))
    return f"/api/projects/{quote(pid)}/workspace/raw/{enc}"


def _attached_files(project,
                    paths: list[str],
                    deliveries: dict[str, str] | None = None
                    ) -> list[SessionFile]:
    from ms_agent.project.workspace import Workspace

    workspace = Workspace(project.path, create=False)
    deliveries = deliveries or {}
    out: list[SessionFile] = []
    for p in paths:
        size: int | None = None
        kind = _file_kind(p)
        try:
            fp = workspace._resolve_safe(p)
            if fp.is_dir():
                exists = True
                kind = "folder"
            else:
                exists = fp.is_file()
                if exists:
                    size = fp.stat().st_size
        except OSError:
            exists = False
        out.append(
            SessionFile(
                name=p.split("/")[-1],
                path=p,
                url=_raw_url(project.id, p),
                type=kind,
                size=size,
                exists=exists,
                delivery=deliveries.get(p),
            ))
    return out


def _reconstruct(rows: list[dict], project=None) -> list[SessionMessage]:
    """Rebuild ordered display messages from the append-only log.

    One logical assistant turn spans several rows (tool-call rows carrying
    placeholder text + a final answer row + interleaved tool results). Collapse
    them into a single assistant bubble whose ``parts`` preserve the real order
    of answer text and the tool/step timeline: an assistant row's persisted
    ``reasoning_content`` becomes a ``thought`` part (in row order, before that
    row's answer/steps); answer-text rows become ``text`` parts; each tool_call
    row becomes its own linear ``step`` part in stream order (no task nesting).
    A failed tool result (``role="tool"`` + ``is_error``) marks its step
    ``status="error"``. A ``_type="error"`` record (API/turn error, excluded
    from model context) becomes its own ``error`` message. Rows re-appended by
    context compaction (``_source="compaction"`` — the squeezed LLM view, incl.
    the synthetic summary row) are skipped: history shows the original
    timeline. ``system`` and plain ``tool`` rows are otherwise dropped.
    """
    from app.backends.ms_agent.chat import (
        _context_compaction_meta,
        is_placeholder_content,
    )

    # Saved context copies must not replace original tool results in the UI.
    rows = [row for row in rows if row.get("_source") != "compaction"]

    # Failed tool results keyed by call id, so the matching tool_call step can be
    # marked errored (the assistant tool_call row precedes its tool result row).
    errored: dict[str, str] = {
        str(r.get("tool_call_id") or ""): str(r.get("content") or "")
        for r in rows if r.get("role") == "tool" and r.get("is_error")
    }
    # All tool results by call id, so a step can show its full result content.
    results: dict[str, str] = {
        str(r.get("tool_call_id") or ""): str(r.get("content") or "")
        for r in rows if r.get("role") == "tool"
    }
    attachments = {
        str(r.get("tool_call_id") or ""): r["attachments"]
        for r in rows if r.get("role") == "tool" and r.get("attachments")
    }
    # Persisted tool elapsed time by call id (display only), for the step card.
    durations: dict[str, int] = {
        str(r.get("tool_call_id") or ""): int(r.get("duration_ms"))
        for r in rows if r.get("role") == "tool"
        and isinstance(r.get("duration_ms"), (int, float))
    }

    # Outcomes may persist before or after tool calls; restore position by call_id.
    question_records = {
        str(row.get('call_id')): row for row in rows
        if row.get('_type') == 'question' and row.get('call_id')
    }
    question_calls = {
        str(call.get('id')) for row in rows if row.get('role') == 'assistant'
        for call in row.get('tool_calls') or [] if isinstance(call, dict)
        and str(call.get('id')) in question_records
    }
    rendered_questions: set[str] = set()

    # Workspace root + the session's plan-file locations (reported by the todo
    # tool in these rows), for classifying file writes into the changed-files
    # summary: out-of-workspace writes and plan files are not deliverables.
    ws = _ws_root(project)
    plan_paths = plan_paths_in_rows(rows, ws) if ws else None

    messages: list[SessionMessage] = []
    parts: list[SessionPart] = []
    # Tool-round group id: one assistant row's tool_calls array = one round
    # (mirrors the live mapper's `group` stamping on step metas).
    group_seq = 0
    # Skill-invocation marker of a slash/structured skill turn: carries the
    # user's ORIGINAL text + picked skill ids, shown in place of the expanded
    # prompt on the user row that follows (and echoed as segments).
    pending_skill: dict | None = None
    # Restricted-mode authorization records awaiting their matching tool_call
    # step. They persist EAGERLY at ask() time (mid-round), so their seq
    # predates the assistant reasoning/tool_call rows persisted at the round
    # boundary — replaying them at their seq position would wrongly place the
    # auth card before the turn's thought, splitting it from its tool step. We
    # instead buffer them and insert each card immediately before the step it
    # authorized (matched by tool + arguments), so replay order matches live
    # (thought → auth → tool step, adjacent). Unmatched ones flush at turn end.
    pending_perms: list[dict] = []
    # Workspace paths written/edited in the current turn's tool-call loop, for
    # the assistant message's changed-files summary (frontend collapse).
    turn_changed: list[str] = []
    turn_changed_seen: set[str] = set()
    # Wall-clock loop duration from this turn's persisted loop_end marker (the
    # one field not derivable from message rows). None until the marker is seen.
    turn_duration_ms: int | None = None
    # Absolute path of the session plan markdown (loop_end marker's
    # ``plan_file``), set when the turn rewrote the todo list.
    turn_plan_file: str | None = None
    turn_log_seq: int | None = None
    segment_id: str | None = None
    logical_turn: str | None = None
    skipped = {str(r.get('tool_call_id')) for r in rows
               if r.get('execution_status') == 'skipped'}
    completed = _successful_tool_call_ids(rows)

    def _perm_key(tool: str, args) -> str:
        # Normalize dict or JSON-string arguments to a canonical form so a
        # permission record matches its tool_call regardless of shape.
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (ValueError, TypeError):
                args = {}
        if not isinstance(args, dict):
            args = {}
        return tool + "\x1f" + json.dumps(
            args, sort_keys=True, ensure_ascii=False)

    def _take_matching_perm(tool: str, args, call_id: str = "") -> dict | None:
        # Prefer an exact tool_call-id match (unambiguous even when a round
        # fires several identical calls in parallel); fall back to
        # (tool, args) FIFO for records that predate call_id (old logs) or when
        # the adapter hadn't assigned an id at ask time.
        if call_id:
            for i, rec in enumerate(pending_perms):
                if str(rec.get("call_id") or "") == call_id:
                    return pending_perms.pop(i)
        # Fallback: (tool, args) FIFO over whatever remains — covers old logs,
        # empty ids, and id-bearing records whose call had no id at match time.
        key = _perm_key(tool, args)
        for i, rec in enumerate(pending_perms):
            if _perm_key(str(rec.get("tool_name") or ""),
                         rec.get("arguments")) == key:
                return pending_perms.pop(i)
        return None

    def flush() -> None:
        nonlocal parts, pending_perms, turn_changed, turn_changed_seen
        nonlocal turn_duration_ms, turn_plan_file, turn_log_seq, segment_id
        # Any authorization that never matched a tool step (unusual) still
        # renders, appended in record order so nothing is dropped.
        for rec in pending_perms:
            pstep = _permission_step(rec)
            if pstep is not None:
                parts.append(SessionPart(kind="step", step=pstep))
        pending_perms = []
        content = "\n\n".join(p.text for p in parts
                              if p.kind == "text" and p.text).strip()
        if content or any(p.kind in ("step", "thought", "tasks", "interrupted",
                                     "error") for p in parts):
            messages.append(
                SessionMessage(role="assistant",
                               message_id=segment_id,
                               turn_id=logical_turn,
                               log_seq=turn_log_seq,
                               content=content,
                               parts=parts,
                               changed_files=turn_changed,
                               duration_ms=turn_duration_ms,
                               plan_file=turn_plan_file))
        parts = []
        turn_changed = []
        turn_changed_seen = set()
        turn_duration_ms = None
        turn_plan_file = None
        turn_log_seq = None
        segment_id = None

    def append_text(text: str) -> None:
        # Merge consecutive answer rows into the current text block; start a new
        # block if a step was emitted in between (preserving stream order).
        if parts and parts[-1].kind == "text":
            prev = parts[-1].text
            parts[-1].text = f"{prev}\n\n{text}" if prev else text
        else:
            parts.append(SessionPart(kind="text", text=text))

    compaction_parts: dict[str, SessionPart] = {}
    manual_starts: dict[str, str] = {}
    for row in rows:
        if row.get('decision_feedback') or row.get('context_summary'):
            continue
        if row.get('_type') == 'decision_event':
            if row.get('action') in ('intervene', 'degraded', 'selected') and row.get('reason') != 'selection_pending':
                parts.append(SessionPart(kind='step', step=SessionStep(kind='decision', meta={
                    'selected_model': (row.get('selected') or {}).get('model', ''),
                    **{key: row.get(key, '') for key in ('phase', 'action', 'reason', 'evidence_id')}})))
            continue
        if row.get("_source") == "compaction":
            # Compacted-view re-appends duplicate earlier rows for the LLM
            # window only; replaying them would double the timeline.
            continue
        if row.get("_type") == "context_operation" and row.get("trigger") == "manual":
            # One operation can commit several strategies. Time the whole
            # attempt independently of the preceding conversation's loop_end.
            operation_id = row.get("id")
            if row.get("status") == "running":
                if operation_id and row.get("timestamp"):
                    manual_starts[operation_id] = row["timestamp"]
                continue
            started = manual_starts.pop(operation_id, None)
            if row.get("status") == "completed":
                part = compaction_parts.get(operation_id)
                if not (part and part.step and started):
                    continue
                try:
                    elapsed = datetime.fromisoformat(row.get("timestamp")) - datetime.fromisoformat(started)
                except (TypeError, ValueError):
                    continue
                if elapsed > timedelta(0):
                    part.step.meta["duration_ms"] = elapsed // timedelta(milliseconds=1)
                continue
        if row.get("_type") in ("compaction_event", "context_operation"):
            meta = _context_compaction_meta(row)
            if meta is not None:
                # Keep the marker at its seq within the CURRENT turn. Flushing
                # here would split the answer from its user/loop_end metadata.
                kind = meta.pop("kind")
                operation_id = meta.get("operation_id")
                prior = compaction_parts.get(operation_id) if operation_id else None
                if prior is not None:
                    prior.step.meta.update({k: v for k, v in meta.items() if k != "before_tokens"})
                else:
                    part = SessionPart(kind="step", step=SessionStep(kind=kind, meta=meta))
                    parts.append(part)
                    if operation_id:
                        compaction_parts[operation_id] = part
            continue
        if row.get("_type") == "loop_end":
            # Persisted loop boundary: carries the wall-clock duration for this
            # turn (its seq lands after the turn's rows, before the next user
            # row, so it applies to the turn being accumulated). changed_files
            # is still derived below (robust); duration and the plan-file
            # location are taken from the marker.
            d = row.get("duration_ms")
            if isinstance(d, (int, float)):
                turn_duration_ms = int(d)
            pf = row.get("plan_file")
            if isinstance(pf, str) and pf:
                turn_plan_file = pf
            continue
        if row.get("_type") == "error":
            # A blocked operation already describes this turn failure, including
            # in exports. Keep the raw exception in the original SDK log.
            if (str(row.get("message") or "").startswith("ContextBudgetExceeded:")
                    and any(p.step and p.step.kind == "context_compaction"
                            and p.step.meta.get("status") == "blocked" for p in parts)):
                continue
            # Accumulate into the CURRENT turn instead of flushing it early.
            # Flushing here emitted the error as its own message and closed the
            # turn before the `loop_end` marker (which lands at a later seq) had
            # been read — so the turn's duration was applied to an already-empty
            # part list and dropped, and replay showed no "N s" where the live
            # view had one. Accumulating also matches the live stream, where an
            # error frame is just another part of the running message.
            parts.append(
                SessionPart(
                    kind="error",
                    text=str(row.get("message") or ""),
                    recoverable=bool(row.get("recoverable", False)),
                ))
            continue
        if row.get("_type") == "notice":
            parts.append(SessionPart(kind="notice", text=str(row.get("text") or ""),
                                     code=str(row.get("code") or "")))
            continue
        if row.get("_type") == "permission":
            # Buffer until its matching tool_call step is emitted (see
            # pending_perms above); keeps the auth card adjacent to the tool it
            # authorized, matching the live frame order.
            pending_perms.append(row)
            continue
        if row.get("_type") == "question":
            # Linked records render with their tool calls; keep orphan records here.
            if str(row.get('call_id') or '') not in question_calls:
                qstep = _question_step(row)
                if qstep is not None:
                    parts.append(SessionPart(kind="step", step=qstep))
            continue
        if row.get("_type") == "skill_invocation":
            # A slash-skill turn persists the EXPANDED prompt as the user row
            # (that is what the model must see); this marker precedes it and
            # carries what the user actually typed + the picked skill ids
            # (and, for configuration-style turns, the segments as sent).
            pending_skill = {
                "original_text":
                str(row.get("original_text") or ""),
                "skill_ids":
                [str(s) for s in (row.get("skill_ids") or []) if s],
                "segments": [
                    s for s in (row.get("segments") or [])
                    if isinstance(s, dict)
                ],
                "file_references": [
                    p for p in (row.get("file_references") or [])
                    if isinstance(p, str)
                ],
            }
            continue
        role = row.get("role")
        if role == "user":
            flush()
            content = row.get("content")
            if content is not None:
                # flatten, not str(): a block list rendered as a Python repr
                # is what the user would see as their own message on reload.
                display = (pending_skill
                           or {}).get("original_text") or _message_text(content)
                # Persisted user rows can carry framework <system-reminder>
                # blocks (skill update notices prefixed at enqueue, prompt-file
                # update notices, memory recall appended by the SDK). They are
                # for the model; replay shows only the user's words.
                display = _REMINDER_RE.sub("", display).strip()
                skill_ids = (pending_skill or {}).get("skill_ids") or []
                sent_segments = (pending_skill or {}).get("segments") or []
                reference_paths = (pending_skill or {}).get("file_references") or []
                pending_skill = None
                text, paths = _split_attached(display)
                # Images are persisted structurally on the row as well. Prefer
                # that over the text block: parsing prose is a fallback for rows
                # written before the field existed, and it cannot distinguish an
                # image the model actually saw from a path it was merely told
                # about. Order is preserved so replayed cards match the chips.
                deliveries: dict[str, str] = {}
                for att in row.get("attachments") or []:
                    if not isinstance(att, dict) or att.get("type") != "image":
                        continue
                    att_path = str(att.get("path") or "")
                    if att_path and att_path not in paths:
                        paths.append(att_path)
                    # Stamped once by the SDK when this turn was answered, so it
                    # says what the model actually received THEN rather than
                    # what the switch happens to say now.
                    if att_path and att.get("delivery"):
                        deliveries[att_path] = str(att["delivery"])
                files = (_attached_files(project, paths, deliveries)
                         if paths and project is not None else [])
                for file in files:
                    file.reference = file.path in reference_paths
                # Configuration-style echo: prefer the segments AS SENT by the
                # composer (skill id + display name + text); fall back to
                # rebuilding from bare skill ids for older records.
                if sent_segments:
                    segments = sent_segments
                elif skill_ids:
                    segments = [{
                        "type": "skill",
                        "id": sid
                    } for sid in skill_ids] + ([{
                        "type": "text",
                        "text": text.strip()
                    }] if text.strip() else [])
                else:
                    segments = []
                messages.append(
                    SessionMessage(
                        role="user",
                        message_id=row.get('message_id') or f"user-{row.get('seq')}",
                        turn_id=row.get('turn_id'),
                        content=text,
                        files=files,
                        segments=segments,
                    ))
        elif role == "assistant":
            segment_id = segment_id or row.get('segment_id') or f"assistant-{row.get('seq')}"
            logical_turn = row.get('turn_id')
            turn_log_seq = row.get("seq")
            # An interrupted round's unsigned partial reasoning is persisted
            # under a display-only key (replaying it would 400 on Anthropic);
            # it renders as a normal finished thought block.
            reasoning = row.get("reasoning_content") or row.get(
                "interrupted_reasoning")
            if reasoning:
                # One persisted reasoning block per assistant row, placed before
                # that row's answer text / tool steps (stream order); its elapsed
                # time replays as "thought Ns".
                dur = row.get("reasoning_duration")
                parts.append(
                    SessionPart(
                        kind="thought",
                        text=str(reasoning),
                        duration=int(dur) if isinstance(dur,
                                                        (int,
                                                         float)) else None,
                    ))
            tool_calls = row.get("tool_calls")
            if tool_calls:
                # This row's content is the model's mid-turn narration: the
                # live stream showed it, so replay does too — verbatim. Only an
                # empty string (→ empty text part) or framework filler is
                # skipped (same rule as the no-tool-call branch below, so a
                # ``content_placeholder`` row is honored whatever its shape).
                narration = str(row.get("content") or "")
                if narration and not is_placeholder_content(row):
                    append_text(narration)
                # SERVER-SIDE grouping truth: this assistant row's tool_calls
                # array IS one tool round — every step it yields shares one
                # `group` id, so the frontend nests them under one accordion
                # (matching the live mapper's group stamping).
                group_seq += 1
                # Intermediate step; its content is a placeholder, not an answer.
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    # Accumulate this loop's written/edited files (plus
                    # "plan.md" for todo writes) for the turn's changed-files
                    # summary.
                    call_id = str(tc.get('id') or '')
                    was_skipped = call_id in skipped
                    wpath = _changed_entry(tc, ws, plan_paths) if call_id in completed else None
                    if wpath and wpath not in turn_changed_seen:
                        turn_changed_seen.add(wpath)
                        turn_changed.append(wpath)
                    # A todo_write is plan machinery: append a plan SNAPSHOT
                    # at this point in the timeline (never a step card, and
                    # never refreshed in place) — mirrors the live stream, where
                    # every plan update adds a new frozen block. The composer's
                    # pinned panel is the live/aggregated view.
                    entries = None if was_skipped else _plan_entries(tc, results)
                    if entries is not None:
                        parts.append(_plan_part(entries))
                        continue
                    # Any other tool call becomes its own linear step part
                    # (``durations`` supplies the persisted tool elapsed time).
                    # Consume the matching restricted-mode ask FIRST (before the
                    # step-None check): a DENIED call drops its step, but the
                    # rejected auth card must still render at the call's original
                    # position (not flushed to the turn end). Pair by call_id
                    # (exact even for parallel identical calls), falling back to
                    # (tool, args) FIFO for old logs / empty ids.
                    tool_name = str(
                        tc.get("tool_name")
                        or (tc.get("function") or {}).get("name") or "")
                    perm = _take_matching_perm(tool_name,
                                               tc.get("arguments"),
                                               call_id=str(tc.get("id") or ""))
                    if perm is not None:
                        pstep = _permission_step(perm)
                        if pstep is not None:
                            pstep.meta["group"] = group_seq
                            parts.append(
                                SessionPart(kind="step", step=pstep))
                    if call_id in question_records:
                        if call_id not in rendered_questions:
                            qstep = _question_step(question_records[call_id])
                            qstep.meta['group'] = group_seq
                            parts.append(SessionPart(kind='step', step=qstep))
                            rendered_questions.add(call_id)
                        continue
                    step = _history_step(tc,
                                         errored,
                                         results,
                                         durations,
                                         project,
                                         attachments=attachments,
                                         has_auth_card=perm is not None)
                    if step is not None:
                        if was_skipped:
                            step.meta['status'] = 'skipped'
                            step.meta.pop('error', None)
                        step.meta["group"] = group_seq
                        parts.append(SessionPart(kind="step", step=step))
            else:
                content = row.get("content")
                # A synthetic filler content (the interrupt seal's neutral
                # placeholder) only exists to close the turn for the model; the
                # UI shows the interrupted badge (below) instead of the literal.
                if content and not is_placeholder_content(row):
                    append_text(str(content))
            if row.get("interrupted"):
                # Faithful-interrupt marker: the row carries its partial content
                # verbatim (rendered above); the badge marks the exact stop
                # point so replay matches what the live view showed.
                parts.append(SessionPart(kind="interrupted"))
        # system / plain tool rows are not rendered (tool errors handled above).

    flush()
    return messages


def delete_session(sid: str) -> None:
    from app.backends.ms_agent.runtime import registry

    found = find_session(sid)
    if not found:
        raise NotFound("Conversation not found.")
    _project, _session, sm = found
    registry.discard(sid)  # stop any live agent before removing its log
    sm.delete(sid)
    sidecar.drop("sessions", sid)


def update_session(sid: str, body: SessionUpdate) -> Session:
    """Rename a session (update its title)."""
    found = find_session(sid)
    if not found:
        raise NotFound("Conversation not found.")
    project, session, _sm = found
    if body.title is not None:
        sm_for(project).update(sid, name=body.title)
        session = sm_for(project).get(sid)
    return session_to_schema(session)


def mark_session_read(sid: str) -> None:
    """Clear the unread flag a background turn left behind (see
    chat._drain_abandoned_turn). Idempotent — the frontend calls this whenever a
    session view is opened, and once more when a turn finishes with the view
    open, which is what settles the race between an attached viewer and the
    drain task both waking on the same turn-end event.

    Resolved through find_session first: an unknown id must 404 rather than
    silently accrete a sidecar entry no session will ever read.
    """
    if not find_session(sid):
        raise NotFound("Conversation not found.")
    sidecar.merge("sessions", sid, {"unread": False})


def _artifact_id(path: str) -> str:
    return "art_" + hashlib.sha1(path.encode("utf-8")).hexdigest()[:12]


def _ws_root(project) -> str | None:
    """The project workspace root — the working directory file-tool relative
    paths resolve against (``project.path``; mounted dir for mounted projects,
    the internal project dir otherwise)."""
    try:
        p = str(getattr(project, "path", "") or "")
        return os.path.normpath(p) if p else None
    except Exception:
        return None


def _resolve_tool_path(workspace: str, path: str) -> str:
    """Absolute, normalized location of a file-tool path argument (relative
    paths join the workspace root — the tools' working directory)."""
    p = path if os.path.isabs(path) else os.path.join(workspace, path)
    return os.path.normpath(p)


def _workspace_rel(workspace: str, abspath: str) -> str | None:
    """``abspath`` as a workspace-relative path, or None when it lies OUTSIDE
    the workspace (session dir, ``..`` escapes, absolute paths elsewhere) —
    such writes are session/system state, not workspace deliverables."""
    root = os.path.normpath(workspace)
    if not abspath.startswith(root + os.sep):
        return None
    return os.path.relpath(abspath, root)


_RENDERED_MD_RE = re.compile(r"^OK: rendered plan markdown to (.+)$")


def plan_paths_in_rows(rows: list[dict], workspace: str) -> set[str]:
    """Absolute locations of this session's PLAN files, as reported by the
    todo tool itself — no filename heuristics: a plan named ``xxx_plan.md``
    (or anything else) is recognized because the tool call said so, not
    because of how it is named. Sources:

    - ``todo_write`` results carry ``plan_path`` (the plan json, relative to
      the tool's output dir); its auto-rendered same-stem ``.md`` twin counts
      too.
    - ``todo_render_md`` results name the markdown file they produced (the
      model may point it anywhere, e.g. into the workspace under any name).
    - persisted ``loop_end`` markers carry the resolved ``plan_file``.

    Used to keep plan files out of the file ledgers (changed_files summary,
    session artifacts → the composer's file list)."""
    out: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        pf = row.get("plan_file")
        if row.get("_type") == "loop_end" and isinstance(pf, str) and pf:
            out.add(os.path.normpath(pf))
            continue
        if row.get("role") != "tool":
            continue
        content = str(row.get("content") or "").strip()
        m = _RENDERED_MD_RE.match(content)
        if m:
            out.add(_resolve_tool_path(workspace, m.group(1).strip()))
            continue
        if '"plan_path"' not in content:
            continue
        try:
            data = json.loads(content)
        except (ValueError, TypeError):
            continue
        pp = data.get("plan_path") if isinstance(data, dict) else None
        if isinstance(pp, str) and pp:
            ap = _resolve_tool_path(workspace, pp)
            out.add(ap)
            stem, ext = os.path.splitext(ap)
            if ext == ".json":
                out.add(stem + ".md")
    return out


def latest_rendered_plan_md(rows: list[dict], workspace: str) -> str | None:
    """Absolute path of the LAST markdown the todo tool rendered in ``rows``
    (a ``todo_render_md`` result), or None. The most recently created/updated
    plan artifact is the one the plan chip should point at."""
    latest: str | None = None
    for row in rows:
        if not isinstance(row, dict) or row.get("role") != "tool":
            continue
        m = _RENDERED_MD_RE.match(str(row.get("content") or "").strip())
        if m:
            latest = _resolve_tool_path(workspace, m.group(1).strip())
    return latest


def _written_path(tc: dict) -> str | None:
    """The workspace path a ``file_system---write_file/edit_file`` tool_call
    targets, or None if this call isn't a file write/edit. Shared by the
    artifact ledger and the per-loop changed-files summary."""
    from app.backends.ms_agent.chat import _PATH_KEYS, _as_dict

    if not isinstance(tc, dict):
        return None
    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
    name = str(tc.get("tool_name") or fn.get("name") or "")
    base, _, leaf = name.partition("---")
    if base != "file_system" or leaf not in ("write_file", "edit_file"):
        return None
    args = _as_dict(tc.get("arguments", fn.get("arguments")))
    return next(
        (args[k]
         for k in _PATH_KEYS if isinstance(args.get(k), str) and args[k]),
        None,
    )


def _is_plan_write(tc: dict) -> bool:
    """True for a todo tool call that created/updated the session plan files
    (``todo_write`` rewrites them; ``todo_render_md`` renders the markdown),
    so the loop's changed-files summary carries the reserved ``plan.md``
    marker (the plan is session state, not a workspace file — its content is
    served by ``GET /sessions/{id}/plan``)."""
    if not isinstance(tc, dict):
        return False
    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
    name = str(tc.get("tool_name") or fn.get("name") or "")
    return name in ("todo_list---todo_write", "todo_list---todo_render_md")


def _changed_entry(
    tc: dict,
    workspace: str | None = None,
    plan_paths: set[str] | None = None,
) -> str | None:
    """This tool_call's contribution to the changed-files summary: the
    workspace-relative path of a file write/edit, the reserved ``"plan.md"``
    marker for a plan write, else None. With a ``workspace`` root, file
    writes that resolve OUTSIDE it (e.g. the model copying its plan into the
    session dir via ``..`` or an absolute path) or onto a known plan file
    (``plan_paths``) are excluded — they are plan/session state, not
    workspace deliverables."""
    if _is_plan_write(tc):
        return "plan.md"
    path = _written_path(tc)
    if not path:
        return None
    if workspace is None:
        return path
    ap = _resolve_tool_path(workspace, path)
    if plan_paths and ap in plan_paths:
        return None
    return _workspace_rel(workspace, ap)


def _successful_tool_call_ids(rows: list[dict]) -> set[str]:
    return {
        str(row["tool_call_id"]) for row in rows
        if row.get("role") == "tool" and row.get("tool_call_id")
        and row.get("_source") != "compaction" and not row.get("is_error")
        and row.get("execution_status", "completed") == "completed"
    }


def changed_files_in_rows(
    rows: list[dict],
    workspace: str | None = None,
    plan_paths: set[str] | None = None,
) -> list[str]:
    """Files changed across the given assistant rows, in first-write order,
    deduped: workspace-relative paths written/edited plus the reserved
    ``plan.md`` marker when the todo plan was rewritten. With a ``workspace``
    root, out-of-workspace writes and plan files (``plan_paths``, derived
    from the rows when omitted) are filtered out. The per-loop equivalent of
    the session-wide artifact ledger — used to summarize a completed
    tool-call loop (frontend collapses the intermediate steps and shows this
    changed-files set)."""
    if workspace is not None and plan_paths is None:
        plan_paths = plan_paths_in_rows(rows, workspace)
    ordered: list[str] = []
    seen: set[str] = set()
    completed = _successful_tool_call_ids(rows)
    for row in rows:
        if row.get("role") != "assistant" or row.get("_source") == "compaction":
            continue
        for tc in row.get("tool_calls") or []:
            if str(tc.get("id") or "") not in completed:
                continue
            path = _changed_entry(tc, workspace, plan_paths)
            if path and path not in seen:
                seen.add(path)
                ordered.append(path)
    return ordered


def list_artifacts(sid: str) -> list[Artifact]:
    """Per-conversation artifact ledger: every workspace file the agent WROTE or
    EDITED during this session, in first-write order, deduped by path.

    Derived from the immutable, append-only SessionLog tool-call records (not a
    live directory scan), so it reflects what the conversation produced
    regardless of what the user later did to those files: a file the agent wrote
    but the user then deleted stays listed as ``deleted=True`` (the design's
    greyed "deleted" card), and a later user edit does not remove the entry.

    v1 only tracks the ``file_system`` write/edit tools, which carry an explicit
    path argument. Files created indirectly by ``code_executor``/shell are not
    captured here (no reliable path in the call); a workspace-snapshot diff over
    the SDK's ``.ms_agent/snapshots/`` repo is the planned follow-up.
    """
    found = find_session(sid)
    if not found:
        raise NotFound("Conversation not found.")
    project, session, sm = found
    try:
        rows = sm.get_session_log(session).get_all_messages()
    except Exception:
        rows = []

    # The ledger only lists WORKSPACE deliverables: writes resolving outside
    # the workspace (e.g. the model copying its plan into the session dir via
    # ``..`` or an absolute path) and the session's plan files (identified by
    # the todo tool's own reports — any configured filename) are excluded, so
    # the composer's file list stays plan-free and workspace-scoped. Entries
    # are normalized workspace-relative paths, first-write order, deduped.
    ws = _ws_root(project) or str(project.path)
    plan_paths = plan_paths_in_rows(rows, ws)
    # Belt and braces: the session's own plan files at the webui default
    # location, in case no todo result made it into the log.
    try:
        from app.backends.ms_agent.config import session_dir

        sdir = session_dir(project, session)
        plan_paths |= {
            os.path.normpath(os.path.join(sdir, n))
            for n in ("plan.json", "plan.md")
        }
    except Exception:
        pass

    ordered = [
        path for path in changed_files_in_rows(rows, ws, plan_paths)
        if path != "plan.md"
    ]

    out: list[Artifact] = []
    for path in ordered:
        abs_path = os.path.join(ws, path)
        try:
            st = os.stat(abs_path)
            size = int(st.st_size)
            updated = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            deleted = False
        except OSError:
            # Written during the turn but gone now — keep it, marked deleted.
            size = 0
            updated = datetime.now(tz=timezone.utc)
            deleted = True
        out.append(
            Artifact(
                id=_artifact_id(path),
                session_id=sid,
                path=path,
                name=os.path.basename(path.rstrip("/")) or path,
                kind="file",
                size=size,
                updated_at=updated,
                deleted=deleted,
            ))
    return out


def update_session_model(sid: str, model_id: str) -> dict:
    from app.backends.ms_agent import agent_settings, session_models
    from app.backends.ms_agent.settings_store import settings_lock

    found = find_session(sid)
    if not found:
        raise NotFound("Conversation not found.")
    project, _, manager = found
    with manager.transaction_lock(), settings_lock():
        saved = session_models.change(project, sid, model_id)
        return {"session": session_to_schema(saved), "settings": agent_settings.get_settings()}


def update_execution_mode(sid: str, value: str) -> Session:
    from ms_agent.project.session import ExecutionModeLocked
    from app.backends.errors import BadRequest
    found = find_session(sid)
    if not found:
        raise NotFound("Conversation not found.")
    _, _, manager = found
    try:
        return session_to_schema(manager.set_execution_mode(sid, value))
    except ExecutionModeLocked:
        raise Conflict("execution_mode_locked") from None
    except ValueError as exc:
        raise BadRequest(str(exc)) from None


def update_session_thinking(sid: str, model_id: str, effort: str) -> Session:
    from app.backends.ms_agent import session_models
    found = find_session(sid)
    if not found:
        raise NotFound('Conversation not found.')
    project, _, _ = found
    return session_to_schema(session_models.change_thinking(project, sid, model_id, effort))
