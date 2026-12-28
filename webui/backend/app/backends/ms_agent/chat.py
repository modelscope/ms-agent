"""POST /api/chat over Route A: enqueue one user turn, stream its events.

The frontend sends the full message list each turn; the agent owns history via
SessionLog, so we only forward the latest user message. Events map to the
frontend's ChatChunk contract (frontend/app/lib/agentProvider.ts)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from mimetypes import guess_type

from app.backends.errors import BadRequest
from app.backends.ms_agent.common import (
    _is_cheap_title,
    _is_default_name,
    _title_from_text,
    autoname_session,
    find_session,
    home,
    resolve_project,
    sm_for,
)
from app.backends.ms_agent import sidecar, titler
from app.backends.ms_agent.runtime import (
    DRIVER_DONE,
    DRIVER_ERROR,
    TURN_END,
    RuntimeRetired,
    registry,
)
from app.schemas.chat import ChatChunk, ChatRequest

logger = logging.getLogger("app.ms_agent.chat")


def _inline_path(path: str) -> str:
    # Use a longer code span for filenames containing backticks.
    if "`" in path:
        fence = "`" * (1 + max(map(len, re.findall(r"`+", path))))
        return f"{fence} {path} {fence}"
    return f"`{path}`"


def _content_parts(msg) -> tuple[str, list[str]]:
    """Extract ``(plain_text, skill_ids)`` from a message whose ``content`` is
    either a plain string or a configuration-style segment array
    (``[{type: text|skill|file, ...}]``). Legacy ``msg.skills`` ids are merged in
    for wire compatibility."""
    if msg is None:
        return "", []
    content = msg.content or ""
    if isinstance(content, str):
        text, ids = content.strip(), []
    else:
        if any(s.type == "file" for s in content):
            # Inline clients keep text verbatim, including spaces around tags.
            # A skill expands separately and still separates adjacent words.
            parts = []
            previous_file = False
            for segment in content:
                if segment.type == "text" and not segment.text:
                    continue
                if segment.type == "file":
                    if previous_file:
                        parts.append(" ")
                    parts.append(_inline_path(segment.path))
                else:
                    parts.append(segment.text if segment.type == "text" else " ")
                previous_file = segment.type == "file"
            text = "".join(parts).strip()
        else:
            text = " ".join(
                s.text for s in content if s.type == "text" and s.text
            ).strip()
        # Candidates for the SDK's find_skill (slug / frontmatter name): the
        # display name the composer sent resolves there; the WebUI asset id
        # (``src::…``) is kept as a fallback candidate.
        ids = []
        for s in content:
            if s.type != "skill":
                continue
            for cand in (s.name, s.id):
                if cand and cand not in ids:
                    ids.append(cand)
    for sid in getattr(msg, "skills", None) or []:  # deprecated field
        if sid and sid not in ids:
            ids.append(sid)
    return text, ids


# Image media types every provider on our roster accepts once GIF is
# transcoded (the SDK does that). Decided on the SERVER from the real file name,
# never from the client's `type` field: that arrives over HTTP and history
# replay carries only paths anyway.
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def _image_media_type(path: str) -> str | None:
    """``image/*`` for a path we can send as an image, else None."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in _IMAGE_EXTS:
        return None
    ctype = guess_type(path)[0] or ""
    if ctype.startswith("image/"):
        return ctype
    return "image/jpeg" if ext in (".jpg", ".jpeg") else f"image/{ext[1:]}"



def _compose_turn(msg) -> tuple[str, list[dict]]:
    """``(prompt, attachments)`` for one user turn.

    Images and ordinary files diverge here, because only one of them the model
    can actually perceive:

    * **images** become ``attachments`` — image references the SDK expands into
      provider-native image blocks at the wire. Each gets an ``Image N: <file>``
      label, which is what lets a follow-up say "the second image" (and is
      Anthropic's own documented recommendation for multi-image turns);
    * **ordinary files** keep the previous behaviour exactly: a path listed in
      the prompt for the file tools to read.

    Both kinds still appear in the ``[Attached files]`` text block. That block is
    the durable session↔files mapping history replay reconstructs cards from, so
    dropping images out of it would make them vanish from reloaded history.

    **What this function must NOT say.** It runs when the request arrives, before
    anything has decided whether the images will actually be sent — the switch,
    the endpoint and the encoder are all downstream of here. It used to append

        (Image 1: a.png are shown to you directly above as images
         — no need to read those with file tools.)

    and that sentence was written verbatim into the session log, so it outlived
    every model switch and every toggle. A turn whose images never left the
    building still carried a permanent claim that they had, plus an instruction
    not to reach for the file tools either. Measured consequence: asked to "read
    it with a tool", the model refused, citing an ability it had been told it did
    not need. The claim about visibility now comes from the layer that knows —
    the transport, per request, per image — and nothing durable asserts it.

    Attachment order is the order the composer sent, which is the order the chips
    appear in.
    """
    if msg is None:
        return "", []
    text, _ = _content_parts(msg)
    files = getattr(msg, "files", None) or []
    if not files:
        return text, []

    attachments: list[dict] = []
    lines: list[str] = []
    for f in files:
        # A ``- <path>`` line must stay EXACTLY that: `_split_attached` reads
        # these back on replay by taking everything after "- ", so an inline
        # annotation would become part of the path — and a filename may legally
        # contain " (" ("screenshot (1).png"), so there is no safe way to trim
        # one off again. Per-image notes therefore go on their own trailing
        # line, which the parser ignores.
        lines.append(f"- {f.path}")
        media_type = None if f.type == 'folder' else _image_media_type(f.path)
        if media_type:
            attachments.append({
                "type": "image",
                "path": f.path,
                "media_type": media_type,
                # Advisory only: the transport renumbers across the whole
                # request, because per-turn numbering gave two different
                # pictures the same name in a two-turn conversation.
                "label": f"{f.name or os.path.basename(f.path)}",
            })

    # Neutral: it lists what is attached and says nothing about what any of it
    # will look like to the model. "use the file tools to read them" was part of
    # the same over-claim — true for a PDF, a dead end for an image whose
    # contents cannot enter the conversation at all.
    header = "[Attached files] (paths are relative to the project workspace root):"
    block = "\n".join([header, *lines])
    prompt = f"{text}\n\n{block}" if text else block
    return prompt, attachments


def _compose_prompt(msg) -> str:
    """Prompt text only. Kept for callers/tests that do not need attachments."""
    return _compose_turn(msg)[0]


def _touch_session(project, session_id: str) -> None:
    """Bump the session's ``updated_at`` to now.

    The SDK only refreshes that timestamp inside ``SessionManager.update()``,
    i.e. when session METADATA changes. Appending conversation rows goes through
    SessionLog and never touches the meta file, so before this the field really
    recorded "when the title was generated" (the one ``update()`` call webui
    makes) rather than the last activity. Session lists are ordered by it, so a
    long-running conversation stayed stuck at the bottom while brand-new ones
    sat on top. Called at the START of every turn so the ordering reflects the
    conversation the user is actually in, without waiting for it to finish.
    """
    try:
        sm_for(project).update(session_id)
    except Exception:  # ordering is cosmetic; never fail a turn over it
        logger.debug("session touch failed", exc_info=True)


def _resolve_or_create(req: ChatRequest):
    """Return (project, session). Reuse an existing session by id; otherwise
    create one under the requested project (default project when unspecified)."""
    if req.session_id:
        found = find_session(req.session_id)
        if found:
            project, session, _sm = found
            if req.execution_mode is not None and req.execution_mode != session.execution_mode:
                from app.backends.errors import Conflict
                raise Conflict('The conversation mode cannot be overridden by a chat request.')
            _touch_session(project, session.id)
            return project, session
        from app.backends.errors import NotFound
        raise NotFound("Conversation not found.")
    try:
        project = resolve_project(req.project_id)
    except KeyError:
        project = resolve_project(None)  # unknown id -> default project
    from app.backends.ms_agent import session_models

    text, skills = _content_parts(req.message)
    if req.message and not text and not skills and not req.message.files:
        raise BadRequest('The message is empty')
    # Check before creation to avoid an empty sidebar entry. Admitted retries
    # must reach the controller even if their attachments have since changed.
    if req.message and req.message.files:
        from ms_agent.project import Workspace
        manager = sm_for(project)
        if not req.input_id or not manager.get(manager.session_id_for_request(req.input_id)):
            try:
                Workspace(project.path, create=False).validate_attachments(
                    [file.model_dump() for file in req.message.files])
            except ValueError as exc:
                raise BadRequest(str(exc)) from None
    first_text = text or (f'/{skills[0]}' if skills else
                          req.message.files[0].name if req.message and req.message.files else '')
    session = session_models.create(project, name=_title_from_text(first_text),
                                    model_id=req.model_id, reasoning_effort=req.reasoning_effort,
                                    execution_mode=req.execution_mode,
                                    request_id=req.input_id)
    if req.model_selection_manual:
        sm_for(project).mark_model_manual(session)
    return project, session


def _delta(chunk: ChatChunk) -> dict:
    # Emit a plain SSE `data:` frame (default `message` event). The frontend
    # routes purely on the payload's `type`, so no custom `event:` name is
    # needed; the terminal frame is just a chunk with type=="done".
    return {"data": chunk.model_dump_json()}


def _turn_frame(rt) -> dict:
    """A `turn` frame carrying how long the RUNNING turn has been going.

    The turn origin lives on the runtime (set when the prompt is enqueued), so
    it is the same clock for the original stream and for a later re-attach — a
    client that joins (or reloads) mid-turn learns the real elapsed time
    instead of restarting its counter from zero.

    It also carries the turn's own user message (`meta.user`) while one is
    known. A viewer that joins mid-turn cannot get that row from history: the
    SDK appends it only when the driver picks the prompt up. See
    SessionRuntime.turn_user.
    """
    origin = getattr(rt, "turn_started_at", None)
    elapsed = int((time.monotonic() - origin) * 1000) if origin else 0
    meta: dict = {"elapsed_ms": elapsed}
    user = getattr(rt, "turn_user", None)
    if user:
        meta["user"] = user
    return _delta(ChatChunk(type="turn", meta=meta))


# Re-send the turn age at most this often (seconds) while frames flow, so the
# client's ticking counter is re-based against the server clock (second-level
# drift correction) without flooding the stream.
_TURN_SYNC_INTERVAL = 5.0

# How long `attach` waits for an accepted turn's runtime to become observable
# (cold build: resolve MCP, spawn servers, build the agent — measured at ~6s,
# and a queued turn also waits out the one before it). Past it the viewer falls
# back to history instead of holding an SSE open indefinitely.
_ATTACH_START_WAIT_S = 90.0
_ATTACH_POLL_S = 0.05


# Plan (todo) status -> frontend task status (agentProvider.ts TaskStatus).
_PLAN_STATUS = {"pending": "pending", "in_progress": "running", "completed": "done"}
# Candidate argument keys carrying a file path, for nicer file_read/file_write cards.
_PATH_KEYS = ("path", "file_path", "target_file", "filename", "file")


def _as_dict(args) -> dict:
    """Tool arguments arrive as a dict or a raw JSON string; normalize to a dict."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, TypeError):
            return {}
    return args if isinstance(args, dict) else {}


def _apply_read_errors(meta: dict) -> None:
    """Map read_file's per-path diagnostics to the existing tool error card.

    Keep the original result and arguments intact for the session and model.
    Plain text, incomplete results and image descriptors are not errors.
    """
    values = _as_dict(meta.get("result"))
    paths = meta.get("paths") or [meta["path"]]
    if not values or values.keys() != set(paths):
        return

    errors = {}
    for path in paths:
        text = values[path]
        if not isinstance(text, str):
            continue
        if (text == f"Read file <{path}> failed: FileNotFound"
                or text.startswith((f"Read file <{path}> failed, error: ",
                                    f"Process file <{path}> failed, error: ",
                                    f"Access denied: Reading file <{path}> outside output directory",
                                    f"Error: File <{path}> is too large (",
                                    f"Error: File <{path}> appears to be binary."))
                or (("offset" in meta["arguments"] or "limit" in meta["arguments"])
                    and re.fullmatch(r"Error: offset (?:-?\d+|None) exceeds file length \(\d+ lines\)", text))):
            errors[path] = text
    if not errors:
        return

    # Keep the actual invocation intact. Each error card shows only its own
    # path and the options shared by this read, in request order.
    if len(paths) > 1:
        meta["read_failures"] = [
            {"path": path, "status": "error", "error": error,
             "arguments": {**meta["arguments"], "paths": [path]}}
            for path, error in errors.items()
        ]

    readable = [p for p in paths if p not in errors]
    if readable:
        meta["paths"] = readable
        meta["path"] = ", ".join(readable[:3])
    else:
        # Preserve the call-level outcome for single reads and session exports.
        meta.update(status="error", error="\n".join(errors.values()))


def _stringify(value) -> str:
    """Render a tool result for display: pass strings through, JSON-encode
    dicts/lists, else str()."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(value)


# Framework-generated assistant placeholder contents (SDK-side). They exist only
# to keep a content-less assistant message protocol-valid — NOT model output, so
# they must never surface in the UI. New logs are self-describing (the SDK flags
# synthetic filler with ``content_placeholder``, and no longer fills a tool-call
# turn at all); these literals are the OLD-log fallback. Mirrors
# ms_agent.agent.llm_agent (INTERRUPTED_PLACEHOLDER + the removed tool-call
# placeholder); kept webui-local to avoid importing SDK internals.
_INTERRUPTED_PLACEHOLDER = "[interrupted]"
_TOOLCALL_PLACEHOLDER = "Let me do a tool calling."


def is_placeholder_content(row: dict) -> bool:
    """True when this row's ``content`` is framework filler, not model output.

    Structural first: ``content_placeholder`` (set by the SDK seal and by the
    webui fallback seal) is authoritative and applies to ANY row shape.

    The literal comparison is only a fallback for logs written before that flag
    existed, and is deliberately narrowed by corroborating structure so a
    GENUINE reply that happens to equal a literal is never hidden:

    - ``[interrupted]`` counts only on a row flagged ``interrupted``;
    - ``Let me do a tool calling.`` counts only on a row that carries
      ``tool_calls`` (the only situation the SDK ever injected it).

    Non-string content (multimodal block lists) is never filler — and must not
    be compared against a string set, which would raise TypeError on an
    unhashable value and 500 the whole history endpoint.
    """
    if row.get("content_placeholder"):
        return True
    content = row.get("content")
    if not isinstance(content, str):
        return False
    if content == _INTERRUPTED_PLACEHOLDER:
        return bool(row.get("interrupted"))
    if content == _TOOLCALL_PLACEHOLDER:
        return bool(row.get("tool_calls"))
    return False


# Built-in tool servers (the SDK's own `server---tool` namespaces). Anything
# else with a `---` separator is an MCP server — the UI labels those "call
# MCP" instead of "call tool" (meta.source below).
_BUILTIN_SERVERS = {
    "todo_list", "task_control", "file_system", "skills", "code_executor",
    "web_search", "unified_memory", "agent_tools", "semantic", "context",
}


def _tool_source(name: str) -> str:
    """``mcp`` for non-builtin `server---tool` names, else ``tool``."""
    base, sep, _ = name.partition("---")
    return "mcp" if (sep and base not in _BUILTIN_SERVERS) else "tool"


def _tool_step_meta(name: str, args: dict) -> dict | None:
    """Map one SDK tool call (`server---tool`) to a frontend `step` meta, or None
    to drop it. Matching is on the full name (server + leaf), never the short
    leaf alone, per the tool taxonomy.

    - todo_list / task_control -> None (plan machinery; shown as the task list).
    - ask_user                 -> None (the question CARD is authored from the
      question_requested event, which is the only thing carrying the questions;
      a tool card beside it would be a second, emptier copy of the same step).
    - file_system read          -> file_read (with a path).
    - file_system write_file    -> file_write; edit_file -> file_edit (distinct
      cards: a full-content write vs an in-place edit render differently).
    - file_system grep/glob      -> search (a workspace query).
    - skills skill_view          -> skill_load (the only one that loads a skill:
      its content, or one file inside it); skills_list -> skill_list (catalog
      listing, or a search when `query` is set); skill_manage -> skill_manage
      (create/edit/delete).
    - code_executor shell/py/nb  -> terminal (command / code body).
    - web_search *_search        -> search (a web query); fetch_page -> browser.
    - unified_memory             -> memory (add/replace/remove/read).
    - anything else (MCP, agent_tools, media, ...) -> the generic tool_call card,
      rendered by its unified tool name.
    """
    base, _, leaf = name.partition("---")
    if base in ("todo_list", "task_control", "ask_user"):
        return None
    if base == "file_system":
        if leaf in ("grep", "glob"):
            query = str(args.get("pattern") or args.get("glob") or args.get("path") or "")
            return {"kind": "search", "name": name, "query": query, "scope": "files"}
        path = next(
            (args[k] for k in _PATH_KEYS if isinstance(args.get(k), str) and args[k]),
            "",
        )
        # A multi-file read/edit passes `paths: [...]`. Keep the joined string
        # for display, but also surface the individual paths so the frontend's
        # "still exists?" check tests each one (matching the joined string
        # against the workspace set never hits — it false-flags "deleted").
        multi: list[str] = []
        if not path and isinstance(args.get("paths"), list):
            multi = [str(p) for p in args["paths"] if p]
            path = ", ".join(multi[:3])
        if path and leaf == "read_file":
            m = {"kind": "file_read", "path": path, "name": name}
            if multi:
                m["paths"] = multi
            return m
        if path and leaf == "write_file":
            m = {"kind": "file_write", "path": path, "name": name}
            if multi:
                m["paths"] = multi
            return m
        if path and leaf == "edit_file":
            m = {"kind": "file_edit", "path": path, "name": name}
            if multi:
                m["paths"] = multi
            return m
    if base == "skills":
        # The skills server exposes THREE unrelated actions; only skill_view
        # actually pulls a skill's content into the turn, so only it may read as
        # "load skill".
        if leaf == "skills_list":
            # One tool, two meanings: a bare call lists the catalog, a call with
            # `query` searches it.
            m = {"kind": "skill_list", "name": name}
            query = str(args.get("query") or "")
            if query:
                m["query"] = query
            return m
        if leaf == "skill_manage":
            return {"kind": "skill_manage", "name": name,
                    "action": str(args.get("action") or ""),
                    "skill": str(args.get("skill_id") or "")}
        # skill_view: the skill itself, or one file inside it — the display name
        # says which (the card renders this verbatim as its title chip).
        skill = str(args.get("skill_id") or leaf or name)
        file_path = str(args.get("file_path") or "")
        return {"kind": "skill_load",
                "name": f"{skill}/{file_path}" if file_path else skill}
    if base == "code_executor":
        if leaf == "shell_executor":
            return {"kind": "terminal", "name": name, "code": str(args.get("command") or "")}
        if leaf in ("python_executor", "notebook_executor"):
            return {"kind": "terminal", "name": name, "code": str(args.get("code") or "")}
    if base == "web_search":
        if leaf == "fetch_page":
            return {"kind": "browser", "name": name, "url": str(args.get("url") or "")}
        return {"kind": "search", "name": name, "query": str(args.get("query") or ""), "scope": "web"}
    if base == "unified_memory":
        action = str(args.get("action") or ("read" if leaf == "memory_read" else ""))
        return {"kind": "memory", "name": name, "action": action}
    return {"kind": "tool_call", "name": name, "source": _tool_source(name)}


# Step kinds whose own card CARRIES the authorization ask instead of being
# preceded by a generic "call tool" card: a terminal ask must show the command
# as a code block with Reject/Run (the command IS what the user judges), which
# the frontend's TerminalStepCard already renders from `state`. A search ask
# likewise belongs on the search card — otherwise the raw `web_search---x` tool
# name is what the user sees while the search runs, instead of "searching {q}".
# Same for file operations: the path is the thing being judged, and the card can
# then say "reading {path}" while it runs.
_AUTH_INLINE_KINDS = (
    "terminal", "search", "file_read", "file_write", "file_edit",
)


def _inline_auth_meta(meta: dict, tool: str, args: dict) -> dict:
    """Fold an authorization ask into its tool's own step card when that card
    can host the decision (``_AUTH_INLINE_KINDS``), else return ``meta``
    unchanged (the generic authorization card).

    The ask keeps every authorization field (state / request_id / session_id /
    tool_name / call_id ...) — only `kind` and the card's display payload come
    from the tool mapping, so the frontend renders the tool's own card and
    resolves the decision from the same card.
    """
    step = _tool_step_meta(tool, args)
    if step is None or step.get("kind") not in _AUTH_INLINE_KINDS:
        return meta
    return {**meta, **step}


def _context_compaction_meta(payload: dict) -> dict | None:
    """Display-only progress and outcomes for live events and SessionLog replay.

    Logs use tokens_before/tokens_after; UI events use before_tokens/after_tokens.
    Older successful records have no status, and older UI events default both
    counts to zero. Never turn a retained/failed attempt into a success notice
    or present those default counts as measured usage.
    """
    if payload.get("type") == "context_compaction_status" or payload.get("_type") == "context_operation":
        status = payload.get("status")
        if status not in ("running", "not_needed", "blocked", "failed", "cancelled"):
            return None
        return {"kind": "context_compaction", "status": status,
                "operation_id": payload.get("operation_id") or payload.get("id"),
                "started_at_ms": payload.get("started_at_ms", 0),
                "trigger": payload.get("trigger", "auto"), "reason": payload.get("reason", "")}
    if payload.get("status") not in (None, "", "completed", "success"):
        return None
    if payload.get("error") or payload.get("is_error") or payload.get("success") is False:
        return None
    meta: dict = {"kind": "context_compaction"}
    if payload.get("strategy") in ("decision_selection", "llm_summary"):
        meta["strategy"] = payload["strategy"]
    lines = payload.get("source_lines")
    if meta.get("strategy") == "llm_summary" and type(lines) is int and lines > 0:
        meta["source_lines"] = lines
    before = payload.get("before_tokens", payload.get("tokens_before"))
    after = payload.get("after_tokens", payload.get("tokens_after"))
    if type(before) is int and before > 0 and type(after) is int and after >= 0:
        meta.update(before_tokens=before, after_tokens=after)
    for key in ('operation_id', 'trigger'):
        if payload.get(key):
            meta[key] = payload[key]
    memory = payload.get('memory_status') or (payload.get('memory') or {}).get('status')
    if memory:
        meta['memory_status'] = memory
    return meta


class _TurnMapper:
    """Assemble the frontend's ordered-parts view-model (agentProvider.ts) from
    the SDK's flat semantic event stream. Stateful per turn: streams reasoning as
    incremental `thought` frames carrying the id of the block they belong to
    (`meta.block`) and how old it is (`meta.elapsed_ms`); a final frame adds
    `meta.duration` to close that block. Tool calls emit standalone `step` frames
    in stream order; a todo plan (plan_updated) emits `task` frames rendered as a
    plain plan list — steps are no longer nested under tasks."""

    def __init__(self, session_id: str = "", resolved_permissions: list[dict] | None = None,
                 model_key=None, resolved_questions: list[dict] | None = None) -> None:
        self._session_id = session_id
        from app.backends.ms_agent.mapping import encode_model_id
        self._model_id = encode_model_id(*model_key) if model_key and all(model_key) else ""
        # Pre-resolved permissions (for attach replay only). Each entry has
        # {tool_name, arguments, state}. Consumed in order (FIFO per tool_name).
        self._resolved_perms: list[dict] = list(resolved_permissions or [])
        # Same idea for questions: a replayed ask must show what was chosen
        # rather than buttons for a decision already taken. Matched by call_id.
        self._resolved_questions: list[dict] = list(resolved_questions or [])
        self._reason_start: float | None = None
        # Reasoning blocks are identified like tool calls are by call_id: every
        # `thought` frame carries its block, so the frontend never has to guess
        # from "whatever part sits at the tail".
        self._reason_seq = 0
        self._reason_block: int | None = None
        # When this block's age was last stamped (at most once a second — every
        # delta would add bytes to thousands of frames).
        self._reason_synced: float | None = None
        # call_id -> (name, args, group). A tool step is deferred to
        # tool_call_completed (where ok/error is known), but the args + round
        # group live on tool_call_started.
        self._pending: dict[str, tuple[str, dict, int]] = {}
        # Tool-round grouping mirrors the assistant message's tool_calls ARRAY
        # directly: the SDK emits the whole array as consecutive
        # ToolCallStarted events BEFORE executing any of them, so "pending was
        # empty" marks the array's first element — no boundary inference
        # (content/reasoning heuristics) needed.
        self._group_seq = 0
        # Per-image outcome for this turn, in the order the transport reported
        # it. Persisted alongside the turn so a reloaded conversation can still
        # show which pictures the model actually received — the one fact the
        # user needs to tell a configuration problem from a hallucination.
        self._deliveries: list[dict] = []
        # True once a todo_write / todo_render_md completed this turn: the
        # session plan files changed, so the loop's changed-files summary
        # includes the reserved "plan.md" marker (todo steps themselves emit
        # no card — this flag is the only trace).
        self.plan_touched = False
        # Raw plan locations the todo tool reported this turn (todo_write's
        # `plan_path`, todo_render_md's target) — resolved at loop end to keep
        # plan files (any configured name) out of the changed-files summary.
        self.plan_reports: list[str] = []
        # The LAST markdown target a todo_render_md produced this turn (raw,
        # workspace-relative). Only a FALLBACK for the loop's `plan_file` — the
        # canonical plan.md todo_write maintains is preferred (see _plan_md_path).
        self.latest_plan_md_report: str | None = None

    #: Events that prove reasoning is over: the open block is closed (with its
    #: real elapsed time) BEFORE their frames go out, so a close always sits
    #: right after its own deltas even though the SDK reports `reasoning_ended`
    #: only once the whole response has drained. `image_delivered` is absent on
    #: purpose — it lands mid-reasoning and would cut one thought in two.
    _SEALS_THOUGHT = frozenset({
        "content_delta",
        "plan_updated",
        "tool_call_composing",
        "tool_call_started",
        "tool_call_completed",
        "permission_request",
        "permission_resolved",
        "question_requested",
        "question_resolved",
        "error",
    })

    def map(self, payload: dict) -> list[ChatChunk]:
        """Translate one AgentEvent dict into zero or more ChatChunks."""
        t = payload.get("type")
        # Event timestamps (stamped by the sink buffer) keep durations truthful
        # when a late viewer replays the buffer: elapsed time is between the
        # ORIGINAL events, not the replay instants.
        ts = payload.get("_ts")
        now = ts if isinstance(ts, (int, float)) else time.monotonic()
        chunks = self._map(payload, t, now)
        if t in self._SEALS_THOUGHT:
            return self._close_thought(now) + chunks
        return chunks

    def _map(self, payload: dict, t: str | None, now: float) -> list[ChatChunk]:
        if t == 'input_delivered':
            return [*self.flush(), ChatChunk(type='input', meta=payload)]
        if t == "content_delta":
            return [ChatChunk(type="text", content=payload.get("text", ""))]
        if t == "reasoning_started":
            # A block can still be open: a retried request (the SDK retries
            # `step`) starts a new one without the abandoned one ever ending.
            closed = self._close_thought(now)
            self._open_thought(now)
            return closed
        if t == "reasoning_delta":
            # Stream reasoning incrementally; the frontend appends to the block
            # named by `meta.block`. Start the clock lazily if we never saw the
            # start event.
            if self._reason_start is None:
                self._open_thought(now)
            text = payload.get("text", "")
            return [
                ChatChunk(type="thought", content=text,
                          meta=self._thought_meta(now))
            ] if text else []
        if t == "reasoning_ended":
            return self._close_thought(now)
        if t == "plan_updated":
            return self._tasks(payload.get("entries", []))
        if t == "tool_call_composing":
            # The model is still WRITING the call; nothing runs yet. Emitted so
            # the turn does not go visually silent while a large tool call is
            # transmitted — every byte of a written file travels inside the
            # arguments, which made a five-file round look frozen for over a
            # minute. Rendered as a placeholder card that `tool_call_started`
            # then replaces.
            return [ChatChunk(type="step", meta={
                "kind": "tool_composing",
                "status": "composing",
                "tool": payload.get("name", "") or "",
                "index": int(payload.get("index") or 0),
                "arguments_len": int(payload.get("arguments_len") or 0),
            })]
        if t == "decision_activity":
            if payload.get('action') not in ('intervene', 'degraded', 'selected'):
                return []
            return [ChatChunk(type="step", meta={"kind": "decision", **{
                key: payload.get(key, '') for key in ('phase', 'action', 'reason', 'evidence_id', 'selected_model')
            }})]
        if t == "image_delivered":
            # What actually happened to one attached image on this request.
            # Until this existed the fact was knowable only inside the transport
            # and was reported to the user only by the model, in prose it made
            # up — so "I can't see the image" could mean the switch was off, the
            # endpoint had refused, or the model was confabulating, and nothing
            # distinguished them. `reason` is a machine code; the sentence is
            # the frontend's, so it stays accurate and stays ours.
            state = str(payload.get("state") or "")
            reason = str(payload.get("reason") or "")
            self._deliveries.append({
                "index": int(payload.get("index") or 0),
                "path": str(payload.get("path") or ""),
                "filename": str(payload.get("filename") or ""),
                "state": state,
                "reason": reason,
            })
            return [ChatChunk(type="step", meta={
                "kind": "image_delivery",
                "state": state,
                "reason": reason,
                "index": int(payload.get("index") or 0),
                "path": str(payload.get("path") or ""),
                "filename": str(payload.get("filename") or ""),
                # Which model this is about, so the notice can offer to retry or
                # switch without the user having to work it out.
                "model": self._model_id if state == "degraded" else "",
            })]
        if t == "tool_call_started":
            # Stash name+args+group by call_id — the completed event lacks
            # arguments. The SDK flushes one round's WHOLE tool_calls array as
            # consecutive started events before running any tool, so an empty
            # pending map here means "first element of a new array" → new group.
            if not self._pending:
                self._group_seq += 1
            call_id = str(payload.get("call_id") or "")
            name = payload.get("name", "") or ""
            args = _as_dict(payload.get("arguments"))
            self._pending[call_id] = (name, args, self._group_seq)
            # Emit a live "running" card NOW so a slow tool (e.g. web_search)
            # shows immediate feedback instead of a blank gap; the completed
            # event's step (same call_id) replaces it in place on the frontend.
            # The card's final shape (ok/error + result) is authored on
            # completion in _tool_step.
            return self._tool_running_step(name, args, self._group_seq, call_id)
        if t == "tool_call_completed":
            return self._tool_step(payload)
        if t == "permission_request":
            return self._permission_step(payload)
        if t == "permission_resolved":
            return self._permission_resolved_step(payload)
        if t == "question_requested":
            return self._question_step(payload)
        if t == "question_resolved":
            return self._question_resolved_step(payload)
        if t in ("context_compacted", "context_compaction_status"):
            # Informational only: no tool group, thought seal or turn boundary.
            meta = _context_compaction_meta(payload)
            return [ChatChunk(type="step", meta=meta)] if meta is not None else []
        if t == "notice":
            return [ChatChunk(type="notice", content=payload.get("text", ""),
                              meta={"level": payload.get("level", "info"),
                                    "code": payload.get("code", "")})]
        if t == "error":
            return [ChatChunk(type="error", meta={
                "message": payload.get("message", ""),
                "recoverable": bool(payload.get("recoverable", False)),
            })]
        # user_message / turn_started / content_end -> none.
        return []

    def _tool_running_step(self, name: str, args: dict, group: int,
                           call_id: str) -> list[ChatChunk]:
        """A live 'executing' card emitted on tool_call_started. The frontend
        replaces it in place with the completed step (same call_id). Plan
        machinery (todo_list / task_control) renders no card, so skip it here
        too — its _tool_step_meta is None."""
        meta = _tool_step_meta(name, args)
        if meta is None:
            return []
        meta = {**meta, "tool": name, "arguments": args, "group": group,
                "call_id": call_id, "status": "running"}
        return [ChatChunk(type="step", meta=meta)]

    def _tool_step(self, payload: dict) -> list[ChatChunk]:
        """Emit a finished tool call's step card, carrying its full invocation
        (tool name + arguments + result) so the detail drawer can show it, plus
        ok/error status. Plan-machinery tools (todo_list / task_control) skip."""
        call_id = str(payload.get("call_id") or "")
        name, args, group = self._pending.pop(
            call_id,
            (payload.get("name", "") or "", {}, self._group_seq or 1),
        )
        if name in ("todo_list---todo_write", "todo_list---todo_render_md") \
                and not payload.get("error"):
            # The session plan files changed. Record the plan location the tool
            # reported (todo_write's `plan_path`, todo_render_md's target) so
            # loop end can keep plan files — under any configured name — out of
            # the changed-files summary (and, as a fallback, locate `plan_file`).
            self.plan_touched = True
            self._note_plan_report(name, payload.get("result"))
        meta = _tool_step_meta(name, args)
        if meta is None:
            return []
        # Full invocation, so the detail drawer can show arguments + result.
        # call_id lets the frontend replace this call's live "running" card in
        # place (instead of appending a duplicate).
        meta = {**meta, "tool": name, "arguments": args, "group": group,
                "call_id": call_id}
        result = payload.get("result")
        if payload.get("attachments"):
            meta["attachments"] = payload["attachments"]
        if result is not None:
            meta["result"] = _stringify(result)
        duration_s = payload.get("duration_s")
        if isinstance(duration_s, (int, float)):
            meta["duration_ms"] = int(duration_s * 1000)
        if payload.get('execution_status') == 'skipped':
            meta['status'] = 'skipped'
            meta['skip_reason'] = payload.get('skip_reason')
        elif payload.get("error"):
            meta = {**meta, "status": "error", "error": str(payload.get("error"))}
        elif meta["kind"] == "file_read":
            _apply_read_errors(meta)
        return [ChatChunk(type="step", meta=meta)]

    def _note_plan_report(self, name: str, result) -> None:
        """Extract the plan file location a completed todo call reported and
        stash it (raw, as the tool phrased it — resolved against the workspace
        at loop end). ``todo_write`` returns JSON with ``plan_path``;
        ``todo_render_md`` returns ``OK: rendered plan markdown to <path>``."""
        text = _stringify(result) if result is not None else ""
        if not text:
            return
        if name == "todo_list---todo_render_md":
            m = re.match(r"^OK: rendered plan markdown to (.+)$", text.strip())
            if m:
                target = m.group(1).strip()
                self.plan_reports.append(target)
                self.latest_plan_md_report = target
            return
        # todo_write: JSON payload with a relative plan_path (the plan json).
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return
        pp = data.get("plan_path") if isinstance(data, dict) else None
        if isinstance(pp, str) and pp:
            self.plan_reports.append(pp)

    def _permission_step(self, payload: dict) -> list[ChatChunk]:
        """Surface a restricted-mode ask (WebPermissionHandler emit) as an
        authorization card. The turn is suspended on the handler's Future until
        POST /api/chat/permission resolves it (or it times out to deny).

        A shell/code ask keeps its TERMINAL card instead (see _AUTH_INLINE_KINDS):
        the command is what the user is judging, so it must be shown as the
        terminal code block with Reject/Run, not as a generic "call tool" card
        with JSON arguments.

        During attach replay, the session log's resolved state is used so the
        card shows approved/rejected instead of stale pending buttons."""
        tool = str(payload.get("tool_name") or "")
        call_id = str(payload.get("call_id") or "")
        args = _as_dict(payload.get("tool_args"))
        preview = json.dumps(args, ensure_ascii=False)
        if len(preview) > 160:
            preview = preview[:160] + "…"
        # Check if this permission was already resolved (attach replay). Prefer
        # an exact call_id match, else fall back to tool_name FIFO (old buffers).
        state = "pending"
        reason = ""
        idx = next(
            (i for i, r in enumerate(self._resolved_perms)
             if call_id and str(r.get("call_id") or "") == call_id),
            None,
        )
        if idx is None:
            idx = next(
                (i for i, r in enumerate(self._resolved_perms)
                 if not str(r.get("call_id") or "") and r.get("tool_name") == tool),
                None,
            )
        if idx is not None:
            rec = self._resolved_perms.pop(idx)
            state = rec.get("state", "pending")
            # Carried over too, so a replayed card still says the ask EXPIRED
            # rather than reporting a refusal the user never made.
            reason = str(rec.get("reason") or "")
        # The ask belongs to its tool's round — share that group id so the
        # auth card renders inside the same nested accordion.
        pend = self._pending.get(call_id)
        group = pend[2] if pend else (self._group_seq or 1)
        meta = {
            "kind": "authorization",
            "state": state,
            "request_id": str(payload.get("request_id") or ""),
            "call_id": call_id,
            "session_id": self._session_id,
            "tool_name": tool,
            "arguments": args,
            "desc": f"{tool} {preview}".strip(),
            "group": group,
            "source": _tool_source(tool),
        }
        if reason:
            meta["reason"] = reason
        return [ChatChunk(type="step", meta=_inline_auth_meta(meta, tool, args))]

    def _permission_resolved_step(self, payload: dict) -> list[ChatChunk]:
        """Update the original approval card before the tool result arrives."""
        tool = str(payload.get("tool_name") or "")
        call_id = str(payload.get("call_id") or "")
        args = _as_dict(payload.get("tool_args"))
        preview = json.dumps(args, ensure_ascii=False)
        if len(preview) > 160:
            preview = preview[:160] + "…"
        pend = self._pending.get(call_id)
        group = pend[2] if pend else (self._group_seq or 1)
        meta = {
            "kind": "authorization",
            "state": str(payload.get("state") or "rejected"),
            "call_id": call_id,
            "session_id": self._session_id,
            "tool_name": tool,
            "arguments": args,
            "desc": f"{tool} {preview}".strip(),
            "group": group,
            "source": _tool_source(tool),
        }
        if meta["state"] == "approved":
            meta["request_id"] = str(payload.get("request_id") or "")
        reason = str(payload.get("reason") or "")
        if reason:
            meta["reason"] = reason
        return [ChatChunk(type="step", meta=_inline_auth_meta(meta, tool, args))]

    def _question_step(self, payload: dict) -> list[ChatChunk]:
        """Map a question and its state to a question card."""
        call_id = str(payload.get("call_id") or "")
        questions = payload.get("questions")
        questions = questions if isinstance(questions, list) else []
        state = "pending"
        answers: list = []
        idx = next(
            (i for i, r in enumerate(self._resolved_questions)
             if call_id and str(r.get("call_id") or "") == call_id),
            None,
        )
        if idx is not None:
            record = self._resolved_questions.pop(idx)
            state = str(record.get("status") or "pending")
            raw = record.get("answers")
            answers = raw if isinstance(raw, list) else []
        pend = self._pending.get(call_id)
        group = pend[2] if pend else (self._group_seq or 1)
        meta = {
            "kind": "question",
            "state": state,
            # Present only while the ask is live; its absence is what tells the
            # frontend to render an outcome rather than inputs.
            "request_id": str(payload.get("request_id") or "") if state == "pending" else "",
            "call_id": call_id,
            "session_id": self._session_id,
            "questions": questions,
            "answers": answers,
            "group": group,
        }
        return [ChatChunk(type="step", meta=meta)]

    def _question_resolved_step(self, payload: dict) -> list[ChatChunk]:
        """Synchronize outcomes so clients close stale inputs."""
        raw = payload.get("answers")
        return [ChatChunk(type="step", meta={
            "kind": "question",
            "state": str(payload.get("status") or "cancelled"),
            "call_id": str(payload.get("call_id") or ""),
            "session_id": self._session_id,
            "answers": raw if isinstance(raw, list) else [],
        })]

    def flush(self) -> list[ChatChunk]:
        """Close an open thought block and emit any pending (interrupted) tool calls
        when a turn ends before their tool_call_completed arrived."""
        chunks = self._close_thought(time.monotonic())
        # Emit deferred tool calls that never completed (turn was interrupted).
        for call_id, (name, args, group) in list(self._pending.items()):
            meta = _tool_step_meta(name, args)
            if meta is None:
                continue
            meta["status"] = "error"
            meta["error"] = "[Interrupted: tool execution was cancelled]"
            meta["group"] = group
            # Same call_id as the live "running" card so the frontend flips that
            # card to the interrupted state in place (no duplicate).
            meta["call_id"] = call_id
            chunks.append(ChatChunk(type="step", meta=meta))
        self._pending.clear()
        return chunks

    def _open_thought(self, start: float) -> None:
        """Begin a reasoning block: new id, new clock."""
        self._reason_seq += 1
        self._reason_block = self._reason_seq
        self._reason_start = start
        self._reason_synced = None

    def _thought_meta(self, now: float) -> dict:
        """Which block this delta belongs to, plus (≤ once a second) its age, so
        a client that joins or reloads mid-block keeps counting from the server's
        clock instead of from zero — same trick as `_turn_frame`, one level down."""
        meta: dict = {"block": self._reason_block}
        start = self._reason_start
        if start is not None and (self._reason_synced is None
                                  or now - self._reason_synced >= 1.0):
            self._reason_synced = now
            meta["elapsed_ms"] = max(0, int((now - start) * 1000))
        return meta

    def _close_thought(self, end: float) -> list[ChatChunk]:
        """Emit a zero-width `thought` frame carrying the block's elapsed time,
        which finalizes it on the frontend. No-op when no reasoning is in flight,
        so it is safe to call ahead of every non-reasoning frame."""
        start, self._reason_start = self._reason_start, None
        block, self._reason_block = self._reason_block, None
        self._reason_synced = None
        if start is None:
            return []
        elapsed = max(0.0, end - start)
        return [ChatChunk(type="thought", content="", meta={
            "block": block,
            "duration": round(elapsed),
            "elapsed_ms": int(elapsed * 1000),
        })]

    def _tasks(self, entries: list) -> list[ChatChunk]:
        # Re-send the whole plan on every update, one `task` chunk per row with
        # index-stable ids. The frontend folds one burst into a frozen plan
        # SNAPSHOT block appended at that point in the stream; a repeated id
        # signals the next burst, so the stable ids delimit snapshots.
        out: list[ChatChunk] = []
        for i, entry in enumerate(entries):
            entry = entry if isinstance(entry, dict) else {"content": str(entry)}
            out.append(ChatChunk(type="task", meta={
                "id": str(i),
                "label": entry.get("content", ""),
                "status": _PLAN_STATUS.get(entry.get("status", "pending"), "pending"),
            }))
        return out


def _seal_errored_turn(rt, session_id: str, prompt: str,
                       message: str = '', *, controller=None, attachments=None,
                       turn_identity=None) -> None:
    """Make a failed turn survive a reload.

    A turn can raise before the SDK has written anything — credential
    resolution and agent construction both happen ahead of the round loop. The
    log then holds only its metadata header, so ``GET /messages`` returns an
    empty conversation and the client's ``refreshMessages()`` (fired by the
    ``done`` frame) replaces the live view — user bubble and error card included
    — with nothing. The message looks like it was never sent.

    So: record the user turn ourselves when the log has no trace of it, then
    close the round with an ``errored`` assistant row. ``errored`` rather than
    ``interrupted`` because UIs badge the latter as a user-initiated Stop.
    """
    log = controller.log if controller is not None else getattr(getattr(rt, "agent", None), "session_log", None)
    # A live agent persists its own turns: it consumed the prompt (writing the
    # user row) and its exception handler seals the round. When it exists, a
    # closed tail means "already sealed by the SDK" — re-appending the prompt
    # here would duplicate the whole turn (user row, seal, and error record).
    sdk_owns_turn = log is not None
    if log is None:
        # The most important case has no agent at all: credential resolution and
        # agent construction run before the runtime exposes one, so `rt.agent`
        # is unset for exactly the failures that most need recording. Reach the
        # log the way replay does instead.
        try:
            found = find_session(session_id)
            if not found:
                return
            _project, session, sm = found
            log = sm.get_session_log(session)
        except Exception:
            logger.debug("seal errored turn: no session log", exc_info=True)
            return
    try:
        identity = {}
        segment = {}
        if controller is not None:
            snapshot = turn_identity if turn_identity is not None else {
                'input_id': controller.active_input, 'turn_id': controller.active_turn,
                'segment_id': controller.segment_id,
            }
            identity = {key: snapshot.get(key) for key in ('input_id', 'turn_id')
                        if snapshot.get(key) is not None}
            if not identity.get('turn_id'):
                return  # Never infer a completed task from an unrelated user row.
            if snapshot.get('segment_id') is not None:
                segment = {'segment_id': snapshot['segment_id'],
                           'message_id': snapshot['segment_id']}
        current_turn = (controller is not None
                        and controller.active_turn == identity['turn_id'])
        if (current_turn and controller.active_input == identity.get('input_id')
                and controller.active_input
                and controller.inputs[controller.active_input]['state'] == 'pending'):
            if controller.inputs[controller.active_input]['prepared'].get('command'):
                controller.deliver_command(controller.active_input)
            else:
                controller.append_message({'role': 'user', 'content': prompt, 'attachments': attachments})
        msgs = log.get_all_messages()
        # Only a pre-agent failure can leave the turn entirely unpersisted; for
        # it, a closed tail (assistant, or an empty log) proves the prompt never
        # reached the log, so write it — else refresh blanks the failed send.
        if prompt and not sdk_owns_turn and (not msgs
                                             or msgs[-1].get("role")
                                             == "assistant"):
            log.append({"role": "user", "content": prompt})
            msgs = log.get_all_messages()
        turn_msgs = ([m for m in msgs if m.get('turn_id') == identity['turn_id']]
                     if controller is not None else msgs)
        if turn_msgs and turn_msgs[-1].get("role") in ("user", "tool"):
            # A completed turn must not inherit cleared or newer controller IDs.
            append = controller.append_message if current_turn else log.append
            append({
                "role": "assistant",
                "content": _INTERRUPTED_PLACEHOLDER,
                "content_placeholder": True,
                "errored": True,
                **identity,
                **segment,
            })
        if message and hasattr(log, "get_errors"):
            if controller is not None:
                starts = [r for r in log.records()
                          if r.get('_type') == 'input_event'
                          and r.get('task', {}).get('state') == 'started']
                turn_start = next((r['seq'] for r in reversed(starts)
                                   if r['task']['turn_id'] == identity['turn_id']), None)
                next_start = next((r['seq'] for r in starts
                                   if turn_start is not None and r['seq'] > turn_start), float('inf'))
                recorded = any(
                    (identity.get('input_id') is not None
                     and e.get('input_id') == identity['input_id'])
                    or e.get('turn_id') == identity['turn_id']
                    # Untagged SDK errors still belong to their execution after task completion.
                    or (not e.get('input_id') and not e.get('turn_id')
                        and turn_start is not None
                        and turn_start < e.get('seq', -1) < next_start)
                    for e in log.get_errors())
            else:
                last_user = max(
                    (m.get("seq", -1) for m in log.get_all_messages()
                     if m.get("role") == "user"), default=-1)
                recorded = any(e.get('seq', -1) > last_user for e in log.get_errors())
            if not recorded:
                log.record_error({
                    "message": message,
                    "error_type": message.split(":", 1)[0],
                    "recoverable": False,
                    **identity,
                })
    except Exception:
        logger.debug("seal errored turn skipped", exc_info=True)


def _seal_interrupted_turn(rt) -> None:
    """Fallback seal: close the log if an aborted turn somehow left it open.

    The SDK now faithfully persists an interrupted round itself (run_loop's
    cancellation handler seals partial content + synthesized tool results, all
    flagged ``interrupted``), so normally the log already ends on an assistant
    row when this runs. This guard only fires when that persistence could not
    run (cancel before the round started, an older SDK, or a persist failure):
    a dangling ``user``/``tool`` tail would make the rebuilt agent re-answer the
    cancelled turn instead of the user's next message. The placeholder matches
    the SDK's neutral marker — UIs render the ``interrupted`` flag, never the
    literal content.
    """
    agent = getattr(rt, "agent", None)
    log = getattr(agent, "session_log", None)
    if log is None:
        return
    try:
        msgs = log.get_all_messages()
        if msgs and msgs[-1].get("role") in ("user", "tool"):
            log.append({
                "role": "assistant",
                "content": _INTERRUPTED_PLACEHOLDER,
                # Structured marker (mirrors the SDK seal): the content is
                # synthetic filler, so replay renders the interrupted badge and
                # hides the literal — no string-matching needed downstream.
                "content_placeholder": True,
                "interrupted": True,
            })
    except Exception:
        logger.debug("seal interrupted turn skipped", exc_info=True)
    # A cancelled turn never reaches loop_end, so nothing would record its
    # wall-clock duration — on replay the "processing Ns" header had no number
    # to show and fell back to 0s (history carries no turn origin). Record the
    # boundary here with the elapsed time up to the stop, so a reloaded page
    # shows the same duration the live view froze at.
    session_id = getattr(getattr(rt, "session", None), "id", "")
    _persist_loop_end_from_log(rt, session_id)


async def _drain_abandoned_turn(rt, pos: int, session_id: str) -> None:
    """The client left mid-turn WITHOUT an explicit stop (navigated to another
    conversation). Keep this turn running in the background rather than cancel
    it: the SDK driver keeps generating and persists each round to the
    SessionLog, and the sink buffers the turn's events so a viewer can
    re-attach later. This task just waits (from the leaver's cursor) for the
    turn boundary, then releases the lock.

    This is deliberately not a cancel. Leaving a conversation — by navigation,
    refresh, or even closing the browser — must let it finish (sessions run
    concurrently on their own runtimes). The ONLY early stop is the explicit
    POST /api/chat/interrupt. A *next* message to THIS session correctly waits
    on the turn lock.
    """
    turn = rt.sink._events
    try:
        while True:
            payload, pos = await rt.sink.next_event(pos)
            if payload.get("type") in (TURN_END, DRIVER_DONE, DRIVER_ERROR):
                break
        # Nothing on screen will ever announce this answer: the spinner vanishes
        # with the turn and the row goes back to looking untouched, so the user
        # has no way to learn it is ready. Flag it for the sidebar dot until the
        # session is opened. DRIVER_ERROR counts as well — a turn that died
        # unattended is precisely what must not be swallowed silently.
        #
        # This is the ONLY turn-end path that flags: the live stream reaching
        # TURN_END means someone watched it, and the explicit-stop path
        # (_seal_interrupted_turn) means the user ended it themselves. Hence the
        # flag lives here rather than inside _persist_loop_end_from_log, which
        # both of those share. `watchers` catches the remaining case — the user
        # left, then re-attached (POST /api/chat/attach) and saw it finish.
        #
        # FIRST, before the loop-end persist below: the flag has to be in place
        # by the time the session stops counting as running, because the frontend
        # only refreshes its lists when the running set CHANGES. A presence poll
        # landing after `is_running` went false but before this write would paint
        # the row idle-and-read, and the next poll — seeing no change — would not
        # revalidate, so the dot would never appear at all. `is_running` also
        # tracks the driver task, which can finish a beat before this coroutine
        # is scheduled, so the window is real; this keeps it to one write.
        if (session_id and rt.watchers <= 0
                and getattr(rt, 'explicit_stop_turn', None) is not turn):
            sidecar.merge("sessions", session_id, {"unread": True})
        # No live viewer will write the loop_end marker for this turn, so do it
        # here: duration from the shared runtime turn origin, changed files
        # derived from the session log (scoped to this turn).
        _persist_loop_end_from_log(rt, session_id)
    except Exception:  # never let background cleanup crash
        logger.debug("drain abandoned turn ended", exc_info=True)
    finally:
        if rt.turn_lock.locked():
            rt.turn_lock.release()


def _ws_root(rt) -> str | None:
    """The runtime's workspace root (``project.path`` — where file-tool
    relative paths resolve). None when unavailable."""
    try:
        p = str(getattr(getattr(rt, "project", None), "path", "") or "")
        return os.path.normpath(p) if p else None
    except Exception:
        return None


def _plan_md_path(rt, rendered_target: str | None = None) -> str | None:
    """Absolute path of THE session plan markdown — the pointer the plan chip
    labels itself with, kept consistent with the plan ``GET /sessions/{id}/plan``
    actually serves.

    Prefer the CANONICAL configured ``plan_md_filename``: with ``auto_render_md``
    on (the default), ``todo_write`` re-renders this file on EVERY plan change,
    so it always mirrors the live ``plan.json`` the chip's popover reads (webui
    points it at ``<session_dir>/plan.md``; an absolute value wins the join, so
    an unusual configured location is honored too). A ``todo_render_md`` is an
    explicit, optional export the model may aim anywhere under any name — it is
    a copy, NOT necessarily the canonical plan — so its target is only a
    fallback here, used when the configured path can't be resolved (e.g.
    ``auto_render_md`` disabled with no config). None when nothing resolves.

    (The filtering set ``sessions.plan_paths_in_rows`` still collects ALL plan
    locations — including every render target — so custom-named renders stay
    out of the file ledgers regardless of this pointer choice.)"""
    try:
        cfg = getattr(rt.agent, "config", None)
        tool_cfg = getattr(getattr(cfg, "tools", None), "todo_list", None)
        raw = str(getattr(tool_cfg, "plan_md_filename", "") or "plan.md")
        base = str(getattr(cfg, "output_dir", "") or "")
        if base or os.path.isabs(raw):
            return os.path.join(base, raw)
    except Exception:
        pass
    # Fallback: an explicit render target, when the canonical path is unresolvable.
    if rendered_target:
        try:
            ws = _ws_root(rt)
            if ws or os.path.isabs(rendered_target):
                return os.path.normpath(os.path.join(ws or "", rendered_target))
        except Exception:
            pass
    return None


def _persist_loop_end_from_log(rt, session_id: str) -> None:
    """Record the loop_end marker for a turn that finished in the background
    (no live observer). changed_files is derived from the current turn's rows
    in the SessionLog; duration from the runtime turn origin."""
    try:
        log = getattr(rt.agent, "session_log", None)
        if log is None or not hasattr(log, "record_loop_end"):
            return
        from app.backends.ms_agent.sessions import (
            changed_files_in_rows,
            latest_rendered_plan_md,
            plan_paths_in_rows,
        )

        rows = log.get_all_messages()
        # Scope to the last turn: assistant rows after the final user row.
        last_user = max(
            (i for i, r in enumerate(rows) if r.get("role") == "user"),
            default=-1,
        )
        # Idempotency: an explicit Stop drives BOTH the interrupt seal AND the
        # aborted-SSE drain, and each lands here. Write at most one loop_end per
        # turn — skip if this turn already has one (a loop_end whose seq is past
        # the last user row). get_loop_ends() re-reads from disk, so it sees the
        # other path's just-written marker; this fn is synchronous (no await) so
        # the check-then-write can't interleave with the other task.
        last_user_seq = rows[last_user].get("seq", -1) if last_user >= 0 else -1
        if hasattr(log, "get_loop_ends") and any(
            le.get("seq", -1) > last_user_seq for le in log.get_loop_ends()
        ):
            return
        turn_rows = rows[last_user + 1:]
        ws = _ws_root(rt)
        # Filter out-of-workspace writes + plan files (identified by the todo
        # tool's own reports, so any configured plan filename is caught).
        changed = changed_files_in_rows(turn_rows, ws) if ws else \
            changed_files_in_rows(turn_rows)
        origin = getattr(rt, "turn_started_at", None)
        duration_ms = int((time.monotonic() - origin) * 1000) if origin else 0
        payload = {"duration_ms": duration_ms, "changed_files": changed}
        if "plan.md" in changed:
            # Canonical plan.md (todo_write's); the latest render is a fallback.
            rendered = latest_rendered_plan_md(turn_rows, ws) if ws else None
            pf = _plan_md_path(rt, rendered)
            if pf:
                payload["plan_file"] = pf
        log.record_loop_end(payload)
    except Exception:
        logger.debug("loop_end (drain) record skipped", exc_info=True)


# Upper bound on waiting for a session's turn lock. A healthy turn releases it
# in seconds; only a turn wedged on a dead endpoint holds it this long (the LLM
# client itself times out around 300s). On timeout we drop the wedged runtime
# and rebuild, so a stuck turn can't make later requests hang forever.
_LOCK_ACQUIRE_TIMEOUT = 330.0


async def _acquire_live_runtime(project, session):
    """Acquire a runtime turn lock, rebuilding if the driver died while waiting
    or the lock stayed wedged past _LOCK_ACQUIRE_TIMEOUT."""
    while True:
        rt = await registry.get(project, session)
        try:
            await asyncio.wait_for(rt.turn_lock.acquire(), timeout=_LOCK_ACQUIRE_TIMEOUT)
        except RuntimeRetired:
            continue
        except asyncio.TimeoutError:
            await registry.close(session.id, expected_runtime=rt)
            continue
        # Re-validate AFTER the wait: this request may have queued behind a turn
        # that was still running when a config change (or a memory rebuild)
        # superseded the runtime. `registry.get` cannot rebuild a busy runtime,
        # so a request that got here before the turn ended would otherwise run
        # on the stale agent — with the old config, or with a memory instance
        # that has since been retired.
        mapped = registry.peek_exact(session.id)
        replaced = mapped is not rt
        flagged = bool(getattr(rt, "needs_rebuild", False))
        if not rt.run_task.done() and not flagged and not replaced:
            return rt
        try:
            if not replaced:
                await registry.close(session.id, expected_runtime=rt)
        finally:
            rt.turn_lock.release()


def _catalog_for(rt):
    """The runtime agent's SkillCatalog — the driver's own once prepare_skills
    ran, else one built from the resolved config (timing-independent: a
    freshly-built runtime hasn't reached prepare_skills yet)."""
    agent = getattr(rt, "agent", None)
    if agent is None:
        return None
    catalog = getattr(agent, "_skill_catalog", None)
    if catalog is not None:
        return catalog
    from ms_agent.skill.catalog import SkillCatalog

    skills_config = getattr(getattr(agent, "config", None), "skills", None)
    if not skills_config:
        return None
    catalog = SkillCatalog(config=skills_config)
    catalog.load_from_config(skills_config)
    return catalog


def _sync_runtime_skills(rt, project) -> None:
    """Turn-boundary skill sync for a live session runtime.

    A long-lived agent's catalog is built once at prepare_skills; skills.json
    edits and live-tree drops made after that (UI toggles, newly added or
    deleted skills) would otherwise stay invisible until the runtime is
    rebuilt. Called with the turn lock held (driver idle between turns):
    re-merge the managed skill layer into the agent's config (replayable —
    managed entries are origin-tagged and replaced wholesale) and resync the
    catalog in place. The version bump makes the SDK's per-round
    maybe_refresh_system_prompt() rebuild the system prompt only when the
    skill surface actually changed. Best-effort: on failure the turn runs
    with the previous catalog.
    """
    agent = getattr(rt, "agent", None)
    skill_runtime = getattr(agent, "_skill_runtime", None) if agent else None
    if skill_runtime is None:
        return  # driver not through prepare_skills yet — it reads fresh config
    from ms_agent.tui.managed_config import merge_skills_into_config

    try:
        merge_skills_into_config(agent.config, home(), project.path)
    except Exception:
        logger.debug("turn-boundary skill config merge failed", exc_info=True)
        return
    try:
        from app.backends.ms_agent.skill_index import skill_index

        snapshot = skill_index.runtime_snapshot(
            project.id,
            project.path,
            agent.config.skills,
        )
        previous = getattr(agent, "_webui_skill_sync_token", None)
        force = not snapshot.trusted or previous != snapshot.token
        skill_runtime.sync_with_config(agent.config.skills, force=force)
        agent._webui_skill_sync_token = snapshot.token
    except Exception:
        # The tracker/index is an optimization, never a correctness
        # dependency.  Any unexpected failure restores the pre-optimization
        # full reconciliation for this turn.
        logger.warning(
            "tracked skill sync failed; using legacy full reconciliation",
            exc_info=True,
        )
        try:
            skill_runtime.sync_with_config(agent.config.skills)
        except Exception:
            logger.debug("turn-boundary skill sync failed", exc_info=True)


def _strip_skill_token(text: str, skill) -> str:
    """Remove the first whitespace-delimited ``/<id>``/``/<name>`` token for
    the invoked skill, so the rest of the message becomes the arguments."""
    import re

    for candidate in (getattr(skill, "skill_id", ""), getattr(skill, "name", "")):
        if not candidate:
            continue
        pattern = re.compile(
            r"(?:(?<=\s)|^)/" + re.escape(candidate) + r"(?=\s|$)",
            re.IGNORECASE,
        )
        stripped, n = pattern.subn(" ", text, count=1)
        if n:
            # Mend the seam only (collapse doubled spaces/tabs); newlines and
            # the rest of the message stay untouched.
            return re.sub(r"[ \t]{2,}", " ", stripped).strip()
    return text.strip()


def _expand_skill_request(rt, prompt: str,
                          skill_ids: list[str]) -> tuple[str, str, dict | None] | None:
    """Two-tier slash-skill expansion (Route A runs no command router, so it
    happens here before enqueuing).

    Tier 1 — structured: the composer sent the picked ``skills`` ids; expand
    the first one with args = the prompt minus its ``/token`` (position-free,
    parse-free). Tier 2 — free text: scan for the first whitespace-delimited
    ``/token`` anywhere in the prompt that matches a catalog skill (covers
    hand-typed and API input; unknown ``/x`` falls through as plain text).

    Returns ``(kind, content, marker)`` where kind ∈ {"submit", "message"} and
    ``marker`` is the display-only skill-invocation record (submit only), or
    None when nothing expanded. Never raises.
    """
    from ms_agent.command.skill_bridge import (
        expand_skill,
        expand_slash_text,
        find_skill,
    )
    from ms_agent.command.types import CommandResultType

    try:
        catalog = _catalog_for(rt)
        if catalog is None:
            return None
        result = None
        invoked = None
        for sid in skill_ids:  # tier 1: first resolvable picked skill wins
            skill = find_skill(catalog, sid)
            if skill is None:
                continue
            invoked = skill
            result = expand_skill(
                catalog, sid, _strip_skill_token(prompt, skill))
            break
        if result is None:
            result = expand_slash_text(catalog, prompt)  # tier 2
            if result is not None:
                # Recover which skill matched (first known token) for the marker.
                import re as _re

                for m in _re.finditer(r"(?:(?<=\s)|^)/([\w.-]+)(?=\s|$)", prompt):
                    skill = find_skill(catalog, m.group(1))
                    if skill is not None:
                        invoked = skill
                        break
    except Exception:  # a broken skill must never break the chat
        logger.debug("skill expand failed; sending text verbatim", exc_info=True)
        return None
    if result is None:
        return None
    if result.type == CommandResultType.SUBMIT_PROMPT:
        # A composer skill pick with no typed text leaves prompt empty; fall
        # back to the slash form so history replay shows a readable bubble.
        shown = prompt or (
            f"/{invoked.skill_id}" if getattr(invoked, "skill_id", "") else prompt
        )
        marker = {
            "original_text": shown,
            "skill_ids": [getattr(invoked, "skill_id", "")] if invoked else [],
        }
        return ("submit", result.content or prompt, marker)
    if result.type == CommandResultType.MESSAGE:
        return ("message", result.content or "", None)
    return None  # MUTATE_STATE / QUIT are not modeled over the SSE turn (v1)


async def _apply_title(project, session_id: str, text: str) -> dict | None:
    """Persist a best-effort title without overwriting a concurrent rename."""
    manager = sm_for(project)
    before = await asyncio.to_thread(manager.get, session_id)
    if before is None or not (_is_default_name(before.name) or _is_cheap_title(before.name, text)):
        return None
    res = await titler.generate_title_and_category(text)
    if not res:
        return None
    title, category = res
    try:
        saved = await asyncio.to_thread(manager.update_if, session_id,
                                        expected={"name": before.name, "updated_at": before.updated_at}, name=title)
        if saved is None or saved.name != title:
            return None
    except Exception:  # naming is best-effort; keep the fallback title
        logger.debug("title update failed", exc_info=True)
        return None
    try:
        sidecar.merge("sessions", session_id, {"category": category})
    except Exception:
        logger.debug("category persist failed", exc_info=True)
    return {"title": title, "category": category}


async def _start_turn(project, session, user_msg, prompt: str,
                      attachments: list[dict] | None, prepared=None):
    """Acquire the turn lock, then get this turn onto the runtime's queue.

    Lives outside the stream so it can run under `asyncio.shield`. On a cold
    session this phase takes SECONDS (resolve MCP, build the agent, plus any
    wait on a previous turn's lock), and a client leaving inside that window
    used to take the turn with it: the cancel killed the generator before the
    enqueue, so the user's own message never reached the queue — nothing ran,
    nothing persisted, and no `done` ever arrived to clear the row's spinner.
    Everything here is either idempotent bookkeeping or the enqueue itself, so
    running it to completion for a client that has already gone is safe; the
    turn simply becomes an unwatched one, which the drain already handles.

    Skills are synced and slash invocations expanded with the lock already held:
    the driver is idle between turns, so the in-place catalog resync cannot race
    a running generation, and the expansion sees mid-session skill changes (this
    pre-sync ordering is why a newly added skill is invocable in the same
    session).

    Returns `(rt, enqueued, intro, sent)`. `enqueued` False means no turn was
    started and the lock is already back — `intro` then carries a non-turn reply
    for the caller to stream in its place. `sent` is the prompt AS ENQUEUED
    (slash expansion rewrites it here), which the caller
    needs to seal a failed turn: the typed text would persist the wrong user row.
    """
    rt = None
    marker: dict | None = None
    started = False
    from ms_agent.config.skills_manager import SkillsConfigManager
    from ms_agent.skill.management.io import complete_io
    from ms_agent.skill.management.usage import (
        SkillUseLease, close_skill_lease)
    from app.backends.ms_agent.common import home

    manager = SkillsConfigManager(home())
    lease = SkillUseLease(manager=manager, project_path=project.path)
    try:
        await complete_io(lease.__enter__)
    except BaseException:
        close_skill_lease(lease)
        raise
    # Declare the turn running from HERE rather than from the enqueue. Acquiring
    # the runtime below takes seconds on a cold session and only ends by taking
    # `turn_lock`, so that whole stretch used to read as idle to presence,
    # `session.running` and attach — a client that navigated away and back
    # inside it rejoined nothing and rendered the session as finished. See
    # RuntimeRegistry.mark_starting.
    registry.mark_starting(session.id, project.id)
    try:
        rt = await _acquire_live_runtime(project, session)
        # The host lock outlives SSE disconnects and owns the accepted turn.
        # Tests may supply a plain Lock; production runtimes use SkillTurnLock.
        if hasattr(rt.turn_lock, "skill_lease"):
            rt.turn_lock.skill_lease = lease
        # The lock is ours, so the previous turn's question is history now and
        # this turn's is not known until the enqueue below. Anything reading
        # `turn_user` in between must see nothing rather than the last turn's.
        rt.turn_user = None
        if prepared is not None:
            attachments = prepared.get('attachments')
        # Admission may precede execution by many turns or a process restart.
        # Expand the original request against the current catalog under the
        # turn lease, never the skill body frozen in prepared['prompt'].
        _sync_runtime_skills(rt, project)
        user_typed = prompt  # pre-expansion text, for the display marker

        # Slash-skill invocation, two tiers (Route A doesn't route commands,
        # so it happens here): the composer's structured `skills` ids first,
        # else a scan for a whitespace-delimited /token anywhere in the text.
        # Any invocation — with or without args — runs the enriched skill
        # prompt as the turn (a bare /skill submits the skill body so the
        # model reads it and acts); a display-only marker keeps the user's
        # ORIGINAL text for history replay. The "message" branch below stays
        # as a fallback for other CommandResult kinds.
        typed_text, skill_ids = _content_parts(user_msg)
        if skill_ids or "/" in prompt:
            expanded = _expand_skill_request(rt, prompt, skill_ids)
            if expanded is not None:
                kind, content, marker = expanded
                if kind == "message":
                    return rt, False, content, ""
                prompt = content  # "submit": run the enriched skill prompt as the turn

        # The SDK appends internal notices at delivery. Preserve the original
        # bubble even for ordinary text; managed inputs already persist their
        # display marker through SessionInputController.
        if marker is None:
            marker = {"original_text": user_typed, "skill_ids": []}
        file_references = [f.path for f in user_msg.files if f.reference]
        if file_references:
            marker['file_references'] = file_references

        if isinstance(getattr(user_msg, "content", None), list):
            # Persist the configuration-style segments AS SENT (skill id +
            # display name + text) so history replays exactly what the user
            # saw in the composer (pills with readable names, not raw ids).
            marker["segments"] = [s.model_dump() for s in user_msg.content]
        rt.sink.new_turn()  # this turn owns the event buffer from here
        await rt.enqueue(prompt, marker=marker if prepared is None else None,
                         attachments=attachments)
        # The persisted marker includes paths for history reconstruction.
        # Live viewers need the same clean text as the reconstructed bubble.
        rt.turn_user = {
            "content": typed_text if user_msg.files else marker["original_text"],
            "segments": marker.get("segments"),
        }
        # Turn wall-clock origin on the runtime, so whoever observes the turn's
        # end (the live stream OR the background drain) records the same
        # loop_end duration regardless of when the client left.
        rt.turn_started_at = prepared['started_at'] if prepared is not None else time.monotonic()
        # Wall-clock twin of the origin, for comparisons against file mtimes
        # (e.g. "was plan.json written during THIS turn" in sessions.read_plan).
        rt.turn_started_wall = time.time()
        started = True
        return rt, True, "", prompt
    finally:
        # Running-state goes back to `turn_lock`, which a started turn is already
        # holding — seamless for anything polling it. A turn that never started
        # leaves nothing behind, which is what readers should see.
        registry.clear_starting(session.id)
        if not started or not hasattr(getattr(rt, "turn_lock", None), "skill_lease"):
            close_skill_lease(lease)
        # The lock is handed to whoever will see the turn end (the live stream's
        # finally, or the drain). Released here only when no turn was started:
        # an intro-only reply, or a failure anywhere above.
        if not started and rt is not None and rt.turn_lock.locked():
            rt.turn_lock.release()


async def _adopt_unwatched_turn(prep: "asyncio.Future", session_id: str) -> None:
    """The client left while a shielded `_start_turn` was still in flight.

    Wait for it to land, then put the turn through the same background drain a
    mid-turn leave goes through. Without this the turn would run to completion
    with nobody at the turn boundary: the lock would stay held (blocking the
    session's next message until the idle sweeper) and the row would never get
    its unread dot.
    """
    try:
        rt, enqueued, _, _ = await prep
    except Exception:
        logger.debug("shielded turn start failed after client left", exc_info=True)
        return
    if enqueued:
        # Cursor 0: `sink.new_turn()` reset the buffer immediately before the
        # enqueue, so this turn's events start there — and no live stream read
        # any of them, so none can be skipped.
        await _drain_abandoned_turn(rt, 0, session_id)


async def stream(req: ChatRequest) -> AsyncIterator[dict]:
    """Legacy one-turn SSE, backed by the same durable input controller."""
    from app.backends.ms_agent.conversations import get, submit
    from fastapi import HTTPException
    from ms_agent.config.secrets import SecretError
    try:
        receipt = await submit(req)
    except (SecretError, HTTPException) as exc:
        message = exc.detail if isinstance(exc, HTTPException) else str(exc)
        yield _delta(ChatChunk(type="error", meta={"message": message, "recoverable": True}))
        yield _delta(ChatChunk(type="done"))
        return
    conversation = get(receipt['session_id'])
    input_id = receipt['input']['input_id']
    yield _delta(ChatChunk(type='session', meta={
        'session_id': receipt['session_id'], 'project_id': receipt['project_id']}))
    previous = receipt['input']
    if (previous['state'] == 'cancelled' or (
            previous['state'] == 'delivered'
            and previous.get('turn_id') != conversation.turn_id)):
        yield _delta(ChatChunk(type='done', meta={
            'session_id': receipt['session_id'], 'already_delivered': True}))
        return
    target = None
    cursor = None if previous['state'] == 'delivered' else receipt['cursor']
    async with aclosing(conversation.subscribe(cursor)) as subscription:
        async for event in subscription:
            payload = json.loads(event['data'])
            if payload['type'] == 'snapshot':
                chunks = payload['frames']
            elif payload['type'] == 'chunk':
                chunks = [payload['chunk']]
            elif payload['type'] == 'failure':
                yield _delta(ChatChunk(type='error', meta={'message': payload['message']}))
                yield _delta(ChatChunk(type='done', meta={'session_id': receipt['session_id']}))
                return
            else:
                chunks = []
            for chunk in chunks:
                if chunk['type'] == 'input' and chunk['meta']['input_id'] == input_id:
                    target = chunk['meta']['turn_id']
                if target:
                    yield {'data': json.dumps(chunk, separators=(',', ':'))}
                    if chunk['type'] == 'done':
                        return
            # A snapshot may replace expired input/done frames. Only use durable
            # completion there: older buffered events must still replay in order.
            current = conversation.controller.inputs[input_id]
            if current['state'] == 'cancelled' or (
                    payload['type'] == 'snapshot' and current['state'] == 'delivered'
                    and current.get('turn_id') != conversation.turn_id):
                yield _delta(ChatChunk(type='done', meta={
                    'session_id': receipt['session_id'],
                    'already_delivered': current['state'] == 'delivered'}))
                return


async def run_turn(req: ChatRequest, prepared=None) -> AsyncIterator[dict]:
    controller = prepared.get('_input_controller') if prepared is not None else None
    # Memory ingestion can fail after finish() clears the active execution identity.
    turn_identity = ({'input_id': controller.active_input, 'turn_id': controller.active_turn,
                      'segment_id': controller.segment_id} if controller is not None else None)
    from fastapi import HTTPException
    from ms_agent.config.secrets import SecretError
    try:
        project, session = await asyncio.to_thread(_resolve_or_create, req)
    except (SecretError, HTTPException) as exc:
        message = exc.detail if isinstance(exc, HTTPException) else str(exc)
        yield _delta(ChatChunk(type="error", meta={"message": message, "recoverable": True}))
        yield _delta(ChatChunk(type="done"))
        return
    session_id = session.id

    user_msg = req.message
    prompt, attachments = _compose_turn(user_msg)
    # A bare skill pick (pill only, no text) is a valid submission — the skill
    # expansion below submits the skill body as the turn. Only truly empty
    # input returns.
    typed_text, picked_skill_ids = _content_parts(user_msg)
    if not prompt and not picked_skill_ids:
        done = ChatChunk(
            type="done",
            meta={"session_id": session_id, "project_id": project.id},
        )
        yield {"data": done.model_dump_json()}
        return

    # Name a new session: set a cheap first-line title immediately (so the list
    # updates without waiting), then, for a brand-new session, kick off an
    # agent-generated title + topic category concurrently with the turn. The
    # result is folded into the terminal `done` frame so the frontend refreshes
    # the conversation lists with the summarized title and category icon.
    # A bare skill pick has no typed text — seed with the slash form so the
    # cheap title / titler don't fall back to the expanded wrapper text.
    first_text = (
        typed_text
        or (f"/{picked_skill_ids[0]}" if picked_skill_ids else user_msg.files[0].name)
    )
    # "Needs a real title" covers both the SDK default name AND a cheap
    # first-message slice (the project-page path pre-seeds title=text[:60] at
    # createSession, which otherwise permanently suppressed the LLM titler).
    needs_title = _is_default_name(session.name) or _is_cheap_title(
        session.name, first_text
    )
    autoname_session(project, session, first_text)
    title_task = (
        asyncio.create_task(_apply_title(project, session_id, first_text))
        if needs_title
        else None
    )

    # The session now exists on disk (created by _resolve_or_create, given a
    # cheap first-line title). Announce it immediately so the client refreshes
    # its conversation lists right away — without waiting for the whole turn or
    # the agent title. The `done` frame later carries the summarized title +
    # category for a second refresh and the URL redirect.
    yield _delta(ChatChunk(
        type="session",
        meta={"session_id": session_id, "project_id": project.id},
    ))

    async def failed_start(message):
        try:
            _seal_errored_turn(None, session_id, prompt, message=message,
                               controller=controller, attachments=attachments,
                               turn_identity=turn_identity)
            duration_ms = int((time.monotonic() - prepared.get('started_at', time.monotonic())) * 1000) if prepared is not None else 0
            if controller is not None:
                controller.log.record_loop_end({'duration_ms': duration_ms, 'changed_files': []})
                if not controller.inputs[controller.active_input].get('command_delivered'):
                    yield _delta(ChatChunk(type='input', meta={
                        'input_id': controller.active_input, 'turn_id': controller.active_turn,
                        'segment_id': controller.segment_id, 'message': user_msg.model_dump(mode='json')}))
            yield _delta(ChatChunk(type='error', meta={'message': message, 'recoverable': False}))
            title_meta = {}
            if title_task is not None:
                try:
                    title_meta = await title_task or {}
                except Exception:
                    logger.debug('title generation failed', exc_info=True)
            yield _delta(ChatChunk(type='done', meta={
                'session_id': session_id, 'project_id': project.id,
                'duration_ms': duration_ms, **title_meta}))
        finally:
            if title_task is not None and not title_task.done():
                title_task.cancel()
                await asyncio.gather(title_task, return_exceptions=True)

    if prepared is not None and prepared.get('initialization_error'):
        async for frame in failed_start(prepared['initialization_error']):
            yield frame
        return

    # Getting this turn onto the queue is shielded from the client's
    # connection — see `_start_turn`. "Leaving a conversation lets its turn
    # finish" is the contract `_drain_abandoned_turn` documents, but it used to
    # take effect only once the enqueue had landed; everything before that was
    # a hole where navigating away dropped the turn outright.
    prep = asyncio.ensure_future(
        _start_turn(project, session, user_msg, prompt, attachments, prepared)
    )
    try:
        # Managed conversations outlive viewers already. Their cancellation is
        # an explicit Stop/shutdown and must cancel startup as well.
        rt, enqueued, intro, sent = await (
            prep if prepared is not None else asyncio.shield(prep))
    except Exception as exc:
        message = exc.detail if isinstance(exc, HTTPException) else f'{type(exc).__name__}: {exc}'
        async for frame in failed_start(message):
            yield frame
        return
    except asyncio.CancelledError:
        # This stream dies here; the enqueue behind the shield does not. Hand
        # whatever it starts to the background drain — with no one left to reach
        # the turn boundary, nothing else would release the lock or flag the row.
        if prepared is None:
            asyncio.create_task(_adopt_unwatched_turn(prep, session_id))
        if title_task is not None:
            title_task.cancel()
            await asyncio.gather(title_task, return_exceptions=True)
        raise
    if not enqueued:
        # A command that only prints: no turn was started, lock already back.
        if intro:
            yield _delta(ChatChunk(type="text", content=intro))
        done = ChatChunk(
            type="done",
            meta={"session_id": session_id, "project_id": project.id},
        )
        yield {"data": done.model_dump_json()}
        return
    completed = False

    usage = None
    error_sent = False
    mapper = _TurnMapper(session_id, model_key=getattr(rt, "model_key", None))
    pos = 0
    # This turn = one tool-call loop. Track wall-clock + files written/edited so
    # the terminal `done` frame can carry a loop summary (frontend collapses the
    # intermediate steps into a "done · Ns" header listing what changed). The
    # history-replay counterpart is SessionMessage.changed_files.
    loop_start = time.monotonic()
    changed_live: list[str] = []
    changed_seen: set[str] = set()

    ws = _ws_root(rt)

    def _collect_changed(chunks: list) -> None:
        # Keep RAW write/edit paths (as the tool phrased them); classification
        # into workspace-relative deliverables happens at _changed_files() time,
        # once all of this turn's plan reports are known.
        for c in chunks:
            meta = getattr(c, "meta", None) or {}
            if (c.type == "step" and meta.get("kind") in ("file_write", "file_edit")
                    and meta.get('status') not in ('running', 'skipped', 'error')):
                p = str(meta.get("path") or "")
                if p and p not in changed_seen:
                    changed_seen.add(p)
                    changed_live.append(p)

    def _changed_files() -> list[str]:
        # Workspace deliverables written/edited this loop, plus the reserved
        # "plan.md" marker when the todo plan changed. A write is a deliverable
        # only if it resolves INSIDE the workspace and isn't a plan file — the
        # model may copy its plan into the session dir (via ``..``/absolute) or
        # render it under any name; those are plan/session state, surfaced by
        # the plan chip (content via GET /sessions/{id}/plan), not file cards.
        from app.backends.ms_agent.sessions import (
            _resolve_tool_path,
            _workspace_rel,
        )

        files: list[str] = []
        if ws:
            plan_abs = {
                _resolve_tool_path(ws, r) for r in mapper.plan_reports
            }
            for p in changed_live:
                ap = _resolve_tool_path(ws, p)
                if ap in plan_abs:
                    continue
                rel = _workspace_rel(ws, ap)
                if rel is not None:
                    files.append(rel)
        else:
            files = list(changed_live)
        if mapper.plan_touched and "plan.md" not in files:
            files.append("plan.md")
        return files

    def _loop_duration_ms() -> int:
        # Prefer the runtime turn origin (shared with the background drain), so
        # live and replay report the same duration; fall back to this stream's
        # observation start.
        origin = getattr(rt, "turn_started_at", None) or loop_start
        return int((time.monotonic() - origin) * 1000)

    def _loop_meta() -> dict:
        # One summary shape for both the `done` frame and the persisted
        # loop_end marker. When the turn touched the todo list, `plan_file`
        # carries the plan markdown's ABSOLUTE path (session dir under webui
        # config) so the frontend can key the plan chip without an
        # exists-in-workspace check ("plan.md" in changed_files is the marker,
        # plan_file the location; content via GET /sessions/{id}/plan).
        meta = {
            "changed_files": _changed_files(),
            "duration_ms": _loop_duration_ms(),
        }
        if mapper.plan_touched:
            # The canonical plan.md todo_write maintains (consistent with
            # GET /plan); the latest todo_render_md target is only a fallback.
            pf = _plan_md_path(rt, mapper.latest_plan_md_report)
            if pf:
                meta["plan_file"] = pf
        return meta

    def _persist_loop_end() -> None:
        # Durable loop boundary so history replay can reproduce the "done · Ns"
        # summary (duration is not derivable from message rows). Best-effort;
        # written once per turn by whoever observes its end.
        try:
            log = getattr(rt.agent, "session_log", None)
            if log is not None and hasattr(log, "record_loop_end"):
                log.record_loop_end(_loop_meta())
        except Exception:
            logger.debug("loop_end record skipped", exc_info=True)

    async def _title_meta() -> dict:
        """Await the concurrent titling task (if any) and return its meta for the
        `done` frame. Best-effort: an error/timeout just omits title+category."""
        if title_task is None:
            return {}
        try:
            res = await title_task
        except Exception:
            return {}
        return {"title": res["title"], "category": res["category"]} if res else {}

    rt.watchers += 1  # a live SSE consumer is streaming this turn
    try:
        # Turn age first: the client bases its "processing Ns" counter on the
        # server clock from frame one (and re-bases on the periodic re-send).
        yield _turn_frame(rt)
        last_turn_sync = time.monotonic()
        while True:
            payload, pos = await rt.sink.next_event(pos)
            t = payload.get("type")

            if t in (TURN_END, DRIVER_DONE):
                flushed = mapper.flush()
                _collect_changed(flushed)
                for chunk in flushed:
                    yield _delta(chunk)
                _persist_loop_end()  # durable loop boundary (before the done frame)
                from ms_agent.session.replay import fork_points
                log = getattr(getattr(rt, "agent", None), "session_log", None)
                records = log.records() if log is not None else []
                positions = fork_points(records)
                latest = next((r for r in reversed(records) if r.get("role")
                               and r.get("_source") != "compaction"), {})
                positions = [p for p in positions if p.assistant_seq == latest.get("seq")]
                fork_meta = ({"fork_after_seq": positions[-1].after_seq,
                              "log_seq": positions[-1].assistant_seq} if positions else {})
                completed = True
                done = ChatChunk(
                    type="done",
                    meta={
                        "session_id": session_id,
                        "project_id": project.id,
                        "usage": usage,
                        **_loop_meta(),
                        **fork_meta,
                        **(await _title_meta()),
                    },
                )
                yield {"data": done.model_dump_json()}
                return
            if t == DRIVER_ERROR:
                completed = True
                # Flush the mapper first: a turn that ENDS ON AN ERROR (rate
                # limit, insufficient balance, dropped upstream) may still have
                # reasoning / pending tool calls in flight. This emits the
                # close-thought frame (carrying elapsed duration) plus
                # interrupted-tool cards. A manual Stop is closed client-side, but
                # an error turn has no such path — without this flush the
                # frontend's "thinking Ns" counter never gets its terminating
                # duration and ticks forever after the turn has failed.
                flushed = mapper.flush()
                _collect_changed(flushed)
                for chunk in flushed:
                    yield _delta(chunk)
                if not error_sent:
                    yield _delta(ChatChunk(type="error", meta={
                        "message": payload.get("message", ""),
                        "recoverable": bool(payload.get("recoverable", False)),
                    }))
                # Close the round before the done frame. Without this the log
                # tail stays on a `user`/`tool` row and the next request replays
                # this same failing round instead of reading the new prompt
                # (the SDK seals too, but only once the round loop was reached).
                _seal_errored_turn(
                    rt, session_id, sent,
                    message=payload.get("message", ""), controller=controller,
                    attachments=attachments, turn_identity=turn_identity)
                _persist_loop_end()
                done = ChatChunk(
                    type="done",
                    meta={
                        "session_id": session_id,
                        "project_id": project.id,
                        **_loop_meta(),
                        **(await _title_meta()),
                    },
                )
                yield {"data": done.model_dump_json()}
                return
            if t == "turn_completed":
                usage = payload.get("usage")  # per-round; kept for the done frame
                continue

            if t == "error":
                error_sent = True
            mapped = mapper.map(payload)
            _collect_changed(mapped)
            for chunk in mapped:
                yield _delta(chunk)
            if time.monotonic() - last_turn_sync >= _TURN_SYNC_INTERVAL:
                yield _turn_frame(rt)  # re-base the client's counter
                last_turn_sync = time.monotonic()
    finally:
        rt.watchers -= 1  # this live consumer is gone (finished or left)
        if prepared is not None and not completed and title_task is not None:
            title_task.cancel()
            await asyncio.gather(title_task, return_exceptions=True)
        if completed:
            if rt.turn_lock.locked():
                rt.turn_lock.release()
        else:
            # Client left mid-turn without an explicit stop (navigated away,
            # refreshed, or closed the browser): keep the turn running in the
            # background and release the lock at the turn boundary, so the
            # conversation finishes and persists — and a viewer can re-attach
            # via POST /api/chat/attach. Only POST /api/chat/interrupt cancels.
            asyncio.create_task(_drain_abandoned_turn(rt, pos, session_id))


async def attach(session_id: str) -> AsyncIterator[dict]:
    """Re-attach a viewer to a session's in-flight turn (SSE).

    Replays the current turn's buffered events from the start (full catch-up:
    thoughts with their real elapsed times, steps, text so far) and then
    follows the live tail until the turn boundary — the same ChatChunk protocol
    as POST /api/chat, so the frontend renders it identically. When no turn is
    in flight, emits just a `done` frame (the viewer falls back to history).
    """
    # A turn can be ACCEPTED before its runtime is observable — a cold build, or
    # a wait on the previous turn's lock. Concluding "nothing to replay" inside
    # that window is the very bug it causes: the viewer renders an idle session
    # for a turn that is about to stream, and its one-shot attach latch then
    # keeps it from ever rejoining. Wait for the buffer instead — bounded, and
    # only for as long as the registry still calls the turn starting.
    waited = 0.0
    while (registry.is_starting(session_id)
           and not registry.is_generating(session_id)
           and waited < _ATTACH_START_WAIT_S):
        await asyncio.sleep(_ATTACH_POLL_S)
        waited += _ATTACH_POLL_S
    rt = registry.peek(session_id)
    # `is_generating`, not `is_running`: past this point we consume the event
    # buffer, which only a turn already on the driver fills.
    if rt is None or not registry.is_generating(session_id):
        done = ChatChunk(type="done", meta={"session_id": session_id})
        yield {"data": done.model_dump_json()}
        return

    rt.watchers += 1  # a live viewer is streaming this turn again
    usage = None
    # Pre-scan the event buffer so replayed authorization cards show their REAL
    # state instead of stale pending buttons. Truth sources (not heuristics):
    # - the live handler's `_pending` futures: a request still awaiting the
    #   user replays as pending (buttons work — the Future is alive);
    # - everything else was decided; the decision's approve/reject state comes
    #   from the persisted permission records (written at resolve time).
    # The old "any event after the ask means approved" inference broke the
    # common case of an APPROVED slow tool: no event follows while it runs, so
    # a refresh replayed dead pending buttons whose clicks could only fail
    # (the Future was long resolved → the card flipped to "rejected").
    resolved_perms: list[dict] = []
    try:
        buf = list(rt.sink._events)
        perm_events = [
            ev for ev in buf if ev.get('type') == 'permission_request'
        ]
        if perm_events:
            handler = getattr(rt, 'permission_handler', None)
            # Through the handler's API, not its pending map: this block is
            # inside a try, so depending on that map's shape fails SILENTLY —
            # every card would replay as decided and a live one would render
            # with dead buttons.
            awaiting = getattr(handler, 'awaiting_request_ids', None)
            pending_ids = set(awaiting()) if awaiting else set()
            records: list[dict] = []
            try:
                found = find_session(session_id)
                if found:
                    _proj, _sess, sm = found
                    log = sm.get_session_log(_sess)
                    if hasattr(log, 'get_permissions'):
                        records = list(log.get_permissions())
            except Exception:
                records = []
            for ev in perm_events:
                rid = str(ev.get('request_id') or '')
                if rid and rid in pending_ids:
                    continue  # genuinely awaiting the user's decision
                call_id = str(ev.get('call_id') or '')
                tool = str(ev.get('tool_name') or '')
                rec = next(
                    (r for r in records
                     if call_id and str(r.get('call_id') or '') == call_id),
                    None,
                ) or next(
                    (r for r in records if r.get('tool_name') == tool),
                    None,
                )
                resolved_perms.append({
                    'tool_name': tool,
                    'call_id': call_id,
                    # A decided ask with no record yet (persistence raced) can
                    # only have been approved — a denial ends the call at once.
                    'state': str((rec or {}).get('state') or 'approved'),
                })
    except Exception:
        pass
    # Replay actual pending state on reconnect; never infer an answer.
    resolved_questions: list[dict] = []
    try:
        buf = list(rt.sink._events)
        ask_events = [ev for ev in buf if ev.get('type') == 'question_requested']
        qhandler = getattr(rt, 'question_handler', None)
        awaiting = getattr(qhandler, 'awaiting_request_ids', None)
        pending_ids = set(awaiting()) if awaiting else set()
        log = getattr(rt.agent, 'session_log', None)
        records = list(log.get_questions()) if hasattr(log, 'get_questions') else []
        for ev in ask_events:
            if ev.get('request_id') in pending_ids:
                continue
            call_id = str(ev.get('call_id') or '')
            rec = next((r for r in reversed(buf)
                        if r.get('type') == 'question_resolved'
                        and call_id and r.get('call_id') == call_id), None)
            if rec is None:
                rec = next((r for r in records
                            if call_id and r.get('call_id') == call_id), None)
            resolved_questions.append({
                'call_id': call_id,
                'status': str((rec or {}).get('status') or 'cancelled'),
                'answers': (rec or {}).get('answers') or [],
            })
    except Exception:
        pass
    mapper = _TurnMapper(
        session_id,
        resolved_permissions=resolved_perms,
        resolved_questions=resolved_questions,
        model_key=getattr(rt, "model_key", None),
    )
    pos = 0
    try:
        # The rejoining client (a reload, or a second viewer) has no idea when
        # this turn started — tell it, before replaying anything, so its
        # "processing Ns" counter continues instead of restarting at zero.
        yield _turn_frame(rt)
        last_turn_sync = time.monotonic()
        while True:
            payload, pos = await rt.sink.next_event(pos)
            t = payload.get("type")
            if t in (TURN_END, DRIVER_DONE, DRIVER_ERROR):
                for chunk in mapper.flush():
                    yield _delta(chunk)
                if t == DRIVER_ERROR:
                    yield _delta(ChatChunk(type="error", meta={
                        "message": payload.get("message", ""),
                        "recoverable": bool(payload.get("recoverable", False)),
                    }))
                done = ChatChunk(
                    type="done", meta={"session_id": session_id, "usage": usage}
                )
                yield {"data": done.model_dump_json()}
                return
            if t == "turn_completed":
                usage = payload.get("usage")
                continue
            for chunk in mapper.map(payload):
                yield _delta(chunk)
            if time.monotonic() - last_turn_sync >= _TURN_SYNC_INTERVAL:
                yield _turn_frame(rt)  # re-base the client's counter
                last_turn_sync = time.monotonic()
    finally:
        rt.watchers -= 1
