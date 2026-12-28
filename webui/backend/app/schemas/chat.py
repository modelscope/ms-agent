from typing import Literal

from pydantic import BaseModel, Field, model_validator
from app.schemas.model import ReasoningEffort


class ChatFile(BaseModel):
    """A file the user attached to a turn. Uploaded to the project workspace
    under ``user_files/`` before the chat request is sent, so ``path`` is the
    workspace-relative location the agent reads with its file tools; ``url`` is
    the raw HTTP link used only by the frontend to preview the file."""

    name: str
    path: str  # workspace-relative, e.g. "user_files/report.pdf"
    url: str | None = None  # raw byte URL (frontend preview only)
    size: int | None = None
    # 'file' | 'image' | 'audio' | 'video' — drives the user-bubble card render.
    type: str | None = None
    reference: bool = False


class ContentSegment(BaseModel):
    """One segment of a configuration-style message content array.

    - ``{"type": "text", "text": "..."}`` — plain typed text;
    - ``{"type": "skill", "id": "writer"}`` — a skill invocation picked in the
      composer. The backend expands the first skill via the SDK bridge; the
      same shape is echoed back by session history so the frontend can
      re-render the skill pill.
    """

    type: Literal["text", "skill"]
    text: str = ""  # type == "text"
    id: str = ""  # type == "skill"
    name: str = ""  # type == "skill": display name the user saw (e.g. slug)


class FileSegment(BaseModel):
    """Position of a workspace reference. Its metadata lives in files."""
    type: Literal["file"]
    path: str = Field(min_length=1)


class ChatMessage(BaseModel):
    role: Literal["user", "assistant", "system"]
    # Configuration-style content: a plain string, or an ordered segment array
    # (text, inline skills and workspace references).
    content: str | list[ContentSegment | FileSegment] = ""
    files: list[ChatFile] = Field(default_factory=list)
    # Deprecated: legacy structured skill ids. Prefer inline
    # ``{"type": "skill"}`` segments in ``content``.
    skills: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_references(self):
        if isinstance(self.content, list):
            paths = {file.path for file in self.files if file.reference}
            for part in self.content:
                if isinstance(part, FileSegment) and part.path not in paths:
                    raise ValueError("Missing workspace reference.")
        return self


class ChatRequest(BaseModel):
    model_selection_manual: bool = False
    execution_mode: Literal["standard", "decision"] | None = None
    input_id: str | None = Field(default=None, min_length=1, max_length=128)
    expected_turn_id: str | None = None
    expected_input_id: str | None = Field(default=None, min_length=1, max_length=128)
    delivery: Literal['queue', 'steer'] | None = None
    model_id: str | None = None
    reasoning_effort: ReasoningEffort | None = None
    session_id: str | None = None
    project_id: str | None = None
    # The CURRENT turn's user message. Conversation context is NOT taken from
    # the request — the ms-agent SessionLog on disk is the source of truth.
    message: ChatMessage | None = None


class ChatChunk(BaseModel):
    """One streamed SSE frame; `type` routes frontend rendering. Mirrors
    frontend/app/lib/agentProvider.ts::AgentChunk (task/step view-model).

    - text:    markdown token appended to the assistant body
    - thought: one delta of the reasoning block named by `meta.block`;
               `meta.elapsed_ms` is that block's age at emit time (re-stamped
               about once a second, so a reload keeps counting). Its final frame
               is empty and carries `meta.duration` (whole seconds).
    - task:    declares/updates a todo task (meta: id, label, status)
    - step:    an inline card (meta.kind). context_compaction is a display-only
               completion notice with optional before_tokens/after_tokens;
               it carries no tool group/status and does not end the turn.
    - session: emitted once at turn start when the session exists (meta:
               session_id, project_id) so the client can refresh its lists
               immediately, before the turn (and title) complete
    - turn:    server-authoritative age of the RUNNING turn (meta: elapsed_ms).
               Sent first on every stream (including a re-attach, whose client
               has no idea when the turn actually started) and re-sent
               periodically, so the "processing Ns" counter survives a refresh
               and can't drift from the server clock. Also carries the turn's
               own question (meta.user: {content, segments}) while the runtime
               knows it: mid-turn that row exists nowhere else a rejoining
               viewer can read it (see SessionRuntime.turn_user).
    - error:   a turn/API error (meta: message, recoverable); display-only
    - done:    stream terminator (meta: session_id, project_id, title?, category?)
    """

    type: Literal[
        "text", "thought", "task", "step", "session", "turn", "notice", "error", "done", "input"
    ]
    content: str = ""
    meta: dict = Field(default_factory=dict)
