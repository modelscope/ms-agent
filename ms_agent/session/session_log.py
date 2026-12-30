"""SessionLog — append-only JSONL session log.

The source of truth for message history.  Every message is appended with
a monotonic ``seq`` number; nothing is ever overwritten or deleted.
Compaction events are recorded as special markers so that the full timeline
(including *when* and *why* context was compressed) is preserved.

``last_consolidated`` stores a **seq** value (not an array index).  The
visible window consists of all messages whose ``seq >= last_consolidated``.
Because compaction_events are filtered out of ``get_all_messages()``, using
seq avoids the fragile mapping between array positions and JSONL line
numbers.

**Mutable metadata lives in a sidecar file**, not in the main log.  Values
that change during a session (``last_consolidated``, ``round``, ``status``,
``title``) are stored in ``{session_key}.meta.json`` and updated with a small
atomic write.  This keeps the main ``.jsonl`` strictly append-only: it is
never rewritten, so a crash can never corrupt the message history.  The main
log still carries an immutable header (``session_key`` / ``created_at``) on
its first line so it remains self-describing.

JSONL format::

    {"_type": "metadata", "session_key": "abc", "created_at": "..."}
    {"role": "system", "content": "...", "seq": 0, "timestamp": "..."}
    {"role": "user",   "content": "...", "seq": 1, "timestamp": "...", "tokens": 42}
    {"_type": "compaction_event", "seq": 4, "strategy": "summary_compactor", ...}

Sidecar (``{session_key}.meta.json``)::

    {"session_key": "abc", "created_at": "...", "last_consolidated": 0,
     "round": 0, "title": "", "status": "idle"}
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ms_agent.utils.atomic_file import atomic_write_json
from ms_agent.utils.file_lock import file_lock


def source_seq(row):
    """First concrete journal address. Imported rows can carry null origins.

    Zero is a valid sequence. New entries get their own address and compacted
    copies continue to reference the original, including across older logs.
    """
    for key in ('_origin_seq', 'origin_seq', 'seq'):
        value = row.get(key)
        if type(value) is int and value >= 0:
            return value
    return None


class SessionLog:
    """Append-only JSONL session log — the source of truth for message history."""

    def __init__(
        self,
        session_dir: str | Path,
        session_key: str | None = None,
    ) -> None:
        self._dir = Path(session_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self.session_key = session_key or f'session_{uuid.uuid4().hex[:8]}'
        self._path = self._dir / f'{self.session_key}.jsonl'
        self._meta_path = self._dir / f'{self.session_key}.meta.json'

        self._messages: Optional[List[Dict[str, Any]]] = None
        self._committed_boundary: int = 0
        self._seq: int = 0
        self._records: Optional[List[Dict[str, Any]]] = None

        self._ensure_metadata()

    @property
    def directory(self) -> Path:
        """The session directory — where per-session sidecar files
        (plan.json, skill_surface.json, prompt_surface.json, ...) live."""
        return self._dir

    # ------------------------------------------------------------------
    # Write path (append-only)
    # ------------------------------------------------------------------

    def append(self, message: Dict[str, Any]) -> int:
        """Append a message record.  Returns its ``seq`` number.

        The write is crash-safe: each line is flushed individually.
        """
        seq = self._next_seq()
        record: Dict[str, Any] = {**message, 'seq': seq}
        if 'timestamp' not in record:
            record['timestamp'] = datetime.now(timezone.utc).isoformat()
        self._append_line(record)
        if self._messages is not None:
            self._messages.append(record)
        return seq

    def append_messages(self, messages: List[Dict[str, Any]]) -> List[int]:
        """Append multiple messages.  Returns list of seq numbers."""
        return [self.append(m) for m in messages]

    def record_decision(self, event: Dict[str, Any]) -> None:
        """Append diagnostic/state data without feeding it back to the model."""
        self._append_line({
            **event, '_type': 'decision_event',
            'seq': self._next_seq(),
            'timestamp': datetime.now(timezone.utc).isoformat()
        })

    def record_input_event(self, event: Dict[str, Any]) -> None:
        """Scheduling metadata, deliberately excluded from model context."""
        self._append_line({
            **event,
            '_type': 'input_event',
            'schema_version': 1,
            'seq': self._next_seq(),
            'timestamp': datetime.now(timezone.utc).isoformat(),
        })

    def record_compaction(self, event: Dict[str, Any]) -> None:
        """Record a compaction event (non-destructive marker)."""
        seq = self._next_seq()
        record = {
            '_type': 'compaction_event',
            'seq': seq,
            'timestamp': datetime.now(timezone.utc).isoformat(),
            **event,
        }
        self._append_line(record)

    def records(self) -> List[Dict[str, Any]]:
        from ms_agent.session.replay import read_records
        if self._records is None:
            self._records = read_records(self._path)
        return self._records

    def record_turn_checkpoint(self,
                               round: int,
                               state: dict | None = None) -> None:
        """Persist the successful reply before waiting for another user input."""
        from ms_agent.session.replay import fork_points
        points = fork_points(self.records(), require_checkpoint=False)
        if not points:
            return
        point = points[-1]
        if any(
                r.get('_type') == 'turn_checkpoint'
                and r.get('assistant_seq') == point.assistant_seq
                for r in self.records()):
            return
        # Never checkpoint an earlier reply while the latest user turn is open.
        original = [
            r for r in self.records()
            if r.get('role') and r.get('_source') != 'compaction'
        ]
        if not original or original[-1].get('seq') != point.assistant_seq:
            return
        self._append_line({
            '_type': 'turn_checkpoint',
            'seq': self._next_seq(),
            'status': 'completed',
            'assistant_seq': point.assistant_seq,
            'context_start': self.last_consolidated,
            'round': round,
            'state': state or {},
        })

    def record_context_operation(self, event: Dict[str, Any]) -> None:
        self._append_line({
            **event, '_type': 'context_operation',
            'seq': self._next_seq(),
            'timestamp': datetime.now(timezone.utc).isoformat()
        })

    def get_context_operations(self) -> List[Dict[str, Any]]:
        operations = {}
        for record in self.records():
            if record.get('_type') == 'context_operation' and record.get('id'):
                operations[record['id']] = record
            elif self._committed_window(record) and record.get('operation_id'):
                # A crash after the window commit but before the terminal
                # operation record must not invite a second compaction.
                identity = record['operation_id']
                operations[identity] = dict(
                    id=identity,
                    trigger=record.get('trigger', 'auto'),
                    status='completed',
                    before_tokens=record.get('tokens_before'),
                    after_tokens=record.get('tokens_after'),
                    memory_status=record.get('memory',
                                             {}).get('status', 'skipped'))
        return list(operations.values())

    def record_memory_flush(self, event: Dict[str, Any]) -> None:
        """Persist extraction progress independently of the active window."""
        self._append_line({
            **event, '_type': 'memory_flush',
            'seq': self._next_seq(),
            'timestamp': datetime.now(timezone.utc).isoformat()
        })

    def get_memory_flushes(self) -> List[Dict[str, Any]]:
        """Latest state per extraction batch; source seqs refer to original rows."""
        batches = {}
        for line in self._path.read_text(
                encoding='utf-8', errors='replace').split('\n'):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record,
                          dict) and record.get('_type') == 'memory_flush':
                batches[record['id']] = record
        return list(batches.values())

    def commit_compaction(self, messages: List[Dict[str, Any]],
                          event: Dict[str, Any]) -> None:
        """Publish an entire replacement window in one durable log record.

        The JSONL record is the commit, including its boundary and event. A
        torn record cannot publish a partial window; a complete record needs
        no second metadata write to become recoverable. Original rows remain
        untouched. As with append(), the caller owns the session writer.
        """
        if not messages:
            raise ValueError('Cannot commit an empty context window')
        seq = self._next_seq()
        timestamp = datetime.now(timezone.utc).isoformat()
        window = [{
            **m, 'seq': self._next_seq(),
            'timestamp': timestamp,
            '_source': 'compaction'
        } for m in messages]
        record = {
            **event, '_type': 'compaction_event',
            'seq': seq,
            'timestamp': timestamp,
            'status': 'completed',
            'window': window,
            'window_start': window[0]['seq']
        }
        try:
            self._append_line(record)
        finally:
            # An fsync error has an uncertain outcome. Always re-read the log
            # before another operation, including when the writer stays alive.
            self._messages = None
            self._committed_boundary = 0

    @staticmethod
    def _committed_window(record: Dict[str, Any]) -> List[Dict[str, Any]]:
        window = record.get('window')
        if (record.get('_type') != 'compaction_event'
                or record.get('status') != 'completed'
                or not isinstance(window, list) or not window):
            return []
        start = record.get('window_start')
        if (type(start) is not int or type(record.get('seq')) is not int
                or start != record['seq'] + 1):
            return []
        if any(not isinstance(m, dict) or type(m.get('seq')) is not int
               or m['seq'] != start + i or m.get('_source') != 'compaction'
               or not isinstance(m.get('role'), str) or not m['role']
               for i, m in enumerate(window)):
            return []
        return window

    def record_error(self, event: Dict[str, Any]) -> None:
        """Record an error event — a non-message, display-only marker.

        Like ``record_compaction``, this appends a ``_type``-tagged record that
        ``get_all_messages`` filters out, so the error is preserved for history
        replay but never re-enters the LLM context on resume.  Use it for
        turn-level / API errors that must NOT go back to the model (tool-call
        errors stay as ordinary ``role="tool"`` messages instead).  ``event``
        typically carries ``message``, ``error_type``, ``recoverable``, ``round``.

        Idempotent per (round, message): a round that is retried or replayed
        must not stack identical records. A wedged turn used to append one per
        attempt, growing a log of dozens of copies of the same failure and
        making replay unreadable. Dedup needs a ``round`` to key on; without one
        every call is recorded (callers that omit it are opting out).
        """
        rnd = event.get('round')
        if rnd is not None:
            message = event.get('message')
            for prior in self.get_errors():
                if (prior.get('round') == rnd
                        and prior.get('message') == message):
                    return
        seq = self._next_seq()
        record = {
            '_type': 'error',
            'seq': seq,
            'timestamp': datetime.now(timezone.utc).isoformat(),
            **event,
        }
        self._append_line(record)

    def record_notice(self, event: Dict[str, Any]) -> None:
        """A nonterminal capability notice, kept out of the model's history."""
        self._append_line({
            **event,
            '_type': 'notice',
            'seq': self._next_seq(),
            'timestamp': datetime.now(timezone.utc).isoformat(),
        })

    def get_notices(self) -> List[Dict[str, Any]]:
        return [row for row in self.records() if row.get('_type') == 'notice']

    def record_loop_end(self, event: Dict[str, Any]) -> None:
        """Record a tool-call-loop boundary — a non-message, display-only marker.

        Written when a turn's tool-call loop finishes (the final assistant
        message with no further tool calls). Like the other ``_type``-tagged
        markers it is filtered out of ``get_all_messages`` (never re-enters the
        LLM context), but lets history replay reproduce the live "loop done"
        summary — most importantly the wall-clock ``duration_ms``, which is not
        otherwise derivable from the log. ``event`` typically carries
        ``duration_ms`` and ``changed_files``.
        """
        seq = self._next_seq()
        record = {
            '_type': 'loop_end',
            'seq': seq,
            'timestamp': datetime.now(timezone.utc).isoformat(),
            **event,
        }
        self._append_line(record)

    def record_permission(self, event: Dict[str, Any]) -> None:
        """Record a permission decision — a non-message, display-only marker.

        Like ``record_error``, this appends a ``_type``-tagged record that
        ``get_all_messages`` filters out, so a restricted-mode authorization
        (asked and resolved to approve/deny) is preserved for history replay
        but never re-enters the LLM context on resume.  ``event`` typically
        carries ``tool_name``, ``arguments``, ``state`` (approved|rejected).
        """
        seq = self._next_seq()
        record = {
            '_type': 'permission',
            'seq': seq,
            'timestamp': datetime.now(timezone.utc).isoformat(),
            **event,
        }
        self._append_line(record)

    def record_question(self, event: Dict[str, Any]) -> None:
        """Record UI-only history; answers enter model context as tool results."""
        seq = self._next_seq()
        record = {
            '_type': 'question',
            'seq': seq,
            'timestamp': datetime.now(timezone.utc).isoformat(),
            **event,
        }
        self._append_line(record)

    def record_skill_invocation(self, event: Dict[str, Any]) -> None:
        """Record a slash-skill invocation — a display-only marker.

        A consumer that expands ``/skill`` into the full skill prompt persists
        the ENRICHED text as the user row (that is what the model must see on
        resume). This marker preserves what the user actually typed so history
        replay can show the original message instead of the expanded wrapper.
        ``event`` typically carries ``original_text`` and ``skill_ids``.
        """
        seq = self._next_seq()
        record = {
            '_type': 'skill_invocation',
            'seq': seq,
            'timestamp': datetime.now(timezone.utc).isoformat(),
            **event,
        }
        self._append_line(record)

    # ------------------------------------------------------------------
    # Read path
    # ------------------------------------------------------------------

    @property
    def last_consolidated(self) -> int:
        from ms_agent.session.replay import committed_records
        _, start = committed_records(self.records())
        return start if start is not None else self._read_meta().get(
            'last_consolidated', 0)

    @last_consolidated.setter
    def last_consolidated(self, value: int) -> None:
        self._update_meta('last_consolidated', value)

    @property
    def active_model(self) -> str:
        """The model that answered the most recent turn, or ''.

        Kept so the next turn can tell whether it is running on a DIFFERENT
        model — a fact the conversation otherwise contains no trace of, and one
        the model badly needs. Measured without it: after a switch from a
        vision model to a text-only one, the model concluded that its own
        earlier (correct) description of an image had been a hallucination,
        because the only new information it had was that the image was now
        absent.
        """
        return str(self._read_meta().get('active_model', '') or '')

    @active_model.setter
    def active_model(self, value: str) -> None:
        self._update_meta('active_model', str(value or ''))

    @property
    def round(self) -> int:
        """The last persisted agent-loop round (for resume)."""
        return self._read_meta().get('round', 0)

    @round.setter
    def round(self, value: int) -> None:
        self._update_meta('round', value)

    def get_all_messages(self) -> List[Dict[str, Any]]:
        """All messages, including committed compaction copies, without events."""
        if self._messages is not None:
            return self._messages
        from ms_agent.session.replay import context_messages
        msgs = context_messages(self.records(), start=0)
        self._messages = msgs
        return msgs

    def pause_context(self, identity: str) -> None:
        """Bind a retry to real conversation rows, independent of view copies."""
        tail = max((source_seq(m)
                    for m in self.get_visible_messages()
                    if not m.get('context_summary')),
                   default=-1)
        self.set_metadata_field('pending_context', {
            'id': identity,
            'status': 'paused',
            'tail_seq': tail
        })

    def recover_pending_context(self) -> None:
        """A stopped retry is safe to offer again only before new output.

        Do not replay partial replies, tool calls or newer input. The owner
        invokes this at restart or after a cancelled/failed driver exits.
        """
        pending = self._read_meta().get('pending_context')
        if not pending or pending.get('status') != 'resuming':
            return
        advanced = any(
            source_seq(m) > pending['tail_seq'] and
            not m.get('context_summary') and not m.get('content_placeholder')
            for m in self.get_all_messages())
        self.set_metadata_field(
            'pending_context', None if advanced else {
                **pending, 'status': 'paused'
            })

    def resume_pending_context(self) -> None:
        pending = self.get_metadata().get('pending_context')
        if not pending or pending.get('status') != 'paused':
            raise ValueError('No paused context request to resume')
        rows = self.get_all_messages()
        tail = pending['tail_seq']
        if any(
                m.get('role') == 'user' and not m.get('context_summary')
                and source_seq(m) > tail for m in rows):
            raise ValueError(
                'The paused request was superseded by a newer message')
        seals = [
            source_seq(m) for m in rows
            if (m.get('errored') or
                (m.get('interrupted') and m.get('content_placeholder')))
            and source_seq(m) > tail
        ]
        self._append_line({
            '_type': 'context_resume',
            'seq': self._next_seq(),
            'seal_seqs': seals,
            'request_id': pending['id']
        })
        self._messages = None
        self.set_metadata_field('pending_context', {
            **pending, 'status': 'resuming'
        })

    def record_image_delivery(self, entries: List[Dict[str, Any]]) -> None:
        """Record what became of a turn's images.

        Written once per turn, after the request has been answered, because
        that is the earliest moment the answer is known. Kept out of the message
        stream (it is not something anyone said) and folded back onto the
        attachment by :meth:`get_all_messages`.
        """
        if not entries:
            return
        self._append_line({
            '_type': 'image_delivery',
            'seq': self._next_seq(),
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'entries': entries,
        })
        self._messages = None  # force a reload so the merge is applied

    def record_usage(self, record: Dict[str, Any]) -> None:
        """An independent append-only journal: a failed window commit cannot lose usage."""
        path = self._dir / f'{self.session_key}.usage.jsonl'
        payload = {
            **record, 'recorded_at': datetime.now(timezone.utc).isoformat()
        }
        with file_lock(path):
            self._append_json_line(path, payload)

    def get_usage_records(self) -> List[Dict[str, Any]]:
        """Latest snapshot per response, including old logs without a journal."""
        records = {}
        for row in [*self.get_all_messages(), *self.get_compaction_events()]:
            for record in row.get('usage_records') or []:
                identity = record.get('record_id')
                if identity:
                    records[identity] = record
        path = self._dir / f'{self.session_key}.usage.jsonl'
        if path.exists():
            for line in path.read_text(
                    encoding='utf-8', errors='replace').split('\n'):
                try:
                    record = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if isinstance(record, dict) and record.get('record_id'):
                    records[record['record_id']] = record
        return list(records.values())

    def get_visible_messages(self) -> List[Dict[str, Any]]:
        """Messages whose ``seq >= last_consolidated`` (the LLM window).

        Because ``last_consolidated`` is a seq value, this correctly skips
        compaction_events (which are filtered by ``get_all_messages``) without
        relying on fragile array-index arithmetic.
        """
        all_msgs = self.get_all_messages()
        lc_seq = self.last_consolidated
        for i, m in enumerate(all_msgs):
            if m.get('seq', 0) >= lc_seq:
                return all_msgs[i:]
        return []

    def get_compaction_events(self) -> List[Dict[str, Any]]:
        """All compaction events in chronological order."""
        events: List[Dict[str, Any]] = []
        if not self._path.exists():
            return events
        for line in self._path.read_text(
                encoding='utf-8', errors='replace').split('\n'):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get('_type') == 'compaction_event':
                if 'window' not in record or self._committed_window(record):
                    events.append(
                        {k: v
                         for k, v in record.items() if k != 'window'})
        return events

    def get_errors(self) -> List[Dict[str, Any]]:
        """All error records in chronological order (each keeps its ``seq``).

        These are excluded from ``get_all_messages`` (and thus the LLM context);
        a UI can merge them back by ``seq`` to replay *when* errors occurred.
        """
        errors: List[Dict[str, Any]] = []
        if not self._path.exists():
            return errors
        for line in self._path.read_text(
                encoding='utf-8', errors='replace').split('\n'):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get('_type') == 'error':
                errors.append(record)
        return errors

    def get_permissions(self) -> List[Dict[str, Any]]:
        """All permission-decision records in chronological order (each keeps
        its ``seq``).  Excluded from ``get_all_messages`` (and the LLM context);
        a UI merges them back by ``seq`` to replay authorization cards.
        """
        perms: List[Dict[str, Any]] = []
        if not self._path.exists():
            return perms
        for line in self._path.read_text(
                encoding='utf-8', errors='replace').split('\n'):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get('_type') == 'permission':
                perms.append(record)
        return perms

    def get_questions(self) -> List[Dict[str, Any]]:
        """Read question history in sequence order."""
        questions: List[Dict[str, Any]] = []
        if not self._path.exists():
            return questions
        for line in self._path.read_text(encoding='utf-8').split('\n'):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get('_type') == 'question':
                questions.append(record)
        return questions

    def get_loop_ends(self) -> List[Dict[str, Any]]:
        """All tool-call-loop boundary markers in chronological order (each
        keeps its ``seq``).  Excluded from ``get_all_messages`` (and the LLM
        context); a UI merges them back by ``seq`` to reproduce the per-loop
        "done" summary (duration + changed files) on history replay.
        """
        out: List[Dict[str, Any]] = []
        if not self._path.exists():
            return out
        for line in self._path.read_text(
                encoding='utf-8', errors='replace').split('\n'):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get('_type') == 'loop_end':
                out.append(record)
        return out

    def get_skill_invocations(self) -> List[Dict[str, Any]]:
        """All slash-skill invocation markers in chronological order (each
        keeps its ``seq``).  Excluded from ``get_all_messages`` (and the LLM
        context); a UI matches each to the user row that follows it by ``seq``
        to display the original typed text instead of the expanded prompt.
        """
        out: List[Dict[str, Any]] = []
        if not self._path.exists():
            return out
        for line in self._path.read_text(
                encoding='utf-8', errors='replace').split('\n'):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get('_type') == 'skill_invocation':
                out.append(record)
        return out

    def get_metadata(self) -> Dict[str, Any]:
        """Session metadata (title, created_at, status, counts, etc.)."""
        meta = self._read_meta()
        all_msgs = self.get_all_messages()
        return {
            **{
                key: meta[key]
                for key in ('context_snapshot', 'pending_context', 'initial_model_route') if key in meta
            },
            'session_key': self.session_key,
            'created_at': meta.get('created_at', ''),
            'title': meta.get('title', ''),
            'status': meta.get('status', 'idle'),
            'last_consolidated': self.last_consolidated,
            'round': meta.get('round', 0),
            'fork_after_seq': meta.get('fork_after_seq'),
            'message_count': len(all_msgs),
            'total_tokens': sum(m.get('tokens', 0) for m in all_msgs),
        }

    def set_metadata_field(self, key: str, value: Any) -> None:
        """Update a single metadata field (e.g. title, status)."""
        self._update_meta(key, value)

    @property
    def initial_model_route(self) -> dict:
        return self._read_meta().get('initial_model_route') or {}

    def commit_initial_model_route(self, value: dict) -> bool:
        """A manual selection wins over an in-flight automatic result."""
        with file_lock(self._meta_path):
            meta = self._read_meta()
            if (meta.get('initial_model_route') or {}).get('manual') and not value.get('manual'):
                return False
            meta['initial_model_route'] = value
            self._write_meta(meta)
        return True

    # ------------------------------------------------------------------
    # Cache management
    # ------------------------------------------------------------------

    def invalidate_cache(self) -> None:
        """Force re-read from disk on next access."""
        self._messages = None
        self._records = None
        self._committed_boundary = 0

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq += 1
        return seq

    def _default_meta(self, created_at: str) -> Dict[str, Any]:
        return {
            'session_key': self.session_key,
            'created_at': created_at,
            'last_consolidated': 0,
            'round': 0,
            'title': '',
            'status': 'idle',
        }

    def _ensure_metadata(self) -> None:
        """Create the immutable log header and the mutable sidecar if missing."""
        if not self._path.exists():
            created_at = datetime.now(timezone.utc).isoformat()
            header = {
                '_type': 'metadata',
                'checkpoint_from_seq': 0,
                'session_key': self.session_key,
                'created_at': created_at,
            }
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, 'w', encoding='utf-8') as f:
                f.write(json.dumps(header, ensure_ascii=False) + '\n')
            self._write_meta(self._default_meta(created_at))
        else:
            # Scan existing file to set seq counter
            self._load_all_to_set_seq()
            # Make sure a sidecar exists (migrates legacy header-based metadata)
            self._read_meta()

    def _load_all_to_set_seq(self) -> None:
        """Scan the file to find the highest seq number."""
        max_seq = -1
        # A JSONL record may contain Unicode line separators in its strings.
        for line in self._path.read_text(
                encoding='utf-8', errors='replace').split('\n'):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
                if not isinstance(record, dict) or type(
                        record.get('seq')) is not int:
                    continue
                s = record['seq']
                window = self._committed_window(record)
                if window:
                    s = max(s, window[-1]['seq'])
                if s > max_seq:
                    max_seq = s
            except json.JSONDecodeError:
                continue
        self._seq = max_seq + 1

    def _load_sidecar(self) -> Optional[Dict[str, Any]]:
        try:
            meta = json.loads(self._meta_path.read_text(encoding='utf-8'))
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(meta, dict):
            return None
        pending = meta.get('pending_context')
        if pending is not None and (
                not isinstance(pending, dict) or not pending.get('id')
                or pending.get('status') not in ('resuming', 'paused')
                or type(pending.get('tail_seq')) is not int):
            # Never replay a request that cannot be bound to a real log tail.
            meta['pending_context'] = None
        return meta

    def _read_meta(self) -> Dict[str, Any]:
        """Read current metadata, including changes made by other handles.

        Falls back to migrating a legacy in-log metadata header the first time
        a pre-sidecar session is opened.
        """
        meta = self._load_sidecar()
        if meta is not None:
            return meta
        with file_lock(self._meta_path):
            meta = self._load_sidecar()
            if meta is not None:
                return meta
            if self._meta_path.exists():
                # Preserve a malformed sidecar for recovery before rebuilding
                # defaults. The committed context still lives in the JSONL.
                from uuid import uuid4
                self._meta_path.rename(
                    self._meta_path.with_suffix(f'.corrupt-{uuid4().hex}'))
            legacy = self._read_legacy_header() or {}
            meta = self._default_meta(legacy.get('created_at', ''))
            for key in ('last_consolidated', 'round', 'title', 'status'):
                if key in legacy:
                    meta[key] = legacy[key]
            self._write_meta(meta)
            return meta

    def _update_meta(self, key: str, value: Any) -> None:
        with file_lock(self._meta_path):
            meta = self._read_meta()
            meta[key] = value
            self._write_meta(meta)

    def _write_meta(self, meta: Dict[str, Any]) -> None:
        """Atomically persist the sidecar (write temp + os.replace)."""
        atomic_write_json(self._meta_path, meta, fsync=True)

    def _read_legacy_header(self) -> Optional[Dict[str, Any]]:
        """Return the first-line metadata record of the main log, if any."""
        if not self._path.exists():
            return None
        with open(self._path, 'r', encoding='utf-8') as f:
            first_line = f.readline().strip()
        if first_line:
            try:
                record = json.loads(first_line)
                if isinstance(record,
                              dict) and record.get('_type') == 'metadata':
                    return record
            except json.JSONDecodeError:
                pass
        return None

    def _append_line(self, record: Dict[str, Any]) -> None:
        """Append and fsync, isolating a torn last line from the next record."""
        self._records = None
        self._append_json_line(self._path, record)

    @staticmethod
    def _append_json_line(path, record):
        payload = (json.dumps(record, ensure_ascii=False)
                   + '\n').encode('utf-8')
        with open(path, 'ab+') as f:
            if f.tell():
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b'\n':
                    f.write(b'\n')
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())


def _merge_image_delivery(msgs: List[Dict[str, Any]],
                          record: Dict[str, Any]) -> None:
    """Fold an ``image_delivery`` record back onto the turn it describes.

    Matches by workspace path against the most recent user row that carries
    attachments. A path that no longer appears (an edited or compacted history)
    is dropped: an outcome with nothing to attach to is not worth inventing a
    home for.

    ``delivered`` is terminal — a later record cannot downgrade it. The field
    answers "has the model ever received this picture", and a model that has
    seen something does not stop having seen it because a later turn ran on a
    different model.
    """
    entries = record.get('entries') or []
    if not entries:
        return
    by_path = {
        str(e.get('path') or ''): str(e.get('state') or '')
        for e in entries if isinstance(e, dict)
    }
    for row in reversed(msgs):
        attachments = row.get('attachments') if isinstance(row, dict) else None
        if not attachments:
            continue
        touched = False
        for attachment in attachments:
            if not isinstance(attachment, dict):
                continue
            if attachment.get('delivery') == 'delivered':
                continue  # once the model has seen it, nothing un-sees it
            state = by_path.get(str(attachment.get('path') or ''))
            if state:
                attachment['delivery'] = state
                touched = True
        if touched:
            return
