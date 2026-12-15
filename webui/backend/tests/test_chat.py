"""Chat event->ChatChunk mapping + turn termination on TURN_END."""
import asyncio
import json
import os

import pytest

from app.backends.ms_agent import chat
from app.backends.ms_agent import runtime as rt_mod
from app.schemas.chat import ChatFile, ChatMessage, ChatRequest


def test_compose_prompt_plain_text_when_no_files():
    msg = ChatMessage(role="user", content="hello")
    assert chat._compose_prompt(msg) == "hello"


def test_compose_prompt_appends_attached_files_block():
    msg = ChatMessage(
        role="user",
        content="summarize these",
        files=[
            ChatFile(name="a.pdf", path="user_files/a.pdf"),
            ChatFile(name="b.png", path="user_files/b.png"),
        ],
    )
    prompt = chat._compose_prompt(msg)
    # The user's typed text is preserved and the workspace-relative file paths
    # are listed so the agent can read the real bytes with its file tools.
    assert prompt.startswith("summarize these")
    assert "user_files/a.pdf" in prompt
    assert "user_files/b.png" in prompt


def test_compose_prompt_files_only_turn():
    msg = ChatMessage(role="user",
                      content="",
                      files=[
                          ChatFile(name="a.pdf", path="user_files/a.pdf"),
                      ])
    prompt = chat._compose_prompt(msg)
    assert prompt and "user_files/a.pdf" in prompt


def test_compose_turn_splits_images_from_ordinary_files():
    """Images become attachments (the model can see them); other files stay
    path-only (the model must read them with tools). Both remain in the text
    block, which is what history replay rebuilds cards from."""
    msg = ChatMessage(
        role="user",
        content="compare these",
        files=[
            ChatFile(name="a.pdf", path="user_files/a.pdf"),
            ChatFile(name="one.png", path="user_files/one.png"),
            ChatFile(name="two.JPG", path="user_files/two.JPG"),
            ChatFile(name="notes.txt", path="user_files/notes.txt"),
        ],
    )
    prompt, attachments = chat._compose_turn(msg)

    assert [a["path"] for a in attachments] == [
        "user_files/one.png", "user_files/two.JPG"
    ]
    assert [a["media_type"] for a in attachments] == ["image/png", "image/jpeg"]
    # The label carries the filename only. The ORDINAL is assigned by the
    # transport across the whole request, because numbering per turn gave two
    # different pictures the same name ("Image 1" in turn one and again in turn
    # two), which is precisely what the ordinal exists to prevent.
    assert [a["label"] for a in attachments] == ["one.png", "two.JPG"]
    # Every file still listed, so replay can reconstruct all four cards.
    for path in ("user_files/a.pdf", "user_files/one.png",
                 "user_files/two.JPG", "user_files/notes.txt"):
        assert path in prompt
    # Nothing here may claim what the images will look like to the model. This
    # function runs before the switch, the endpoint and the encoder have had any
    # say, and whatever it writes is persisted verbatim — so the old sentence
    # ("are shown to you directly above as images — no need to read those with
    # file tools") outlived every model switch and told the model not to reach
    # for the tools either. The claim now comes from the transport, per request.
    assert "shown to you directly above" not in prompt
    assert "no need to read those with file tools" not in prompt
    assert "use the file tools to read them" not in prompt
    for line in prompt.splitlines():
        if line.startswith("- "):
            assert line[2:] in (
                "user_files/a.pdf", "user_files/one.png",
                "user_files/two.JPG", "user_files/notes.txt"
            ), f"path line carries an annotation: {line!r}"
    assert prompt.startswith("compare these")


def test_compose_turn_non_image_media_is_not_attached():
    """Only formats every provider accepts become image attachments; anything
    else (svg/heic/pdf) keeps the previous path-only behaviour."""
    msg = ChatMessage(
        role="user",
        content="",
        files=[
            ChatFile(name="d.svg", path="user_files/d.svg"),
            ChatFile(name="e.heic", path="user_files/e.heic"),
        ],
    )
    prompt, attachments = chat._compose_turn(msg)
    assert attachments == []
    assert "user_files/d.svg" in prompt and "user_files/e.heic" in prompt


def test_compose_turn_no_files_has_no_attachments():
    prompt, attachments = chat._compose_turn(
        ChatMessage(role="user", content="hello"))
    assert (prompt, attachments) == ("hello", [])


def test_compose_turn_attachment_order_follows_composer_order():
    """Attachment order == the order the composer sent == chip order. If these
    diverge, "the second image" points at the wrong picture."""
    files = [
        ChatFile(name=f"{n}.png", path=f"user_files/{n}.png")
        for n in ("z", "a", "m")
    ]
    _, attachments = chat._compose_turn(
        ChatMessage(role="user", content="x", files=files))
    assert [a["path"] for a in attachments] == [
        "user_files/z.png", "user_files/a.png", "user_files/m.png"
    ]
    # Order is the contract here — the ordinal itself is assigned later, by the
    # transport, across the whole request.
    assert [a["label"] for a in attachments] == ["z.png", "a.png", "m.png"]


def test_turn_mapper_maps_new_protocol():
    m = chat._TurnMapper()
    assert [c.type for c in m.map({
        "type": "content_delta",
        "text": "hi"
    })] == ["text"]

    # Reasoning streams incrementally: each delta is its own thought frame, and
    # reasoning_ended emits a zero-width finalize frame carrying duration.
    assert m.map({"type": "reasoning_started"}) == []
    delta = m.map({"type": "reasoning_delta", "text": "th"})
    assert [c.type for c in delta] == ["thought"] and delta[0].content == "th"
    ended = m.map({"type": "reasoning_ended"})
    assert [c.type for c in ended] == ["thought"]
    assert ended[0].content == "" and "duration" in ended[0].meta

    # plan -> task frames; status mapped; index-stable ids for in-place upsert.
    tasks = m.map({
        "type":
        "plan_updated",
        "entries": [
            {
                "content": "a",
                "status": "in_progress"
            },
            {
                "content": "b",
                "status": "completed"
            },
        ]
    })
    assert [(c.meta["id"], c.meta["status"])
            for c in tasks] == [("0", "running"), ("1", "done")]

    # A file_system read: started stashes it; completed emits the file_read step.
    # tool_call_started now emits a live "running" card for immediate feedback;
    # the completed event's step replaces it in place (matched by call_id).
    run = m.map({
        "type": "tool_call_started",
        "name": "file_system---read_file",
        "call_id": "c1",
        "arguments": {
            "path": "a.md"
        }
    })
    assert [c.type for c in run] == ["step"]
    assert run[0].meta == {
        "kind": "file_read",
        "path": "a.md",
        "name": "file_system---read_file",
        "tool": "file_system---read_file",
        "arguments": {
            "path": "a.md"
        },
        "group": 1,
        "call_id": "c1",
        "status": "running",
    }
    step = m.map({
        "type": "tool_call_completed",
        "call_id": "c1",
        "name": "file_system---read_file",
        "result": "# Title"
    })
    assert [c.type for c in step] == ["step"]
    assert step[0].meta == {
        "kind": "file_read",
        "path": "a.md",
        "name": "file_system---read_file",
        "tool": "file_system---read_file",
        "arguments": {
            "path": "a.md"
        },
        "result": "# Title",
        # Server-side tool-round grouping: this reply's tool-call set.
        "group": 1,
        "call_id": "c1",
    }

    # A failed completion carries error status on the step (+ full invocation).
    m.map({
        "type": "tool_call_started",
        "name": "sh",
        "call_id": "c2",
        "arguments": {}
    })
    err = m.map({
        "type": "tool_call_completed",
        "call_id": "c2",
        "name": "sh",
        "error": "boom"
    })
    assert err[0].meta == {
        "kind": "tool_call",
        "name": "sh",
        "tool": "sh",
        "arguments": {},
        "status": "error",
        "error": "boom",
        "source": "tool",
        # c1's round fully drained before this started → a NEW round: the
        # SDK emits one reply's whole tool_calls array as consecutive
        # started events, so a started arriving after pending emptied is
        # the next array's first element.
        "group": 2,
        "call_id": "c2",
    }

    # todo_list / task_control calls are the timeline, not step cards — no
    # running card on started either (their _tool_step_meta is None).
    assert m.map({
        "type": "tool_call_started",
        "name": "todo_list---todo_write",
        "call_id": "c3",
        "arguments": {}
    }) == []
    assert m.map({
        "type": "tool_call_completed",
        "call_id": "c3",
        "name": "todo_list---todo_write"
    }) == []

    # A turn/API error -> a structured error frame.
    er = m.map({
        "type": "error",
        "message": "APIError: 401",
        "recoverable": False
    })
    assert [c.type for c in er] == ["error"]
    assert er[0].meta == {"message": "APIError: 401", "recoverable": False}
    # Unhandled events (content_end, ...) yield nothing.
    assert m.map({"type": "content_end"}) == []


@pytest.mark.parametrize("payload, usage", [
    ({"before_tokens": 12000, "after_tokens": 4000},
     {"before_tokens": 12000, "after_tokens": 4000}),
    ({"before_tokens": 12000, "after_tokens": 0},
     {"before_tokens": 12000, "after_tokens": 0}),
    ({}, {}),
    ({"before_tokens": 0, "after_tokens": 0}, {}),
    ({"before_tokens": None, "after_tokens": None}, {}),
    ({"before_tokens": 12000}, {}),
    ({"before_tokens": "12000", "after_tokens": 4000}, {}),
    ({"before_tokens": True, "after_tokens": False}, {}),
    ({"before_tokens": 12000, "after_tokens": -1}, {}),
])
def test_context_compaction_is_a_display_only_step(payload, usage):
    chunks = chat._TurnMapper().map({"type": "context_compacted", **payload})
    assert [c.model_dump() for c in chunks] == [{
        "type": "step", "content": "",
        "meta": {"kind": "context_compaction", **usage},
    }]


@pytest.mark.parametrize("outcome", [
    {"status": "retained"}, {"status": "failed"}, {"status": "error"},
    {"status": "cancelled"}, {"status": "pending"},
    {"error": "summary failed"}, {"is_error": True}, {"success": False},
])
def test_context_compaction_does_not_claim_an_unsuccessful_attempt(outcome):
    assert chat._TurnMapper().map({
        "type": "context_compacted", "before_tokens": 12000,
        "after_tokens": 4000, **outcome,
    }) == []


def test_context_compaction_preserves_reasoning_and_tool_round_state():
    mapper = chat._TurnMapper()
    mapper.map({"type": "reasoning_started", "_ts": 10})
    thought = mapper.map({"type": "reasoning_delta", "text": "thinking", "_ts": 11})[0]
    notice = mapper.map({"type": "context_compacted", "_ts": 12})
    assert [c.type for c in notice] == ["step"]  # no thought close or done
    continued = mapper.map({"type": "reasoning_delta", "text": " still", "_ts": 13})[0]
    assert thought.meta["block"] == continued.meta["block"]
    close = mapper.map({"type": "reasoning_ended", "_ts": 14})[0]
    assert close.meta["duration"] == 4

    def start(call_id):
        return mapper.map({
            "type": "tool_call_started", "call_id": call_id,
            "name": "file_system---read_file", "arguments": {"path": "a.txt"},
        })[0]

    first = start("c1")
    mapper.map({"type": "context_compacted"})
    second = start("c2")
    assert first.meta["group"] == second.meta["group"] == 1
    for call_id in ("c1", "c2"):
        completed = mapper.map({"type": "tool_call_completed", "call_id": call_id})[0]
        assert completed.meta["group"] == 1
        assert completed.meta["arguments"] == {"path": "a.txt"}
    assert start("c3").meta["group"] == 2


def test_turn_mapper_maps_permission_request_to_authorization_step():
    """The generic card is what a tool WITHOUT its own card gets (an MCP tool here;
    terminal / search / file asks fold into theirs — see _AUTH_INLINE_KINDS)."""
    m = chat._TurnMapper("sid-9")
    out = m.map({
        "type": "permission_request",
        "request_id": "req-1",
        "tool_name": "howtocook-mcp---whatToEat",
        "tool_args": {
            "people": 2
        },
    })
    # Emitted as a standalone authorization step (no task nesting).
    assert [c.type for c in out] == ["step"]
    meta = out[0].meta
    assert meta["kind"] == "authorization" and meta["state"] == "pending"
    assert meta["request_id"] == "req-1" and meta["session_id"] == "sid-9"
    assert meta["tool_name"] == "howtocook-mcp---whatToEat"
    assert "people" in meta["desc"]
    assert meta["source"] == "mcp"


def test_turn_mapper_announces_a_timed_out_permission_as_rejected():
    """The SDK's ask() returns DENY silently when it times out, so the runtime
    pushes `permission_resolved`. It must map to the ask's OWN card, in the
    rejected state, WITHOUT a request_id — the decision is final, so the card must
    stop offering buttons the moment it arrives (before the gated call's errored
    result, which used to be the only hint)."""
    m = chat._TurnMapper("sid-3")
    # The ask came first and is still pending in the mapper's book-keeping.
    m.map({
        "type": "tool_call_started",
        "name": "code_executor---shell_executor",
        "call_id": "c1",
        "arguments": {
            "command": "echo aaa"
        },
    })
    out = m.map({
        "type": "permission_resolved",
        "call_id": "c1",
        "tool_name": "code_executor---shell_executor",
        "tool_args": {
            "command": "echo aaa"
        },
        "state": "rejected",
    })
    assert [c.type for c in out] == ["step"]
    meta = out[0].meta
    # Folded into the terminal card (same as its ask), so the refused command
    # stays visible with a rejected badge.
    assert meta["kind"] == "terminal" and meta["code"] == "echo aaa"
    assert meta["state"] == "rejected"
    assert meta["call_id"] == "c1"  # replaces the pending ask in place
    assert meta["group"] == 1
    assert "request_id" not in meta
    # A deny somebody CLICKED carries no reason, so the card words it as a
    # rejection (see the timeout case below for the other half).
    assert "reason" not in meta


def test_turn_mapper_forwards_the_timeout_reason_onto_the_card():
    """An expired ask must be distinguishable from a refusal a person chose: both
    resolve to DENY, and "rejected" alone blames a decision nobody took. The
    runtime marks the timeout, and the mapper carries the mark to the card."""
    m = chat._TurnMapper("sid-3")
    out = m.map({
        "type": "permission_resolved",
        "call_id": "c1",
        "tool_name": "howtocook-mcp---whatToEat",
        "tool_args": {
            "people": 2
        },
        "state": "rejected",
        "reason": "timeout",
    })
    meta = out[0].meta
    assert meta["state"] == "rejected" and meta["reason"] == "timeout"


def test_attach_replay_keeps_a_timed_out_ask_labelled_as_timed_out():
    """Rejoining the turn (or reloading) must not downgrade an expired ask to a
    plain rejection: the reason is persisted with the decision, so the replayed
    card reads the same as the live one did."""
    m = chat._TurnMapper(
        "sid-5",
        resolved_permissions=[{
            "tool_name": "code_executor---shell_executor",
            "call_id": "c4",
            "state": "rejected",
            "reason": "timeout",
        }],
    )
    out = m.map({
        "type": "permission_request",
        "request_id": "req-9",
        "call_id": "c4",
        "tool_name": "code_executor---shell_executor",
        "tool_args": {
            "command": "echo aaa"
        },
    })
    meta = out[0].meta
    assert meta["kind"] == "terminal"
    assert meta["state"] == "rejected" and meta["reason"] == "timeout"


def test_history_permission_step_keeps_the_timeout_reason():
    """Same distinction after a full reload, where cards come from the session
    log rather than any live buffer."""
    from app.backends.ms_agent.sessions import _permission_step

    step = _permission_step({
        "tool_name": "howtocook-mcp---whatToEat",
        "arguments": {
            "people": 2
        },
        "state": "rejected",
        "reason": "timeout",
    })
    assert step is not None
    assert step.meta["state"] == "rejected"
    assert step.meta["reason"] == "timeout"

    clicked = _permission_step({
        "tool_name": "howtocook-mcp---whatToEat",
        "arguments": {
            "people": 2
        },
        "state": "rejected",
    })
    assert clicked is not None and "reason" not in clicked.meta


def test_turn_mapper_announced_rejection_uses_the_generic_card_when_not_inlined():
    m = chat._TurnMapper("sid-3")
    out = m.map({
        "type": "permission_resolved",
        "call_id": "c2",
        "tool_name": "howtocook-mcp---whatToEat",
        "tool_args": {
            "people": 2
        },
        "state": "rejected",
    })
    assert out[0].meta["kind"] == "authorization"
    assert out[0].meta["state"] == "rejected"
    assert "request_id" not in out[0].meta


def test_turn_mapper_maps_shell_permission_request_to_terminal_card():
    """A shell ask is hosted by its own TERMINAL card (command as a code block +
    Reject/Run), not by the generic "call tool" + JSON arguments card: the
    command is what the user judges. It still carries every authorization field,
    so the decision resolves from that same card."""
    m = chat._TurnMapper("sid-9")
    out = m.map({
        "type": "permission_request",
        "request_id": "req-2",
        "call_id": "c9",
        "tool_name": "code_executor---shell_executor",
        "tool_args": {
            "command": "brew install --cask flutter"
        },
    })
    assert [c.type for c in out] == ["step"]
    meta = out[0].meta
    assert meta["kind"] == "terminal"
    assert meta["code"] == "brew install --cask flutter"
    assert meta["state"] == "pending"
    assert meta["request_id"] == "req-2" and meta["session_id"] == "sid-9"
    # Kept so the frontend can still merge the tool's result into this card.
    assert meta["call_id"] == "c9"
    assert meta["tool_name"] == "code_executor---shell_executor"


def test_turn_mapper_maps_search_permission_request_to_search_card():
    """A web-search ask is hosted by the SEARCH card, carrying the query. Left on
    the generic "call tool" card, everything the user saw while the search ran was
    the raw `web_search---exa_search` tool name."""
    m = chat._TurnMapper("sid-7")
    out = m.map({
        "type": "permission_request",
        "request_id": "req-3",
        "call_id": "c8",
        "tool_name": "web_search---exa_search",
        "tool_args": {
            "query": "today's tech news"
        },
    })
    meta = out[0].meta
    assert meta["kind"] == "search" and meta["scope"] == "web"
    assert meta["query"] == "today's tech news"
    assert meta["state"] == "pending"
    assert meta["request_id"] == "req-3" and meta["call_id"] == "c8"


def test_attach_replay_of_running_search_keeps_the_searching_shape():
    """Refreshing mid-search: the attach replay hands back the RESOLVED ask
    (state=approved + a live request_id) — there is no `running` status on that
    frame. The search card keys its "searching …" row on exactly this shape, so
    the contract is locked here: approved + request_id + no result.
    """
    m = chat._TurnMapper(
        "sid-5",
        resolved_permissions=[{
            "tool_name": "web_search---exa_search",
            "call_id": "c4",
            "state": "approved",
        }],
    )
    out = m.map({
        "type": "permission_request",
        "request_id": "req-9",
        "call_id": "c4",
        "tool_name": "web_search---exa_search",
        "tool_args": {
            "query": "stock market"
        },
    })
    meta = out[0].meta
    assert meta["kind"] == "search" and meta["scope"] == "web"
    assert meta["state"] == "approved"
    assert meta["request_id"] == "req-9"
    assert meta["query"] == "stock market"
    assert "result" not in meta and meta.get("status") is None


def test_turn_mapper_maps_file_permission_request_to_the_file_card():
    """A file operation's ask is hosted by its own file card, carrying the path —
    that is what the user judges. On the generic "call tool" card all they saw was
    `file_system---write_file` plus a JSON blob."""
    m = chat._TurnMapper("sid-6")
    out = m.map({
        "type": "permission_request",
        "request_id": "req-7",
        "call_id": "c7",
        "tool_name": "file_system---write_file",
        "tool_args": {
            "path": "a.txt",
            "content": "hello"
        },
    })
    meta = out[0].meta
    assert meta["kind"] == "file_write" and meta["path"] == "a.txt"
    assert meta["state"] == "pending"
    assert meta["request_id"] == "req-7" and meta["call_id"] == "c7"
    # read_file / edit_file keep their own kinds too (distinct wording per op).
    assert chat._TurnMapper("s").map({
        "type": "permission_request",
        "tool_name": "file_system---read_file",
        "tool_args": {
            "path": "b.md"
        },
    })[0].meta["kind"] == "file_read"
    assert chat._TurnMapper("s").map({
        "type": "permission_request",
        "tool_name": "file_system---edit_file",
        "tool_args": {
            "path": "c.py"
        },
    })[0].meta["kind"] == "file_edit"


def test_turn_mapper_keeps_generic_card_for_other_permission_requests():
    """Only _AUTH_INLINE_KINDS fold in; an MCP tool still asks on the generic
    authorization card."""
    m = chat._TurnMapper("sid-7")
    out = m.map({
        "type": "permission_request",
        "request_id": "req-4",
        "tool_name": "howtocook-mcp---whatToEat",
        "tool_args": {
            "n": 1
        },
    })
    assert out[0].meta["kind"] == "authorization"


def test_turn_mapper_emits_standalone_step_for_toolcall_without_plan():
    m = chat._TurnMapper()
    m.map({
        "type": "tool_call_started",
        "name": "sh",
        "call_id": "c1",
        "arguments": {
            "a": 1
        }
    })
    out = m.map({"type": "tool_call_completed", "call_id": "c1", "name": "sh"})
    # No plan needed: the tool call is emitted as its own linear step, carrying
    # its full invocation (tool + arguments) and its call_id (so the frontend
    # replaces the live "running" card emitted on start).
    assert [c.type for c in out] == ["step"]
    assert out[0].meta == {
        "kind": "tool_call",
        "name": "sh",
        "tool": "sh",
        "arguments": {
            "a": 1
        },
        "source": "tool",
        "group": 1,
        "call_id": "c1",
    }


def test_running_card_emitted_on_start_and_flush_keeps_call_id():
    """tool_call_started emits a live 'running' card (immediate feedback for slow
    tools like web_search). If the turn is interrupted before completion, flush()
    emits the sealed card with the SAME call_id so the frontend flips the running
    card in place rather than leaving a stuck spinner."""
    m = chat._TurnMapper()
    run = m.map({
        "type": "tool_call_started",
        "name": "web_search---exa_search",
        "call_id": "c1",
        "arguments": {"query": "今天科技新闻"},
    })
    assert [c.type for c in run] == ["step"]
    assert run[0].meta["kind"] == "search"
    assert run[0].meta["status"] == "running"
    assert run[0].meta["call_id"] == "c1"
    assert run[0].meta["query"] == "今天科技新闻"

    flushed = m.flush()
    steps = [c for c in flushed if c.type == "step"]
    assert len(steps) == 1
    assert steps[0].meta["call_id"] == "c1"
    assert steps[0].meta["status"] == "error"


def test_tool_step_meta_splits_the_three_skills_tools():
    """The skills server exposes skills_list / skill_view / skill_manage — three
    unrelated actions. Only skill_view loads a skill, so only it may map to
    skill_load; the others used to borrow that same "load skill" card and read
    nonsensically (e.g. "load skill skills_list")."""
    meta = chat._tool_step_meta

    # skills_list: catalog listing, or a SEARCH when a query is given.
    assert meta("skills---skills_list", {}) == {
        "kind": "skill_list",
        "name": "skills---skills_list",
    }
    assert meta("skills---skills_list", {"query": "docker"}) == {
        "kind": "skill_list",
        "name": "skills---skills_list",
        "query": "docker",
    }

    # skill_view: the one that loads a skill. Reading one FILE inside the skill
    # says so in the display name.
    assert meta("skills---skill_view", {"skill_id": "docker-expert"}) == {
        "kind": "skill_load",
        "name": "docker-expert",
    }
    assert meta("skills---skill_view", {
        "skill_id": "docker-expert",
        "file_path": "scripts/build.py",
    }) == {
        "kind": "skill_load",
        "name": "docker-expert/scripts/build.py",
    }

    # skill_manage: create / edit / delete, distinguished by `action`.
    assert meta("skills---skill_manage", {
        "action": "create",
        "skill_id": "my-skill",
        "content": "...",
    }) == {
        "kind": "skill_manage",
        "name": "skills---skill_manage",
        "action": "create",
        "skill": "my-skill",
    }
    assert meta("skills---skill_manage", {
        "action": "delete",
        "skill_id": "my-skill",
    })["action"] == "delete"


def test_tool_step_meta_maps_full_taxonomy():
    """The `server---tool` taxonomy maps to specialized step kinds (matching on
    the full name, not the short leaf)."""
    meta = chat._tool_step_meta

    # code_executor -> terminal, carrying the command / code body.
    assert meta("code_executor---shell_executor", {"command": "ls -la"}) == {
        "kind": "terminal",
        "name": "code_executor---shell_executor",
        "code": "ls -la"
    }
    assert meta("code_executor---python_executor", {"code": "print(1)"}) == {
        "kind": "terminal",
        "name": "code_executor---python_executor",
        "code": "print(1)"
    }

    # web_search -> search (query); fetch_page -> browser (url).
    assert meta("web_search---tavily_search", {"query": "ai agents"}) == {
        "kind": "search",
        "name": "web_search---tavily_search",
        "query": "ai agents",
        "scope": "web"
    }
    assert meta("web_search---fetch_page", {"url": "http://x"}) == {
        "kind": "browser",
        "name": "web_search---fetch_page",
        "url": "http://x"
    }

    # file_system write vs edit -> DISTINCT kinds (a full-content write and an
    # in-place edit render as different cards).
    assert meta("file_system---write_file", {
        "path": "a.md",
        "content": "x"
    }) == {
        "kind": "file_write",
        "path": "a.md",
        "name": "file_system---write_file"
    }
    assert meta("file_system---edit_file", {
        "path": "a.md",
        "old_string": "x",
        "new_string": "y"
    }) == {
        "kind": "file_edit",
        "path": "a.md",
        "name": "file_system---edit_file"
    }

    # file_system grep/glob -> search over the workspace.
    assert meta("file_system---grep", {"pattern": "TODO"}) == {
        "kind": "search",
        "name": "file_system---grep",
        "query": "TODO",
        "scope": "files"
    }

    # unified_memory -> memory (action); memory_read implies a read.
    assert meta("unified_memory---memory", {
        "action": "add",
        "content": "x"
    }) == {
        "kind": "memory",
        "name": "unified_memory---memory",
        "action": "add"
    }
    assert meta("unified_memory---memory_read", {}) == {
        "kind": "memory",
        "name": "unified_memory---memory_read",
        "action": "read"
    }

    # Unknown / MCP tools -> the generic tool_call card by unified name.
    assert meta("my_mcp---do_thing", {"a": 1}) == {
        "kind": "tool_call",
        "name": "my_mcp---do_thing",
        # Non-builtin `server---tool` → an MCP call (UI: "call MCP").
        "source": "mcp"
    }
    # Plan machinery is still dropped.
    assert meta("todo_list---todo_write", {}) is None


def test_turn_mapper_flags_plan_touched_on_todo_write():
    """A completed todo_write leaves no step card, but flags the mapper so the
    loop's changed-files summary can include the session "plan.md"; a FAILED
    todo_write doesn't count (nothing was written)."""
    m = chat._TurnMapper()
    assert m.plan_touched is False
    m.map({
        "type": "tool_call_started",
        "name": "todo_list---todo_write",
        "call_id": "c1",
        "arguments": {}
    })
    assert m.map({
        "type": "tool_call_completed",
        "call_id": "c1",
        "name": "todo_list---todo_write"
    }) == []
    assert m.plan_touched is True

    failed = chat._TurnMapper()
    failed.map({
        "type": "tool_call_started",
        "name": "todo_list---todo_write",
        "call_id": "c2",
        "arguments": {}
    })
    failed.map({
        "type": "tool_call_completed",
        "call_id": "c2",
        "name": "todo_list---todo_write",
        "error": "boom"
    })
    assert failed.plan_touched is False


def test_changed_files_in_rows_includes_plan_write():
    """The drain-side derivation counts todo_write rows as "plan.md" alongside
    workspace write/edit paths (deduped, first-write order)."""
    from app.backends.ms_agent.sessions import changed_files_in_rows

    rows = [
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "todo_list---todo_write",
                    "arguments": {
                        "todos": []
                    }
                },
                {
                    "id": "c2",
                    "tool_name": "file_system---edit_file",
                    "arguments": {
                        "path": "a.md"
                    }
                },
            ]
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c3",
                    "tool_name": "todo_list---todo_write",  # dup → once
                    "arguments": {
                        "todos": []
                    }
                },
            ]
        },
    ]
    rows.extend({"role": "tool", "tool_call_id": call_id, "content": "ok"}
                for call_id in ("c1", "c2", "c3"))
    assert changed_files_in_rows(rows) == ["plan.md", "a.md"]


def test_changed_files_excludes_out_of_workspace_and_custom_plan(tmp_path):
    """With a workspace root, a write that resolves OUTSIDE the workspace (the
    model copying its plan into the session dir via ``..``) and a plan file
    under a NON-plan.md name (identified by the todo tool's own render report —
    no filename heuristic) are both kept out of the summary; real in-workspace
    deliverables stay, workspace-relative."""
    from app.backends.ms_agent.sessions import changed_files_in_rows

    ws = str(tmp_path)
    rows = [
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "todo_list---todo_write",
                    "arguments": {
                        "todos": []
                    }
                },
            ]
        },
        # model renders the plan markdown into the workspace under a custom name
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c2",
                    "tool_name": "todo_list---todo_render_md",
                    "arguments": {
                        "path": "roadmap_plan.md"
                    }
                },
            ]
        },
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": "OK: rendered plan markdown to roadmap_plan.md"
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                # a genuine workspace deliverable
                {
                    "id": "c3",
                    "tool_name": "file_system---write_file",
                    "arguments": {
                        "path": "report.txt"
                    }
                },
                # model copies the plan into the session dir (outside ws via ..)
                {
                    "id": "c4",
                    "tool_name": "file_system---write_file",
                    "arguments": {
                        "path": "../sess/plan_copy.md"
                    }
                },
                # model rewrites the custom-named plan the render produced: matches
                # a reported plan path -> excluded (not a deliverable)
                {
                    "id": "c5",
                    "tool_name": "file_system---edit_file",
                    "arguments": {
                        "path": "roadmap_plan.md"
                    }
                },
            ]
        },
    ]
    rows.extend({"role": "tool", "tool_call_id": call_id, "content": "ok"}
                for call_id in ("c1", "c3", "c4", "c5"))
    got = changed_files_in_rows(rows, ws)
    assert "report.txt" in got
    assert "roadmap_plan.md" not in got  # custom-named plan, by tool report
    assert not any("plan_copy.md" in p for p in got)  # out-of-ws write
    assert not any(".." in p for p in got)  # no escapes leak through
    assert "plan.md" in got  # the reserved plan marker still present


def test_plan_paths_and_latest_rendered_md(tmp_path):
    """plan_paths_in_rows collects plan locations from todo reports (write's
    plan_path + its .md twin, render targets) and loop_end plan_file;
    latest_rendered_plan_md returns the last rendered markdown target."""
    from app.backends.ms_agent.sessions import (
        latest_rendered_plan_md,
        plan_paths_in_rows,
    )

    ws = str(tmp_path)
    rows = [
        {
            "role": "tool",
            "content": '{"status":"ok","plan_path":"plan.json"}'
        },
        {
            "role": "tool",
            "content": "OK: rendered plan markdown to a_plan.md"
        },
        {
            "role": "tool",
            "content": "OK: rendered plan markdown to b_plan.md"
        },
        {
            "_type": "loop_end",
            "plan_file": str(tmp_path / "sess" / "x.md")
        },
    ]
    paths = plan_paths_in_rows(rows, ws)
    assert os.path.join(ws, "plan.json") in paths
    assert os.path.join(ws, "plan.md") in paths  # .json twin
    assert os.path.join(ws, "a_plan.md") in paths
    assert os.path.join(ws, "b_plan.md") in paths
    assert os.path.normpath(str(tmp_path / "sess" / "x.md")) in paths
    assert latest_rendered_plan_md(rows, ws) == os.path.join(ws, "b_plan.md")


def test_mapper_render_md_marks_plan_and_records_report():
    """A live todo_render_md completion flags plan_touched and stashes its
    rendered target (raw), so loop end points plan_file at the fresh markdown
    and keeps that file out of the changed-files summary — regardless of name."""
    m = chat._TurnMapper()
    m.map({
        "type": "tool_call_started",
        "name": "todo_list---todo_render_md",
        "call_id": "c1",
        "arguments": {
            "path": "custom_plan.md"
        }
    })
    out = m.map({
        "type": "tool_call_completed",
        "call_id": "c1",
        "name": "todo_list---todo_render_md",
        "result": "OK: rendered plan markdown to custom_plan.md"
    })
    assert out == []  # plan machinery emits no step card
    assert m.plan_touched is True
    assert m.plan_reports == ["custom_plan.md"]
    assert m.latest_plan_md_report == "custom_plan.md"


def test_tool_step_surfaces_duration_ms():
    """The SDK's per-tool duration_s is surfaced on the step meta as duration_ms
    (live), independent of the tool's card kind."""
    m = chat._TurnMapper()
    m.map({
        "type": "tool_call_started",
        "name": "code_executor---shell_executor",
        "call_id": "c1",
        "arguments": {
            "command": "ls"
        }
    })
    out = m.map({
        "type": "tool_call_completed",
        "call_id": "c1",
        "name": "code_executor---shell_executor",
        "result": "ok",
        "duration_s": 1.18
    })
    assert out[0].meta["kind"] == "terminal"
    assert out[0].meta["duration_ms"] == 1180


def test_reconstruct_preserves_text_tool_text_order():
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "hi"
        },
        {
            "role": "assistant",
            "content": "before"
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "file_system---read_file",
                    "arguments": '{"path": "a.md"}'
                },
            ]
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "file body"
        },
        {
            "role": "assistant",
            "content": "after"
        },
    ]
    msgs = _reconstruct(rows)
    assert [m.role for m in msgs] == ["user", "assistant"]
    parts = msgs[1].parts
    # text "before" -> step (file_read) -> text "after", in stream order.
    assert [p.kind for p in parts] == ["text", "step", "text"]
    assert parts[0].text == "before" and parts[2].text == "after"
    step = parts[1].step
    assert step.kind == "file_read"
    # Full invocation is carried so the detail drawer shows tool + args + result.
    assert step.meta["tool"] == "file_system---read_file"
    assert step.meta["arguments"] == {"path": "a.md"}
    assert step.meta["result"] == "file body"
    # content stays the joined answer text for fallback consumers.
    assert msgs[1].content == "before\n\nafter"


def test_reconstruct_surfaces_errors_and_failed_steps():
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "hi",
            "seq": 0
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "file_system---read_file",
                    "arguments": '{"path": "x.md"}'
                },
            ],
            "seq":
            1
        },
        # failed tool result -> marks its step; API/turn error -> a part of
        # the SAME turn (flushing it as its own message closed the turn before
        # its loop_end marker arrived, dropping the turn's duration on replay).
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "no such file",
            "is_error": True,
            "seq": 2
        },
        {
            "_type": "error",
            "message": "APIError: 500",
            "recoverable": False,
            "seq": 3
        },
        {
            "_type": "loop_end",
            "duration_ms": 4200,
            "seq": 4
        },
    ]
    msgs = _reconstruct(rows)

    assert [m.role for m in msgs] == ["user", "assistant"]
    step = msgs[1].parts[0].step
    # A failed file op KEEPS its file kind (the card renders the accordion with
    # arguments + error itself). It used to be re-kinded to `tool_call` to get
    # that accordion, which replayed as "call tool file_system---read_file" while
    # the live stream showed the file.
    assert step.kind == "file_read" and step.meta["status"] == "error"
    assert step.meta["error"] == "no such file"
    error_parts = [p for p in msgs[1].parts if p.kind == "error"]
    assert len(error_parts) == 1 and error_parts[0].recoverable is False
    assert "APIError: 500" in error_parts[0].text
    # The loop_end lands after the error record; accumulating (not flushing)
    # is what lets the errored turn keep its wall-clock duration on replay.
    assert msgs[1].duration_ms == 4200


def test_reconstruct_replays_reasoning_and_skips_compacted_rows():
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "hi",
            "seq": 0
        },
        # Persisted reasoning replays as a thought part before the answer.
        {
            "role": "assistant",
            "content": "answer",
            "reasoning_content": "chain of thought",
            "seq": 1
        },
        # Compaction re-appends of earlier rows (the squeezed LLM view + the
        # synthetic summary) must not duplicate the timeline.
        {
            "role": "user",
            "content": "[Conversation Summary] ...",
            "_source": "compaction",
            "seq": 2
        },
        {
            "role": "assistant",
            "content": "answer",
            "_source": "compaction",
            "seq": 3
        },
    ]
    msgs = _reconstruct(rows)
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert [p.kind for p in msgs[1].parts] == ["thought", "text"]
    assert msgs[1].parts[0].text == "chain of thought"
    assert msgs[1].content == "answer"


def test_reconstruct_replays_permission_and_durations():
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "write it",
            "seq": 0
        },
        # A restricted-mode authorization (persisted _type=permission), replayed
        # as a resolved auth card in the assistant turn.
        {
            "_type": "permission",
            "tool_name": "file_system---write_file",
            "arguments": {
                "path": "a.md"
            },
            "state": "approved",
            "seq": 1
        },
        {
            "role":
            "assistant",
            "reasoning_content":
            "let me write",
            "reasoning_duration":
            4,
            "tool_calls": [{
                "id": "c1",
                "tool_name": "file_system---write_file",
                "arguments": '{"path": "a.md"}'
            }],
            "seq":
            2
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "ok",
            "duration_ms": 1180,
            "seq": 3
        },
    ]
    msgs = _reconstruct(rows)
    assert [m.role for m in msgs] == ["user", "assistant"]
    kinds = [p.kind for p in msgs[1].parts]
    # The permission row persists eagerly (seq=1, before the round-boundary
    # assistant/tool rows) and must be MATCHED to the call it gated (the dict args
    # vs the tool_call's JSON-string args — exercises _perm_key normalization).
    # A file ask lives on the file card itself now, so an APPROVED one replays as
    # nothing: its tool step below already shows the same path. Had the match
    # failed, the card would have flushed at turn end as a third part.
    assert kinds == ["thought", "step"]
    assert msgs[1].parts[0].duration == 4
    tool_step = msgs[1].parts[1].step
    assert tool_step.kind == "file_write" and tool_step.meta[
        "duration_ms"] == 1180


def test_reconstruct_pairs_each_permission_with_its_tool_step():
    """Two gated calls in one turn: each auth card sits immediately before the
    tool step it authorized (FIFO match on tool+args), so a rejected write and
    its errored result render adjacent — the case the frontend merges."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "write two files",
            "seq": 0
        },
        {
            "_type": "permission",
            "tool_name": "file_system---write_file",
            "arguments": {
                "path": "a.md"
            },
            "state": "approved",
            "seq": 1
        },
        {
            "_type": "permission",
            "tool_name": "file_system---write_file",
            "arguments": {
                "path": "b.md"
            },
            "state": "rejected",
            "seq": 2
        },
        {
            "role":
            "assistant",
            "reasoning_content":
            "writing",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "file_system---write_file",
                    "arguments": {
                        "path": "a.md"
                    }
                },
                {
                    "id": "c2",
                    "tool_name": "file_system---write_file",
                    "arguments": {
                        "path": "b.md"
                    }
                },
            ],
            "seq":
            3
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "ok",
            "seq": 4
        },
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": "Tool call denied",
            "is_error": True,
            "seq": 5
        },
    ]
    parts = _reconstruct(rows)[1].parts
    kinds = [(p.kind, (p.step.kind if p.kind == "step" else None),
              (p.step.meta.get("state") or p.step.meta.get("status")
               if p.kind == "step" else None)) for p in parts]
    # thought, then a.md's write (its APPROVED ask card is dropped — a file ask
    # rides the file card, so the step itself tells the story), then b.md's
    # REFUSED ask, which keeps its card at the call's original position while its
    # denied tool step is dropped by _history_step (showing both duplicated the
    # rejection).
    assert kinds == [
        ("thought", None, None),
        ("step", "file_write", None),
        ("step", "file_write", "rejected"),
    ]


def test_reconstruct_replays_shell_permission_as_terminal_card():
    """History mirrors the live shape for shell asks: a REJECTED command replays
    as its terminal card (code + rejected state) while its denied tool step is
    dropped; an APPROVED one drops the ask card instead, since the replayed
    terminal tool step already shows the same command — exactly what the live
    stream ends up with once the result replaces the ask in place."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "run them",
            "seq": 0
        },
        {
            "_type": "permission",
            "tool_name": "code_executor---shell_executor",
            "arguments": {
                "command": "ls"
            },
            "state": "approved",
            "seq": 1
        },
        {
            "_type": "permission",
            "tool_name": "code_executor---shell_executor",
            "arguments": {
                "command": "rm -rf /"
            },
            "state": "rejected",
            "seq": 2
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "code_executor---shell_executor",
                    "arguments": {
                        "command": "ls"
                    }
                },
                {
                    "id": "c2",
                    "tool_name": "code_executor---shell_executor",
                    "arguments": {
                        "command": "rm -rf /"
                    }
                },
            ],
            "seq":
            3
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "a.md",
            "seq": 4
        },
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": "Tool call denied",
            "is_error": True,
            "seq": 5
        },
    ]
    parts = _reconstruct(rows)[1].parts
    steps = [p.step for p in parts if p.kind == "step"]
    assert [s.kind for s in steps] == ["terminal", "terminal"]
    # Approved: only the tool step (no duplicate ask card above it).
    assert steps[0].meta["code"] == "ls" and "state" not in steps[0].meta
    # Rejected: the ask card itself, carrying the command it refused.
    assert steps[1].meta["code"] == "rm -rf /"
    assert steps[1].meta["state"] == "rejected"


def test_reconstruct_unmatched_permission_still_renders():
    """An auth record with no matching tool step (unusual) is not dropped — it
    flushes at turn end so the decision stays visible."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "hi",
            "seq": 0
        },
        {
            "_type": "permission",
            "tool_name": "some---tool",
            "arguments": {
                "x": 1
            },
            "state": "approved",
            "seq": 1
        },
        {
            "role": "assistant",
            "content": "done",
            "seq": 2
        },
    ]
    parts = _reconstruct(rows)[1].parts
    assert any(p.kind == "step" and p.step.kind == "authorization"
               for p in parts)


def test_reconstruct_pairs_permission_by_call_id_exactly():
    """Two IDENTICAL (tool+args) calls in one round with opposite outcomes: the
    call_id link pairs each auth card to its true call — the corner args-FIFO
    can't disambiguate. Permission ask-order is reversed vs the tool_calls array
    (parallel scheduling) to prove ordering-independence."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "twice",
            "seq": 0
        },
        # asks recorded in the OPPOSITE order to the tool_calls array below
        {
            "_type": "permission",
            "tool_name": "file_system---write_file",
            "arguments": {
                "path": "a.md"
            },
            "state": "rejected",
            "call_id": "c2",
            "seq": 1
        },
        {
            "_type": "permission",
            "tool_name": "file_system---write_file",
            "arguments": {
                "path": "a.md"
            },
            "state": "approved",
            "call_id": "c1",
            "seq": 2
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "file_system---write_file",
                    "arguments": {
                        "path": "a.md"
                    }
                },
                {
                    "id": "c2",
                    "tool_name": "file_system---write_file",
                    "arguments": {
                        "path": "a.md"
                    }
                },
            ],
            "seq":
            3
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "ok",
            "seq": 4
        },
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": "denied",
            "is_error": True,
            "seq": 5
        },
    ]
    parts = _reconstruct(rows)[1].parts
    steps = [(p.step.kind, p.step.meta.get("state"), p.step.meta.get("result"))
             for p in parts if p.kind == "step"]
    # c1 (first in the array) was approved — a file ask rides the file card, so the
    # approved one drops and its successful step shows. c2 was rejected — its card
    # survives at c2's position while its denied step drops. Pairing by ARGS/order
    # instead of call_id would swap them, putting the rejected card first.
    assert steps == [
        ("file_write", None, "ok"),
        ("file_write", "rejected", None),
    ]


def test_reconstruct_populates_changed_files():
    """A turn's write/edit tool_calls populate the assistant message's
    changed_files (deduped, first-write order) for the loop summary; a
    todo_write contributes the session plan file ("plan.md")."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "build",
            "seq": 0
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "file_system---write_file",
                    "arguments": {
                        "path": "index.html"
                    }
                },
                {
                    "id": "c2",
                    "tool_name": "file_system---edit_file",
                    "arguments": {
                        "path": "style.css"
                    }
                },
                {
                    "id": "c3",
                    "tool_name": "file_system---write_file",
                    "arguments": {
                        "path": "index.html"
                    }
                },  # dup → once
                {
                    "id": "c4",
                    "tool_name": "file_system---read_file",
                    "arguments": {
                        "path": "notes.txt"
                    }
                },  # read → excluded
                {
                    "id": "c5",
                    "tool_name": "todo_list---todo_write",
                    "arguments": {
                        "todos": []
                    }
                },  # plan write → "plan.md"
            ],
            "seq":
            1
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "ok",
            "seq": 2
        },
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": "ok",
            "seq": 3
        },
        {
            "role": "tool",
            "tool_call_id": "c3",
            "content": "ok",
            "seq": 4
        },
        {
            "role": "tool",
            "tool_call_id": "c4",
            "content": "text",
            "seq": 5
        },
        {
            "role": "tool",
            "tool_call_id": "c5",
            "content": "ok",
            "seq": 6
        },
        {
            "role": "assistant",
            "content": "done",
            "seq": 7
        },
    ]
    msg = _reconstruct(rows)[1]
    assert msg.changed_files == ["index.html", "style.css", "plan.md"]


def test_reconstruct_reads_loop_end_duration():
    """A persisted loop_end marker supplies the turn's duration_ms on replay
    (changed_files stays derived from the tool_calls). Its seq lands after the
    turn's rows, before the next user row."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "build",
            "seq": 0
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "file_system---write_file",
                    "arguments": {
                        "path": "a.py"
                    }
                },
            ],
            "seq":
            1
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "ok",
            "seq": 2
        },
        {
            "role": "assistant",
            "content": "done",
            "seq": 3
        },
        {
            "_type": "loop_end",
            "duration_ms": 8142,
            "changed_files": ["a.py"],
            "seq": 4
        },
    ]
    msg = _reconstruct(rows)[1]
    assert msg.duration_ms == 8142
    assert msg.changed_files == ["a.py"]  # derived, matches the marker
    assert msg.plan_file is None  # no plan write this turn


def test_reconstruct_reads_loop_end_plan_file():
    """A loop_end marker carrying ``plan_file`` (turn rewrote the todo list)
    surfaces it on the assistant message, alongside the derived "plan.md"
    changed-files entry — the frontend keys the plan chip off these."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "plan it",
            "seq": 0
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "todo_list---todo_write",
                    "arguments": {
                        "todos": []
                    }
                },
            ],
            "seq":
            1
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "ok",
            "seq": 2
        },
        {
            "role": "assistant",
            "content": "done",
            "seq": 3
        },
        {
            "_type": "loop_end",
            "duration_ms": 900,
            "changed_files": ["plan.md"],
            "plan_file":
            "/home/u/.ms_agent_webui/projects/p/sessions/s/plan.md",
            "seq": 4
        },
    ]
    msg = _reconstruct(rows)[1]
    assert msg.changed_files == ["plan.md"]
    assert msg.plan_file == "/home/u/.ms_agent_webui/projects/p/sessions/s/plan.md"


def test_plan_md_path_resolution():
    """_plan_md_path mirrors the todo tool's join: an absolute configured
    plan_md_filename wins outright; a relative one lands under output_dir;
    unresolvable configs return None."""

    def rt_with(plan_md, output_dir):
        tool = type("T", (), {"plan_md_filename": plan_md})()
        tools = type("Ts", (), {"todo_list": tool})()
        cfg = type("C", (), {"tools": tools, "output_dir": output_dir})()
        agent = type("A", (), {"config": cfg})()
        return type("R", (), {"agent": agent})()

    assert chat._plan_md_path(rt_with("/abs/sessions/s1/plan.md",
                                      "/ws")) == "/abs/sessions/s1/plan.md"
    assert chat._plan_md_path(rt_with("plan.md", "/ws")) == "/ws/plan.md"
    assert chat._plan_md_path(rt_with("", "")) is None


def test_plan_md_path_prefers_canonical_over_render_target():
    """The canonical configured plan.md (what todo_write maintains and GET /plan
    serves) is the plan_file pointer; a todo_render_md target is only a fallback
    when the config can't be resolved — a render to a custom name does NOT
    hijack the pointer away from the canonical plan."""

    def rt_with(plan_md, output_dir, ws=None):
        tool = type("T", (), {"plan_md_filename": plan_md})()
        tools = type("Ts", (), {"todo_list": tool})()
        cfg = type("C", (), {"tools": tools, "output_dir": output_dir})()
        agent = type("A", (), {"config": cfg})()
        project = type("P", (), {"path": ws})() if ws else None
        return type("R", (), {"agent": agent, "project": project})()

    # Config resolvable -> canonical wins, render target ignored.
    rt = rt_with("/abs/sessions/s1/plan.md", "/ws", ws="/ws")
    assert chat._plan_md_path(rt,
                              "custom_plan.md") == "/abs/sessions/s1/plan.md"
    # Config unresolvable -> fall back to the render target (resolved vs ws).
    rt2 = rt_with("", "", ws="/ws")
    assert chat._plan_md_path(rt2, "custom_plan.md") == "/ws/custom_plan.md"


def test_reconstruct_no_loop_end_leaves_duration_none():
    """Turns predating the marker still reconstruct; duration_ms is just None."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "hi",
            "seq": 0
        },
        {
            "role": "assistant",
            "content": "hello",
            "seq": 1
        },
    ]
    assert _reconstruct(rows)[1].duration_ms is None


def test_reconstruct_rebuilds_plan_from_todo_write():
    """A persisted todo_list---todo_write becomes a `tasks` plan part (like the
    live plan_updated event), not a dropped step; its result carries the merged
    plan and statuses map to the frontend task states."""
    from app.backends.ms_agent.sessions import _reconstruct

    result = json.dumps({
        "status":
        "ok",
        "todos": [
            {
                "content": "step one",
                "id": "T1",
                "status": "completed"
            },
            {
                "content": "step two",
                "id": "T2",
                "status": "in_progress"
            },
            {
                "content": "step three",
                "id": "T3",
                "status": "pending"
            },
        ]
    })
    rows = [
        {
            "role": "user",
            "content": "plan it",
            "seq": 0
        },
        {
            "role":
            "assistant",
            "content":
            "working",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "todo_list---todo_write",
                    "arguments": '{"todos": []}'
                },
            ],
            "seq":
            1
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": result,
            "seq": 2
        },
        # A non-plan todo tool (render) is still dropped, not a step.
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c2",
                    "tool_name": "todo_list---todo_render_md",
                    "arguments": "{}"
                },
            ],
            "seq":
            3
        },
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": "OK",
            "seq": 4
        },
        {
            "role": "assistant",
            "content": "done",
            "seq": 5
        },
    ]
    msgs = _reconstruct(rows)
    assert [m.role for m in msgs] == ["user", "assistant"]
    parts = msgs[1].parts
    # The tool-call row's real narration ("working") replays as a text part
    # (only the SDK's 'Let me do a tool calling.' filler is dropped); the plan
    # appears once, in stream order, before the final answer.
    assert [p.kind for p in parts] == ["text", "tasks", "text"]
    assert parts[0].text == "working"
    tasks = parts[1].tasks
    assert [(t.id, t.label, t.status) for t in tasks] == [
        ("0", "step one", "done"),
        ("1", "step two", "running"),
        ("2", "step three", "pending"),
    ]
    assert parts[2].text == "done"


def test_reconstruct_appends_plan_snapshot_per_write():
    """Each todo write appends its OWN `tasks` snapshot at that point in the
    timeline (mirrors the live stream: the conversation shows the plan's state
    per update; the composer's pinned panel is the live/merged view)."""
    from app.backends.ms_agent.sessions import _reconstruct

    r1 = json.dumps({"todos": [{"content": "a", "status": "pending"}]})
    r2 = json.dumps({
        "todos": [{
            "content": "a",
            "status": "completed"
        }, {
            "content": "b",
            "status": "pending"
        }]
    })
    rows = [
        {
            "role": "user",
            "content": "go",
            "seq": 0
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "todo_list---todo_write",
                    "arguments": "{}"
                },
            ],
            "seq":
            1
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": r1,
            "seq": 2
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c2",
                    "tool_name": "todo_list---todo_write",
                    "arguments": "{}"
                },
            ],
            "seq":
            3
        },
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": r2,
            "seq": 4
        },
    ]
    msgs = _reconstruct(rows)
    assert [p.kind for p in msgs[1].parts] == ["tasks", "tasks"]
    # First snapshot: the plan as it was at the first write.
    assert [(t.label, t.status) for t in msgs[1].parts[0].tasks] == [
        ("a", "pending"),
    ]
    # Second snapshot: the updated plan (row a done, row b added).
    assert [(t.label, t.status) for t in msgs[1].parts[1].tasks] == [
        ("a", "done"),
        ("b", "pending"),
    ]


@pytest.fixture
async def live_runtime_registry(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.backends.ms_agent import common, session_models, tool_settings

    project = SimpleNamespace(id='runtime-project', path=str(tmp_path / 'project'))
    session = SimpleNamespace(id='runtime-session')
    snapshot = session_models.ModelSnapshot(('offline', 'model'), {}, {})
    reg = rt_mod.RuntimeRegistry()
    built = []

    async def run(*args, **kwargs):
        async def events():
            await asyncio.Event().wait()
            yield None
        return events()

    def build(*args, **kwargs):
        agent = SimpleNamespace(run=run, cleanup_tools=AsyncMock())
        built.append(agent)
        return agent

    monkeypatch.setattr(rt_mod, 'build_agent', build)
    monkeypatch.setattr(session_models, 'prepare', lambda p, s: (s, snapshot))
    monkeypatch.setattr(common, 'resolve_project', lambda pid: project)
    monkeypatch.setattr(tool_settings, 'ensure_tool_settings', lambda root: None)
    monkeypatch.setattr(reg, '_ensure_sweeper', lambda: None)
    monkeypatch.setattr(reg, '_resolve_mcp', AsyncMock(return_value={}))
    monkeypatch.setattr(reg, '_release_project_memory', AsyncMock())
    monkeypatch.setattr(chat, 'registry', reg)
    yield reg, project, session, built
    for sid in list(reg._runtimes):
        await reg.close(sid)


async def _wait_for_runtime_waiters(rt, count):
    for _ in range(100):
        waiters = rt.turn_lock._waiters or ()
        if sum(not waiter.done() for waiter in waiters) == count:
            return
        await asyncio.sleep(0)
    raise AssertionError('runtime waiters did not arrive')


@pytest.mark.parametrize('phase', ['conversations', 'runtime', 'memory'])
@pytest.mark.parametrize('cancellations', [0, 1, 2])
@pytest.mark.parametrize('failure', [None, RuntimeError, asyncio.CancelledError])
async def test_close_all_drains_entire_runtime_batch_before_propagating(
        live_runtime_registry, monkeypatch, phase, cancellations, failure):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.backends.ms_agent import conversations
    from ms_agent.memory.memory_manager import SharedMemoryManager

    reg, project, session, built = live_runtime_registry
    owners = [await reg.get(project, SimpleNamespace(id=f'batch-{i}')) for i in range(3)]
    entered, release = asyncio.Event(), asyncio.Event()
    original_conversations_close = conversations.close_all
    async def close_conversations():
        await original_conversations_close()
        if phase == 'conversations':
            entered.set()
            await release.wait()
    monkeypatch.setattr(conversations, 'close_all', close_conversations)
    original_aclose = owners[0].aclose
    async def aclose():
        await original_aclose()
        if phase == 'runtime':
            entered.set()
            await release.wait()
        if failure is not None:
            raise failure('fixture runtime cleanup failed')
    monkeypatch.setattr(owners[0], 'aclose', AsyncMock(side_effect=aclose))
    async def close_memory(path):
        assert not reg._runtimes
        if phase == 'memory':
            entered.set()
            await release.wait()
        return 1
    memory = AsyncMock(side_effect=close_memory)
    monkeypatch.setattr(SharedMemoryManager, 'close_matching', memory)
    monkeypatch.setattr(reg, '_release_project_memory',
                        rt_mod.RuntimeRegistry._release_project_memory.__get__(reg))
    closing = asyncio.create_task(reg.close_all())
    replacement = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if phase != 'conversations':
            assert reg._create_lock.locked()
            replacement = asyncio.create_task(reg.get(project, session))
        for _ in range(cancellations):
            closing.cancel()
            await asyncio.sleep(0)
            assert not closing.done()
            if replacement is not None:
                assert not replacement.done() and reg._create_lock.locked()
        release.set()
        if cancellations:
            with pytest.raises(asyncio.CancelledError):
                await closing
        elif failure is not None:
            with pytest.raises(failure):
                await closing
        else:
            await closing
        assert all(rt.run_task.done() and rt.turn_lock.retired for rt in owners)
        for rt in owners:
            rt.agent.cleanup_tools.assert_awaited_once()
            assert reg.peek_exact(rt.session.id) is None
        memory.assert_awaited_once()
        assert reg._starting == {}
        if replacement is not None:
            fresh = await asyncio.wait_for(replacement, 2)
            assert reg.peek_exact(session.id) is fresh and not fresh.turn_lock.retired
        else:
            assert reg._runtimes == {}
        assert not reg._create_lock.locked()
    finally:
        release.set()
        await asyncio.gather(closing, *([replacement] if replacement is not None else []),
                             return_exceptions=True)


@pytest.mark.parametrize('cancellations', [0, 1, 2])
async def test_direct_interrupt_owns_wait_for_creation_lock(live_runtime_registry, monkeypatch, cancellations):
    from unittest.mock import Mock

    reg, project, session, _ = live_runtime_registry
    old = await reg.get(project, session)
    await old.turn_lock.acquire()
    entered, release = asyncio.Event(), asyncio.Event()
    async def cleanup():
        entered.set()
        await release.wait()
    old.agent.cleanup_tools.side_effect = cleanup
    sealed = Mock()
    def seal(rt):
        assert rt is old and old.run_task.done() and reg._create_lock.locked()
        sealed(rt)
    monkeypatch.setattr(chat, '_seal_interrupted_turn', seal)
    await reg._create_lock.acquire()
    stopping = asyncio.create_task(reg.interrupt(session.id))
    next_message = None
    try:
        for _ in range(100):
            if any(not waiter.done() for waiter in reg._create_lock._waiters or ()):
                break
            await asyncio.sleep(0)
        else:
            pytest.fail('Interrupt did not wait for the real creation lock')
        for _ in range(cancellations):
            stopping.cancel()
            await asyncio.sleep(0)
            assert not stopping.done() and not old.run_task.done()
            assert reg.peek_exact(session.id) is old
        reg._create_lock.release()
        await asyncio.wait_for(entered.wait(), 2)
        assert old.run_task.done() and old.explicit_stop_turn is old.sink._events
        next_message = asyncio.create_task(reg.get(project, session))
        for _ in range(cancellations):
            stopping.cancel()
            await asyncio.sleep(0)
            assert not stopping.done() and not next_message.done()
            assert reg._create_lock.locked()
        release.set()
        if cancellations:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(stopping, 2)
        else:
            assert await asyncio.wait_for(stopping, 2)
        fresh = await asyncio.wait_for(next_message, 2)
        assert fresh is not old and fresh.explicit_stop_turn is None
        sealed.assert_called_once_with(old)
        assert not reg._create_lock.locked()
    finally:
        release.set()
        if reg._create_lock.locked() and not entered.is_set():
            reg._create_lock.release()
        await asyncio.gather(stopping, *([next_message] if next_message else []), return_exceptions=True)


async def test_flagged_live_runtime_retires_without_releasing_another_turn(live_runtime_registry):
    reg, project, session, built = live_runtime_registry
    old = await reg.get(project, session)
    await old.turn_lock.acquire()
    acquired = []

    async def turn():
        rt = await chat._acquire_live_runtime(project, session)
        assert reg.peek_exact(session.id) is rt
        assert rt is not old and rt.turn_lock.locked()
        acquired.append(rt)
        rt.turn_lock.release()

    tasks = [asyncio.create_task(turn()) for _ in range(4)]
    await _wait_for_runtime_waiters(old, 4)
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    assert old.turn_lock.locked()
    old.needs_rebuild = True
    old.turn_lock.release()
    await asyncio.wait_for(asyncio.gather(*tasks[1:]), 2)
    assert len(built) == 2 and len(acquired) == 3
    assert all(rt is acquired[0] for rt in acquired)
    assert old.turn_lock.retired and not old.turn_lock.locked()
    assert old.run_task.done()
    old.agent.cleanup_tools.assert_awaited_once()


async def test_pop_before_close_cannot_admit_the_unmapped_driver(live_runtime_registry, monkeypatch):
    reg, project, session, built = live_runtime_registry
    old = await reg.get(project, session)
    await old.turn_lock.acquire()
    queued = asyncio.create_task(chat._acquire_live_runtime(project, session))
    await _wait_for_runtime_waiters(old, 1)
    closing, release = asyncio.Event(), asyncio.Event()

    close_runtime = reg._close_runtime
    async def cleanup(rt):
        closing.set()
        await release.wait()
        await close_runtime(rt)

    monkeypatch.setattr(reg, '_close_runtime', cleanup)
    discard = asyncio.create_task(reg._discard_project(project.id))
    old.turn_lock.release()
    try:
        await asyncio.wait_for(closing.wait(), 2)
        assert reg.peek_exact(session.id) is None
        assert not old.run_task.done() and not old.turn_lock.retired
        assert not queued.done() and len(built) == 1
        release.set()
        assert await asyncio.wait_for(discard, 2) == 1
        rt = await asyncio.wait_for(queued, 2)
        assert rt is not old and reg.peek_exact(session.id) is rt
        rt.turn_lock.release()
        assert old.run_task.done()
    finally:
        release.set()
        await asyncio.gather(discard, queued, return_exceptions=True)


@pytest.mark.parametrize('retirement', ['interrupt', 'timeout'])
async def test_live_runtime_waiters_recover_after_retirement(live_runtime_registry, monkeypatch, retirement):
    reg, project, session, built = live_runtime_registry
    old = await reg.get(project, session)
    await old.turn_lock.acquire()
    if retirement == 'timeout':
        monkeypatch.setattr(chat, '_LOCK_ACQUIRE_TIMEOUT', .02)
    acquired = []

    async def turn():
        rt = await chat._acquire_live_runtime(project, session)
        assert rt is not old and reg.peek_exact(session.id) is rt
        acquired.append(rt)
        rt.turn_lock.release()

    tasks = [asyncio.create_task(turn()) for _ in range(3)]
    await _wait_for_runtime_waiters(old, 3)
    if retirement == 'interrupt':
        assert await reg.interrupt(session.id)
    await asyncio.wait_for(asyncio.gather(*tasks), 2)
    assert len(built) == 2 and len(acquired) == 3
    assert old.run_task.done() and old.turn_lock.retired
    old.turn_lock.release()
    assert not acquired[0].turn_lock.locked()
    with pytest.raises(rt_mod.RuntimeRetired):
        await old.turn_lock.acquire()


async def test_timeout_of_old_runtime_does_not_close_its_replacement(live_runtime_registry, monkeypatch):
    reg, project, session, built = live_runtime_registry
    old = await reg.get(project, session)
    await old.turn_lock.acquire()
    monkeypatch.setattr(chat, '_LOCK_ACQUIRE_TIMEOUT', .02)
    queued = asyncio.create_task(chat._acquire_live_runtime(project, session))
    await _wait_for_runtime_waiters(old, 1)
    from app.backends.ms_agent.session_models import ModelSnapshot
    fresh = rt_mod.SessionRuntime(project, session, {},
                                  model_snapshot=ModelSnapshot(old.model_key, {}, {}))
    reg._runtimes[session.id] = fresh
    fresh.model_key = old.model_key
    fresh.settings_fingerprint = old.settings_fingerprint
    try:
        assert await asyncio.wait_for(queued, 2) is fresh
        assert reg.peek_exact(session.id) is fresh and not fresh.run_task.done()
        fresh.turn_lock.release()
        fresh.agent.cleanup_tools.assert_not_awaited()
    finally:
        await old.aclose()


async def test_cancelling_flagged_retirement_finishes_cleanup_and_releases_its_lock(live_runtime_registry):
    from unittest.mock import Mock

    reg, project, session, built = live_runtime_registry
    old = await reg.get(project, session)
    await old.turn_lock.acquire()
    queued = asyncio.create_task(chat._acquire_live_runtime(project, session))
    await _wait_for_runtime_waiters(old, 1)
    closing, release = asyncio.Event(), asyncio.Event()
    lease = Mock()

    async def cleanup():
        lease.close.assert_not_called()
        closing.set()
        await release.wait()
        lease.close.assert_not_called()

    old.agent.cleanup_tools.side_effect = cleanup
    old.needs_rebuild = True
    old.turn_lock.release()
    old.turn_lock.skill_lease = lease
    await asyncio.wait_for(closing.wait(), 2)
    queued.cancel()
    await asyncio.sleep(0)
    assert not queued.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(queued, 2)
    assert reg.peek_exact(session.id) is None
    assert old.run_task.done() and not old.turn_lock.locked()
    lease.close.assert_called_once_with()
    assert old.turn_lock.skill_lease is None
    fresh = await chat._acquire_live_runtime(project, session)
    assert fresh is not old
    fresh.turn_lock.release()


@pytest.mark.parametrize('removal', ['close', 'evict', 'discard-project', 'interrupt', 'rebuild'])
@pytest.mark.parametrize('sibling', [False, True], ids=['last-owner', 'shared-owner'])
async def test_cancelled_runtime_removal_finishes_memory_release_under_lock(
        live_runtime_registry, monkeypatch, removal, sibling):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from ms_agent.memory.memory_manager import SharedMemoryManager
    from ms_agent.project.paths import memory_dir

    reg, project, session, built = live_runtime_registry
    old = await reg.get(project, session)
    if sibling:
        await reg.get(project, SimpleNamespace(id='sibling-session'))
    closing, finish_tools, releasing, finish_memory = (asyncio.Event() for _ in range(4))
    lease = Mock()
    old.turn_lock.skill_lease = lease
    old.aclose = AsyncMock(wraps=old.aclose)

    async def cleanup_tools():
        lease.close.assert_not_called()
        closing.set()
        await finish_tools.wait()
        lease.close.assert_not_called()

    async def close_store():
        assert reg._create_lock.locked()
        assert old.run_task.done()
        lease.close.assert_called_once_with()
        releasing.set()
        await finish_memory.wait()

    old.agent.cleanup_tools.side_effect = cleanup_tools
    memory = SimpleNamespace(mem_config=SimpleNamespace(base_dir=str(memory_dir(project.path))),
                             close=AsyncMock(side_effect=close_store))
    monkeypatch.setattr(SharedMemoryManager, '_instances', {'store': memory})
    monkeypatch.setattr(reg, '_release_project_memory',
                        lambda p: rt_mod.RuntimeRegistry._release_project_memory(reg, p))
    sealed = Mock()
    if removal == 'interrupt':
        def seal(rt):
            assert rt is old and reg._create_lock.locked()
            assert old.run_task.done() and not releasing.is_set()
            sealed(rt)
        monkeypatch.setattr(chat, '_seal_interrupted_turn', seal)
    old.needs_rebuild = True
    operations = {
        'close': lambda: reg.close(session.id),
        'evict': lambda: reg._evict(session.id),
        'discard-project': lambda: reg._discard_project(project.id),
        'interrupt': lambda: reg.interrupt(session.id),
        'rebuild': lambda: reg.get(project, session),
    }
    task = asyncio.create_task(operations[removal]())
    second_close = None
    try:
        await asyncio.wait_for(closing.wait(), 2)
        assert reg.peek_exact(session.id) is None
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert reg._create_lock.locked()
            lease.close.assert_not_called()
            memory.close.assert_not_awaited()
        finish_tools.set()
        if not sibling:
            await asyncio.wait_for(releasing.wait(), 2)
            task.cancel()  # cancellation DURING shared-store release is shielded too
            await asyncio.sleep(0)
            assert not task.done() and reg._create_lock.locked()
            second_close = asyncio.create_task(reg.close(session.id))
            await asyncio.sleep(0)
            assert not second_close.done()
        finish_memory.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        await asyncio.wait_for(reg.close(session.id), 2)
        if second_close is not None:
            await asyncio.wait_for(second_close, 2)
        old.aclose.assert_awaited_once()
        old.agent.cleanup_tools.assert_awaited_once()
        assert old.run_task.done() and old.turn_lock.retired
        assert old.turn_lock.skill_lease is None
        assert not reg._create_lock.locked()
        if removal == 'interrupt':
            sealed.assert_called_once_with(old)
        if sibling:
            memory.close.assert_not_awaited()
            assert SharedMemoryManager._instances == {'store': memory}
            await reg.close('sibling-session')
        memory.close.assert_awaited_once()
        assert SharedMemoryManager._instances == {}
        assert len(built) == (2 if sibling else 1)
    finally:
        finish_tools.set()
        finish_memory.set()
        await asyncio.gather(task, *([second_close] if second_close else []), return_exceptions=True)


async def test_successful_runtime_rebuild_preserves_shared_memory(live_runtime_registry):
    reg, project, session, built = live_runtime_registry
    old = await reg.get(project, session)
    old.needs_rebuild = True
    fresh = await reg.get(project, session)
    assert fresh is not old and len(built) == 2
    old.agent.cleanup_tools.assert_awaited_once()
    reg._release_project_memory.assert_not_awaited()


@pytest.mark.parametrize('removal', ['close', 'evict', 'discard-project', 'interrupt', 'rebuild'])
async def test_runtime_cleanup_error_still_releases_memory(live_runtime_registry, removal):
    from unittest.mock import AsyncMock

    reg, project, session, _ = live_runtime_registry
    old = await reg.get(project, session)
    await old.aclose()
    old.aclose = AsyncMock(side_effect=RuntimeError('cleanup failed'))
    operations = {
        'close': lambda: reg.close(session.id),
        'evict': lambda: reg._evict(session.id),
        'discard-project': lambda: reg._discard_project(project.id),
        'interrupt': lambda: reg.interrupt(session.id),
        'rebuild': lambda: reg.get(project, session),
    }
    with pytest.raises(RuntimeError, match='cleanup failed'):
        await operations[removal]()
    old.aclose.assert_awaited_once()
    reg._release_project_memory.assert_awaited_once_with(project)
    assert reg.peek_exact(session.id) is None


class _FakeSession:
    id = "sid-1"
    name = "Session sid-1"  # default-style name; autoname is a best-effort no-op here


class _FakeProject:
    id = "pid-1"  # done frames now carry project_id (for the new-session redirect)

    def __init__(self):
        self.path = os.path.join(os.environ['MS_AGENT_HOME'], 'test-project')


class _FakeRuntime:

    def __init__(self):
        self.sink = rt_mod.QueueEventSink()
        self.turn_lock = asyncio.Lock()
        self.input_queue: asyncio.Queue = asyncio.Queue()
        self.run_task = _FakeRunTask()
        self.watchers = 0

    async def enqueue(self, text, marker=None, attachments=None):
        # Mirrors SessionRuntime.enqueue: a bare string when nothing rides
        # along, a 2-tuple for a marker, a 3-tuple once attachments are present.
        if attachments:
            await self.input_queue.put((text, marker, attachments))
        elif marker:
            await self.input_queue.put((text, marker))
        else:
            await self.input_queue.put(text)


class _FakeRunTask:

    def __init__(self, done: bool = False):
        self._done = done

    def done(self):
        return self._done


@pytest.mark.parametrize("reattach", [False, True])
async def test_compaction_stream_continues_until_the_real_turn_end(monkeypatch, reattach):
    from ms_agent.ui.events import ContentDelta, ContextCompacted

    fake_rt = _FakeRuntime()
    monkeypatch.setattr(chat.registry, "is_starting", lambda sid: False)
    monkeypatch.setattr(chat.registry, "is_generating", lambda sid: True)
    if reattach:
        await fake_rt.turn_lock.acquire()
        # Buffered before attach: a reload must see the same notice as live.
        fake_rt.sink.emit(ContextCompacted(before_tokens=12000, after_tokens=4000))
        monkeypatch.setattr(chat.registry, "peek", lambda sid: fake_rt)
        stream = chat.attach("sid-1")
    else:
        async def get_runtime(project, session):
            monkeypatch.setitem(chat.registry._runtimes, session.id, fake_rt)
            return fake_rt

        monkeypatch.setattr(chat.registry, "get", get_runtime)
        monkeypatch.setattr(chat, "_resolve_or_create", lambda req:
                            (_FakeProject(), _FakeSession()))
        stream = chat.run_turn(ChatRequest(
            session_id="sid-1", message=ChatMessage(role="user", content="hi")))
        assert json.loads((await asyncio.wait_for(anext(stream), timeout=2))["data"])["type"] == "session"
    try:
        assert json.loads((await asyncio.wait_for(anext(stream), timeout=2))["data"])["type"] == "turn"
        if not reattach:
            fake_rt.sink.emit(ContextCompacted(before_tokens=12000, after_tokens=4000))
        notice = json.loads((await asyncio.wait_for(anext(stream), timeout=2))["data"])
        assert notice == {
            "type": "step", "content": "",
            "meta": {"kind": "context_compaction", "before_tokens": 12000,
                     "after_tokens": 4000, "trigger": "auto", "memory_status": "skipped"},
        }
        assert fake_rt.turn_lock.locked()
        assert fake_rt.watchers == 1
        fake_rt.sink.emit(ContentDelta(text="reply after compaction"))
        reply = json.loads((await asyncio.wait_for(anext(stream), timeout=2))["data"])
        assert reply["type"] == "text" and reply["content"] == "reply after compaction"
        fake_rt.sink.push({"type": rt_mod.TURN_END})
        assert json.loads((await asyncio.wait_for(anext(stream), timeout=2))["data"])["type"] == "done"
        assert [frame async for frame in stream] == []
        assert fake_rt.watchers == 0
    finally:
        await stream.aclose()


async def test_stream_maps_and_terminates(monkeypatch):
    fake_rt = _FakeRuntime()
    monkeypatch.setattr(chat, "_resolve_or_create", lambda req:
                        (_FakeProject(), _FakeSession()))

    async def _fake_get(project, session):
        monkeypatch.setitem(chat.registry._runtimes, session.id, fake_rt)
        return fake_rt

    monkeypatch.setattr(chat.registry, "get", _fake_get)

    req = ChatRequest(session_id="sid-1",
                      message=ChatMessage(role="user", content="hi"))
    frames: list[dict] = []

    async def _consume():
        async for frame in chat.run_turn(req):
            frames.append(frame)

    task = asyncio.create_task(_consume())

    # The stream attaches its sink then enqueues the prompt; wait for that.
    text = await asyncio.wait_for(fake_rt.input_queue.get(), timeout=2)
    assert text == ("hi", {"original_text": "hi", "skill_ids": []})

    from ms_agent.ui.events import (
        ContentDelta,
        ReasoningDelta,
        ReasoningEnded,
        ReasoningStarted,
        ToolCallCompleted,
        ToolCallStarted,
    )

    fake_rt.sink.emit(ContentDelta(text="Hello"))
    fake_rt.sink.emit(ReasoningStarted())
    fake_rt.sink.emit(ReasoningDelta(text="thinking"))
    fake_rt.sink.emit(ReasoningEnded())
    fake_rt.sink.emit(
        ToolCallStarted(call_id="c1", name="tool", arguments={"a": 1}))
    fake_rt.sink.emit(ToolCallCompleted(call_id="c1", name="tool",
                                        result="ok"))
    fake_rt.sink.push({"type": rt_mod.TURN_END})  # turn boundary -> done

    await asyncio.wait_for(task, timeout=2)

    parsed = [json.loads(f["data"]) for f in frames]
    # An early `session` frame announces the created session before any content.
    assert parsed[0]["type"] == "session"
    assert parsed[0]["meta"]["session_id"] == "sid-1"
    assert parsed[0]["meta"]["project_id"] == "pid-1"
    body = parsed[1:]
    # A `turn` frame follows, carrying the running turn's age so the client's
    # "processing Ns" counter is based on the server clock.
    assert body[0]["type"] == "turn"
    assert isinstance(body[0]["meta"]["elapsed_ms"], int)
    body = body[1:]
    # Reasoning streams (delta frame) then finalizes (duration frame); the tool
    # call emits a live "running" card on start, then its completed result (same
    # call_id) which the frontend uses to replace the running card in place.
    assert [p["type"] for p in body] == [
        "text",
        "thought",
        "thought",
        "step",  # running card (tool_call_started)
        "step",  # completed result (tool_call_completed)
        "done",
    ]
    assert body[0]["content"] == "Hello"
    assert body[1]["content"] == "thinking"
    assert body[2]["content"] == "" and "duration" in body[2]["meta"]
    assert body[3]["meta"]["kind"] == "tool_call"
    assert body[3]["meta"]["status"] == "running"
    assert body[3]["meta"]["call_id"] == "c1"
    assert body[4]["meta"]["kind"] == "tool_call"
    assert body[4]["meta"]["arguments"] == {"a": 1}
    assert body[4]["meta"]["result"] == "ok"
    assert body[4]["meta"]["call_id"] == "c1"
    assert body[-1]["meta"]["session_id"] == "sid-1"
    assert fake_rt.turn_lock.locked() is False


async def test_stream_done_carries_generated_title_and_category(tmp_path, monkeypatch):
    """On a first message the concurrent titler result is folded into the `done`
    frame so the frontend can refresh the lists with the summarized title +
    topic category."""
    fake_rt = _FakeRuntime()
    from app.backends.ms_agent.common import pm, sm_for
    monkeypatch.setenv("MS_AGENT_HOME", str(tmp_path))
    pm().initialize()
    project = pm().get_default_project()
    session = sm_for(project).create()
    monkeypatch.setattr(chat, "_resolve_or_create", lambda req: (project, session))

    async def _fake_get(project, session):
        monkeypatch.setitem(chat.registry._runtimes, session.id, fake_rt)
        return fake_rt

    monkeypatch.setattr(chat.registry, "get", _fake_get)

    async def _fake_title(_text):
        return ("My Title", "coding")

    monkeypatch.setattr(chat.titler, "generate_title_and_category",
                        _fake_title)

    req = ChatRequest(session_id="sid-1",
                      message=ChatMessage(role="user", content="write code"))
    frames: list[dict] = []

    async def _consume():
        async for frame in chat.run_turn(req):
            frames.append(frame)

    task = asyncio.create_task(_consume())
    await asyncio.wait_for(fake_rt.input_queue.get(), timeout=2)
    fake_rt.sink.push({"type": rt_mod.TURN_END})
    await asyncio.wait_for(task, timeout=2)

    done = json.loads(frames[-1]["data"])
    assert done["type"] == "done"
    assert done["meta"]["title"] == "My Title"
    assert done["meta"]["category"] == "coding"
    assert done["meta"][
        "project_id"] == project.id


async def test_stream_empty_user_message_ends_immediately(monkeypatch):
    monkeypatch.setattr(chat, "_resolve_or_create", lambda req:
                        (_FakeProject(), _FakeSession()))

    async def _fake_get(project, session):  # should not be reached
        raise AssertionError("runtime must not be built for an empty prompt")

    monkeypatch.setattr(chat.registry, "get", _fake_get)

    req = ChatRequest(session_id="sid-1",
                      message=ChatMessage(role="user", content=""))
    frames = [f async for f in chat.run_turn(req)]
    assert len(frames) == 1
    assert json.loads(frames[0]["data"])["type"] == "done"


@pytest.mark.parametrize('outcome', ['stop', 'turn_end', 'driver_done', 'driver_error'])
@pytest.mark.parametrize('reattach', [False, True])
async def test_detached_drain_distinguishes_explicit_stop_and_natural_completion(
        live_runtime_registry, tmp_path, monkeypatch, outcome, reattach):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from ms_agent.session.session_log import SessionLog

    reg, project, session, _ = live_runtime_registry
    finish = asyncio.Event()
    log = SessionLog(tmp_path, session_key='detached-drain')
    log.append({'role': 'user', 'content': 'question'})
    async def run(*args, **kwargs):
        async def events():
            await finish.wait()
            if outcome == 'driver_error':
                raise RuntimeError('fixture detached failure')
            yield None
        return events()
    monkeypatch.setattr(rt_mod, 'build_agent', lambda *args, **kwargs: SimpleNamespace(
        run=run, cleanup_tools=AsyncMock(), session_log=log))
    writes = Mock()
    monkeypatch.setattr(chat.sidecar, 'merge', writes)
    old = await reg.get(project, session)
    await old.turn_lock.acquire()
    old.sink.new_turn()
    old.sink.push({'type': 'content_delta', 'text': 'partial'})
    turn = old.sink._events
    drain = asyncio.create_task(chat._drain_abandoned_turn(old, old.sink.size, session.id))
    attached = None
    try:
        await asyncio.sleep(0)
        assert not drain.done() and not old.run_task.done() and reg.is_running(session.id)
        if reattach:
            attached = chat.attach(session.id)
            assert json.loads((await anext(attached))['data'])['type'] == 'turn'
            assert old.watchers == 1
        if outcome == 'stop':
            assert await reg.interrupt(session.id)
            assert old.run_task.done() and old.explicit_stop_turn is turn
        elif outcome == 'turn_end':
            log.append({'role': 'assistant', 'content': 'answer'})
            old.sink.push({'type': rt_mod.TURN_END})
        else:
            if outcome == 'driver_done':
                log.append({'role': 'assistant', 'content': 'answer'})
            finish.set()
            await asyncio.wait_for(old.run_task, 2)
        await asyncio.wait_for(drain, 2)
        assert not old.turn_lock.locked()
        if not reattach and outcome != 'stop':
            writes.assert_called_once_with('sessions', session.id, {'unread': True})
        else:
            writes.assert_not_called()
        assert len(log.get_loop_ends()) == 1
        if attached is not None:
            tail = [json.loads(frame['data']) async for frame in attached]
            assert [frame['type'] for frame in tail] == (
                ['text', 'error', 'done'] if outcome == 'driver_error' else ['text', 'done'])
            assert old.watchers == 0
        if outcome == 'stop':
            fresh = await reg.get(project, session)
            assert fresh is not old and fresh.explicit_stop_turn is None
            await fresh.turn_lock.acquire()
            fresh.sink.new_turn()
            fresh.sink.push({'type': rt_mod.TURN_END})
            await chat._drain_abandoned_turn(fresh, 0, session.id)
            writes.assert_called_once_with('sessions', session.id, {'unread': True})
    finally:
        finish.set()
        if attached is not None:
            await attached.aclose()
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)


async def test_explicit_stop_identity_does_not_apply_to_a_new_turn_buffer(monkeypatch):
    from unittest.mock import Mock

    rt = _FakeRuntime()
    rt.explicit_stop_turn = rt.sink._events
    rt.sink.new_turn()
    await rt.turn_lock.acquire()
    writes = Mock()
    monkeypatch.setattr(chat.sidecar, 'merge', writes)
    rt.sink.push({'type': rt_mod.DRIVER_ERROR, 'message': 'new turn failed'})
    await chat._drain_abandoned_turn(rt, 0, 'sid-1')
    writes.assert_called_once_with('sessions', 'sid-1', {'unread': True})
    assert not rt.turn_lock.locked()


async def test_drain_abandoned_turn_keeps_running_then_releases_at_boundary():
    """Navigating away (no explicit stop) keeps the turn running in the
    background: the drain does NOT discard the runtime; it waits (from the
    leaver's cursor) for the turn boundary, then releases the lock. (Explicit
    stop is a separate path — registry.interrupt.)"""
    fake_rt = _FakeRuntime()
    fake_rt.sink.new_turn()
    fake_rt.sink.push({"type": "content_delta", "text": "partial"})
    await fake_rt.turn_lock.acquire()

    drain = asyncio.create_task(
        chat._drain_abandoned_turn(fake_rt, fake_rt.sink.size, "sid-1"))
    # Turn still in flight: the lock stays held (a next message to THIS session
    # would wait) and the runtime is not discarded.
    await asyncio.sleep(0)
    assert fake_rt.turn_lock.locked() is True
    # Reaching the turn boundary lets the drain release the lock and finish.
    fake_rt.sink.push({"type": rt_mod.TURN_END})
    await asyncio.wait_for(drain, timeout=2)
    assert fake_rt.turn_lock.locked() is False


async def test_drain_flags_unread_only_when_nobody_watched(monkeypatch):
    """A turn that ends with no viewer leaves the sidebar with nothing to show:
    the spinner goes away and the row looks untouched again. The drain marks it
    unread so a dot can point the user at the answer.

    With a viewer attached (the user came back mid-turn and watched it finish)
    there is nothing to announce, so the flag must NOT be written — a dot on a
    conversation just read on screen is noise.
    """

    async def _drain_with(watchers: int) -> list[tuple[str, str, dict]]:
        fake_rt = _FakeRuntime()
        fake_rt.watchers = watchers
        fake_rt.sink.new_turn()
        await fake_rt.turn_lock.acquire()
        writes: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            chat.sidecar, "merge",
            lambda sec, key, patch: writes.append((sec, key, patch)))
        drain = asyncio.create_task(
            chat._drain_abandoned_turn(fake_rt, fake_rt.sink.size, "sid-1"))
        fake_rt.sink.push({"type": rt_mod.TURN_END})
        await asyncio.wait_for(drain, timeout=2)
        return [w for w in writes if w[2].get("unread") is True]

    flagged = await _drain_with(0)
    assert [w[:2] for w in flagged] == [("sessions", "sid-1")]
    assert await _drain_with(1) == []


async def test_attach_replays_buffer_then_follows_live_tail(monkeypatch):
    """A late viewer gets a full catch-up of the in-flight turn (from the
    sink's event buffer) and then the live tail until the boundary — the same
    ChatChunk protocol as the original stream."""
    fake_rt = _FakeRuntime()
    fake_rt.sink.new_turn()
    # Events that happened BEFORE the viewer attached:
    fake_rt.sink.push({"type": "reasoning_started"})
    fake_rt.sink.push({"type": "reasoning_delta", "text": "想一想"})
    fake_rt.sink.push({"type": "reasoning_ended"})
    fake_rt.sink.push({"type": "content_delta", "text": "前半段"})
    await fake_rt.turn_lock.acquire()  # turn in flight

    monkeypatch.setattr(chat.registry, "peek", lambda sid: fake_rt)
    monkeypatch.setattr(chat.registry, "is_starting", lambda sid: False)
    monkeypatch.setattr(chat.registry, "is_generating", lambda sid: True)

    frames: list[dict] = []

    async def _consume():
        async for f in chat.attach("sid-9"):
            frames.append(json.loads(f["data"]))

    task = asyncio.create_task(_consume())
    await asyncio.sleep(0.05)  # catch-up should have flowed already
    kinds = [f["type"] for f in frames]
    # The rejoining client is told the turn's age FIRST (so its counter
    # continues rather than restarting), then the buffer replays.
    assert kinds == ["turn", "thought", "thought", "text"]
    assert isinstance(frames[0]["meta"]["elapsed_ms"], int)
    assert frames[2]["meta"].get("duration") is not None
    assert fake_rt.watchers == 1  # the attached viewer is counted

    # Live tail after attach:
    fake_rt.sink.push({"type": "content_delta", "text": "后半段"})
    fake_rt.sink.push({"type": rt_mod.TURN_END})
    await asyncio.wait_for(task, timeout=2)
    kinds = [f["type"] for f in frames]
    assert kinds == ["turn", "thought", "thought", "text", "text", "done"]
    assert frames[4]["content"] == "后半段"
    assert fake_rt.watchers == 0


async def test_attach_idle_session_yields_done(monkeypatch):
    monkeypatch.setattr(chat.registry, "peek", lambda sid: None)
    frames = [json.loads(f["data"]) async for f in chat.attach("sid-x")]
    assert [f["type"] for f in frames] == ["done"]


async def test_registry_interrupt_discards_and_seals():
    """Explicit stop discards the runtime (cancelling generation) AND seals a
    dangling turn so the rebuilt agent answers the NEXT message."""
    registry = rt_mod.RuntimeRegistry()
    registry._loop = asyncio.get_running_loop()

    log = _FakeLog([{"role": "user", "content": "写长文"}])

    class _Rt:

        def __init__(self):
            self.closed = False
            self.run_task = _FakeRunTask()
            self.agent = type("A", (), {"session_log": log})()

        async def aclose(self):
            self.closed = True

    rt = _Rt()
    registry._runtimes["sid-x"] = rt

    assert await registry.interrupt("sid-x") is True
    assert rt.closed is True  # runtime discarded
    assert "sid-x" not in registry._runtimes
    tail = log.get_all_messages()[-1]
    assert tail["role"] == "assistant" and tail["interrupted"] is True
    assert tail["content"] == "[interrupted]"  # neutral marker, not a localized sentinel


async def test_registry_interrupt_noop_without_live_runtime():
    registry = rt_mod.RuntimeRegistry()
    assert await registry.interrupt("nope") is False


async def test_registry_running_state():
    registry = rt_mod.RuntimeRegistry()
    rt = _FakeRuntime()
    registry._runtimes["sid-r"] = rt

    # Idle: lock free -> not running.
    assert registry.is_running("sid-r") is False
    await rt.turn_lock.acquire()
    assert registry.is_running("sid-r") is True
    assert registry.running_sessions() == ["sid-r"]
    assert registry.is_running("nope") is False


async def test_accepted_turn_reads_as_running_before_its_runtime_exists():
    """A turn is accepted seconds before its runtime takes `turn_lock` (cold
    build: resolve MCP, spawn servers, build the agent). Every running-state
    reader must already see it, or a client that navigates away and back inside
    that window rejoins nothing and renders the session as idle.

    `is_generating` stays FALSE there on purpose: the event buffer is empty and
    the trailing history row still belongs to the previous turn.
    """
    registry = rt_mod.RuntimeRegistry()

    assert registry.is_running("sid-cold") is False
    registry.mark_starting("sid-cold", "proj-1")

    assert registry.is_running("sid-cold") is True
    assert registry.is_starting("sid-cold") is True
    # No runtime is mapped yet, so the presence scan has to include the
    # starting set explicitly.
    assert registry.running_sessions() == ["sid-cold"]
    assert registry.project_is_running("proj-1") is True
    # ...but nothing is on the driver, so nothing is replayable.
    assert registry.is_generating("sid-cold") is False

    # Handover: the enqueue landed and the runtime holds the lock, so clearing
    # the marker must not make the turn blink out of the running set.
    rt = _FakeRuntime()
    registry._runtimes["sid-cold"] = rt
    await rt.turn_lock.acquire()
    registry.clear_starting("sid-cold")
    assert registry.is_running("sid-cold") is True
    assert registry.is_generating("sid-cold") is True
    assert registry.running_sessions() == ["sid-cold"]


async def test_a_turn_that_never_started_stops_reading_as_running():
    """The other exit from `_start_turn`: an intro-only reply or a failure. The
    marker is dropped with no lock held, so readers go back to idle."""
    registry = rt_mod.RuntimeRegistry()
    registry.mark_starting("sid-intro", "proj-1")
    registry.clear_starting("sid-intro")
    assert registry.is_running("sid-intro") is False
    assert registry.running_sessions() == []
    assert registry.project_is_running("proj-1") is False


async def test_attach_waits_out_a_starting_turn_instead_of_giving_up(monkeypatch):
    """Attach arriving inside the accepted-but-building window must WAIT for the
    event buffer. Answering `done` there is the bug it was reported as: the
    viewer paints an idle session, and its one-shot latch then keeps it from
    ever rejoining the turn that follows a moment later."""
    fake_rt = _FakeRuntime()
    fake_rt.sink.new_turn()
    state = {"generating": False}

    monkeypatch.setattr(chat, "_ATTACH_POLL_S", 0.01)
    monkeypatch.setattr(chat.registry, "peek", lambda sid: fake_rt)
    monkeypatch.setattr(chat.registry, "is_starting", lambda sid: True)
    monkeypatch.setattr(
        chat.registry, "is_generating", lambda sid: state["generating"])

    frames: list[dict] = []

    async def _consume():
        async for f in chat.attach("sid-cold"):
            frames.append(json.loads(f["data"]))

    task = asyncio.create_task(_consume())
    await asyncio.sleep(0.05)
    assert frames == []  # still waiting — no premature `done`

    # The runtime reaches the driver and the turn starts producing.
    await fake_rt.turn_lock.acquire()
    state["generating"] = True
    fake_rt.sink.push({"type": "content_delta", "text": "开场"})
    await asyncio.sleep(0.05)
    assert [f["type"] for f in frames] == ["turn", "text"]

    fake_rt.sink.push({"type": rt_mod.TURN_END})
    await asyncio.wait_for(task, timeout=2)
    assert frames[-1]["type"] == "done"


async def test_attach_gives_up_when_the_starting_turn_never_arrives(monkeypatch):
    """The wait is bounded: a marker that outlives its turn must not hold an SSE
    open forever — the viewer falls back to history."""
    monkeypatch.setattr(chat, "_ATTACH_POLL_S", 0.01)
    monkeypatch.setattr(chat, "_ATTACH_START_WAIT_S", 0.05)
    monkeypatch.setattr(chat.registry, "peek", lambda sid: _FakeRuntime())
    monkeypatch.setattr(chat.registry, "is_starting", lambda sid: True)
    monkeypatch.setattr(chat.registry, "is_generating", lambda sid: False)

    frames = [json.loads(f["data"]) async for f in chat.attach("sid-stuck")]
    assert [f["type"] for f in frames] == ["done"]


def test_turn_frame_carries_the_turn_question():
    """The `turn` frame hands a rejoining viewer the turn's own user row. Mid-turn
    it exists nowhere else that viewer can read: the SDK appends it to the
    session log only when the driver picks the prompt up, and the asker's
    optimistic bubble died with the component it was navigating away from."""
    rt = _FakeRuntime()
    rt.turn_started_at = None

    bare = json.loads(chat._turn_frame(rt)["data"])
    assert bare["type"] == "turn" and "user" not in bare["meta"]

    rt.turn_user = {"content": "帮我重构一下", "segments": None}
    framed = json.loads(chat._turn_frame(rt)["data"])
    assert framed["meta"]["user"]["content"] == "帮我重构一下"


class _FakeLog:

    def __init__(self, messages):
        self._messages = messages

    def get_all_messages(self):
        return self._messages

    def append(self, message):
        self._messages.append(message)
        return len(self._messages)


class _FakeAgentRt:

    def __init__(self, messages):
        self.agent = type("A", (), {"session_log": _FakeLog(messages)})()


def test_seal_interrupted_turn_closes_dangling_user():
    # Fallback only: the SDK normally seals the round itself; a dangling user
    # tail means that persistence never ran, so close it with the marker row.
    rt = _FakeAgentRt([{"role": "user", "content": "写长文"}])
    chat._seal_interrupted_turn(rt)
    tail = rt.agent.session_log.get_all_messages()[-1]
    assert tail == {
        "role": "assistant",
        "content": "[interrupted]",
        "content_placeholder": True,
        "interrupted": True,
    }


def test_seal_interrupted_turn_closes_dangling_tool():
    # Aborted after a tool round: last row is a tool result awaiting a reply.
    rt = _FakeAgentRt([
        {
            "role": "user",
            "content": "跑一下"
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "c1"
            }]
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "ok"
        },
    ])
    chat._seal_interrupted_turn(rt)
    assert rt.agent.session_log.get_all_messages()[-1]["role"] == "assistant"


def test_seal_interrupted_turn_noop_when_already_answered():
    # A completed turn ends on an assistant answer: nothing to seal.
    msgs = [{
        "role": "user",
        "content": "hi"
    }, {
        "role": "assistant",
        "content": "答案"
    }]
    rt = _FakeAgentRt(list(msgs))
    chat._seal_interrupted_turn(rt)
    assert rt.agent.session_log.get_all_messages() == msgs


def test_reconstruct_hides_placeholder_by_flag_not_string():
    """An interrupted seal row is identified by the structured
    ``content_placeholder`` flag (not by matching a literal): its content is
    hidden and the interrupted badge renders, whatever the placeholder text."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {"role": "user", "content": "写长文", "seq": 0},
        {"role": "assistant", "content": "<<sealed>>",
         "content_placeholder": True, "interrupted": True, "seq": 1},
    ]
    parts = _reconstruct(rows)[1].parts
    assert not any(p.kind == "text" for p in parts)  # placeholder not shown
    assert any(p.kind == "interrupted" for p in parts)  # badge shown


def test_placeholder_detection_is_narrow_and_shape_safe():
    """`is_placeholder_content` must not over- or under-reach:

    - list (multimodal) content never raises and is never filler;
    - a GENUINE reply equal to a literal renders (no corroborating structure);
    - the flag wins on any row shape, including a tool_calls row.
    """
    from app.backends.ms_agent.chat import is_placeholder_content

    # multimodal content: no TypeError from an unhashable value, not filler
    assert is_placeholder_content(
        {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}
    ) is False
    # genuine replies that happen to equal a literal: corroboration absent
    assert is_placeholder_content(
        {"role": "assistant", "content": "[interrupted]"}) is False
    assert is_placeholder_content(
        {"role": "assistant", "content": "Let me do a tool calling."}) is False
    # old-log fillers: literal + corroborating structure
    assert is_placeholder_content({
        "role": "assistant", "content": "[interrupted]", "interrupted": True
    }) is True
    assert is_placeholder_content({
        "role": "assistant", "content": "Let me do a tool calling.",
        "tool_calls": [{"id": "c1"}],
    }) is True
    # the structured flag is authoritative on any shape (incl. tool_calls rows)
    assert is_placeholder_content({
        "role": "assistant", "content": "whatever",
        "content_placeholder": True, "tool_calls": [{"id": "c1"}],
    }) is True


def test_reconstruct_survives_multimodal_assistant_content():
    """A list-content assistant row must not crash history rebuild (a raw
    ``content in {...}`` check would TypeError and 500 the whole session)."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {"role": "user", "content": "看图", "seq": 0},
        {"role": "assistant",
         "content": [{"type": "text", "text": "图里是一只猫"}], "seq": 1},
    ]
    parts = _reconstruct(rows)[1].parts
    assert any(p.kind == "text" for p in parts)  # rendered, not dropped


def test_reconstruct_keeps_genuine_reply_equal_to_literal():
    """A real answer whose text happens to equal a placeholder literal is NOT
    hidden (the literal fallback requires corroborating structure)."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {"role": "user", "content": "复述这句：[interrupted]", "seq": 0},
        {"role": "assistant", "content": "[interrupted]", "seq": 1},
    ]
    parts = _reconstruct(rows)[1].parts
    assert [p.text for p in parts if p.kind == "text"] == ["[interrupted]"]


def test_reconstruct_replays_interrupted_reasoning_duration():
    """A turn interrupted mid-thinking persists its partial reasoning under
    ``interrupted_reasoning`` plus ``reasoning_duration`` — replay shows the
    thought block with that elapsed time (not 0s)."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {"role": "user", "content": "想个方案", "seq": 0},
        {"role": "assistant", "content": "[interrupted]",
         "content_placeholder": True, "interrupted": True,
         "interrupted_reasoning": "正在权衡…", "reasoning_duration": 9,
         "seq": 1},
    ]
    parts = _reconstruct(rows)[1].parts
    thought = next(p for p in parts if p.kind == "thought")
    assert thought.text == "正在权衡…"
    assert thought.duration == 9  # not 0s


def test_reconstruct_interrupted_partial_text():
    """A faithfully-sealed mid-text interrupt replays its partial content
    verbatim plus an `interrupted` badge part — no fabricated text."""
    from app.backends.ms_agent.sessions import _reconstruct

    msgs = _reconstruct([
        {
            "role": "user",
            "content": "写篇长文",
            "seq": 0
        },
        {
            "role": "assistant",
            "content": "写到一半的回答",
            "interrupted": True,
            "seq": 1
        },
    ])
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert msgs[1].content == "写到一半的回答"
    assert [p.kind for p in msgs[1].parts] == ["text", "interrupted"]


def test_reconstruct_interrupted_reasoning_and_placeholder():
    """Unsigned partial reasoning replays as a thought; the neutral
    `[interrupted]` placeholder is never rendered as text."""
    from app.backends.ms_agent.sessions import _reconstruct

    msgs = _reconstruct([
        {
            "role": "user",
            "content": "推理题",
            "seq": 0
        },
        {
            "role": "assistant",
            "content": "[interrupted]",
            "interrupted_reasoning": "思考到一半…",
            "interrupted": True,
            "seq": 1
        },
    ])
    parts = msgs[1].parts
    assert [p.kind for p in parts] == ["thought", "interrupted"]
    assert parts[0].text == "思考到一半…"
    assert msgs[1].content == ""  # placeholder suppressed


def test_reconstruct_interrupted_mid_tools_marks_steps():
    """SDK-synthesized interrupted tool results mark their steps errored via
    the existing is_error path; the badge closes the turn."""
    from app.backends.ms_agent.sessions import _reconstruct

    msgs = _reconstruct([
        {
            "role": "user",
            "content": "跑工具",
            "seq": 0
        },
        {
            "role":
            "assistant",
            "content":
            "",
            "interrupted":
            True,
            "tool_calls": [{
                "id": "c1",
                "tool_name": "file_system---write_file",
                "arguments": '{"path": "a.md"}'
            }],
            "seq":
            1
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "[Interrupted: tool execution was cancelled]",
            "is_error": True,
            "interrupted": True,
            "seq": 2
        },
    ])
    parts = msgs[1].parts
    assert [p.kind for p in parts] == ["step", "interrupted"]
    step = parts[0].step
    # Keeps its file kind — see test_reconstruct_surfaces_errors_and_failed_steps.
    assert step.kind == "file_write" and step.meta["status"] == "error"
    assert "Interrupted" in step.meta["error"]


def test_read_plan_prefers_session_scope_with_legacy_fallback(
        monkeypatch, tmp_path):
    """Plans are session-scoped (<session_dir>/plan.json); sessions from before
    the isolation change fall back to the project-shared plan.json."""
    import json as _json

    from app.backends.ms_agent import sessions

    proj_dir = tmp_path / "proj"
    sess_dir = tmp_path / "sessions" / "sid-1"
    proj_dir.mkdir()
    sess_dir.mkdir(parents=True)

    project = type("P", (), {"path": str(proj_dir)})()
    session = type("S", (), {"id": "sid-1"})()
    monkeypatch.setattr(sessions, "find_session", lambda sid:
                        (project, session, object()))
    monkeypatch.setattr("app.backends.ms_agent.config.session_dir",
                        lambda p, s: str(sess_dir))

    # Legacy project plan only -> fallback is used. (read_plan now returns a
    # SessionPlan: tasks + the "written during the running turn" flag; no
    # runtime here, so active stays False.)
    (proj_dir / "plan.json").write_text(
        _json.dumps({"todos": [{
            "content": "legacy",
            "status": "pending"
        }]}))
    plan = sessions.read_plan("sid-1")
    assert [t.label for t in plan.tasks] == ["legacy"]
    assert plan.active is False

    # Session-scoped plan appears -> it wins over the legacy file.
    (sess_dir / "plan.json").write_text(
        _json.dumps({"todos": [{
            "content": "mine",
            "status": "in_progress"
        }]}))
    plan = sessions.read_plan("sid-1")
    assert [(t.label, t.status) for t in plan.tasks] == [("mine", "running")]


def test_reconstruct_placeholder_only_interrupt_kept():
    """A cancel-before-first-chunk seal (placeholder-only row) still yields a
    visible assistant message carrying just the badge."""
    from app.backends.ms_agent.sessions import _reconstruct

    msgs = _reconstruct([
        {
            "role": "user",
            "content": "hi",
            "seq": 0
        },
        {
            "role": "assistant",
            "content": "[interrupted]",
            "interrupted": True,
            "seq": 1
        },
    ])
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert [p.kind for p in msgs[1].parts] == ["interrupted"]
    assert msgs[1].content == ""


async def test_registry_discard_closes_runtime_from_threadpool():
    registry = rt_mod.RuntimeRegistry()
    registry._loop = asyncio.get_running_loop()

    class _ClosableRuntime:

        def __init__(self):
            self.closed = False
            self.run_task = _FakeRunTask()

        async def aclose(self):
            self.closed = True

    fake_rt = _ClosableRuntime()
    registry._runtimes["sid-thread"] = fake_rt

    await asyncio.to_thread(registry.discard, "sid-thread")

    assert fake_rt.closed is True
    assert "sid-thread" not in registry._runtimes


def test_list_artifacts_ledger_from_session_log(monkeypatch, tmp_path):
    """The per-conversation artifact ledger is derived from the immutable
    SessionLog tool-calls: file_system write/edit only, deduped by path in
    first-write order, reads excluded, and a file gone from disk is kept as
    deleted (history is not erased by later user actions)."""
    from app.backends.ms_agent import sessions

    rows = [
        {
            "role": "user",
            "content": "make files",
            "seq": 0
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "file_system---write_file",
                    "arguments": '{"path": "a.md", "content": "x"}'
                },
                {
                    "id": "c2",
                    "tool_name": "file_system---write_file",
                    "arguments": '{"path": "sub/b.txt", "content": "yy"}'
                },
            ],
            "seq":
            1
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                # edit of a.md -> deduped (not a second entry)
                {
                    "id":
                    "c3",
                    "tool_name":
                    "file_system---edit_file",
                    "arguments":
                    '{"path": "a.md", "old_string": "x", "new_string": "z"}'
                },
                # a read -> excluded from the ledger
                {
                    "id": "c4",
                    "tool_name": "file_system---read_file",
                    "arguments": '{"path": "a.md"}'
                },
                # written but later deleted by the user -> kept, marked deleted
                {
                    "id": "c5",
                    "tool_name": "file_system---write_file",
                    "arguments": '{"path": "gone.md", "content": "d"}'
                },
            ],
            "seq":
            2
        },
    ]
    rows.extend({"role": "tool", "tool_call_id": call_id, "content": "ok"}
                for call_id in ("c1", "c2", "c3", "c4", "c5"))
    (tmp_path / "a.md").write_text("z")  # 1 byte
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.txt").write_text("yy")  # 2 bytes
    # gone.md intentionally absent on disk

    project = type("P", (), {"path": str(tmp_path)})()
    sm = type("SM", (),
              {"get_session_log": staticmethod(lambda s: _FakeLog(rows))})()
    monkeypatch.setattr(sessions, "find_session", lambda sid:
                        (project, _FakeSession(), sm))

    arts = sessions.list_artifacts("sid-1")
    assert [a.path for a in arts] == ["a.md", "sub/b.txt",
                                      "gone.md"]  # order + dedup
    by = {a.path: a for a in arts}
    assert by["a.md"].deleted is False and by["a.md"].size == 1 and by[
        "a.md"].name == "a.md"
    assert by["sub/b.txt"].name == "b.txt" and by["sub/b.txt"].size == 2
    assert by["gone.md"].deleted is True and by["gone.md"].size == 0
    assert by["a.md"].id == sessions._artifact_id(
        "a.md")  # stable, path-derived


def test_list_artifacts_excludes_plan_and_out_of_workspace(
        monkeypatch, tmp_path):
    """The composer's file list (artifact ledger) must not show plan files or
    files written outside the workspace: the model copying its plan into the
    session dir, or rendering it under a custom name, are session/plan state —
    only genuine in-workspace deliverables are listed."""
    from app.backends.ms_agent import sessions

    rows = [
        {
            "role": "user",
            "content": "plan then build",
            "seq": 0
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "tool_name": "todo_list---todo_render_md",
                    "arguments": '{"path": "my_plan.md"}'
                },
            ],
            "seq":
            1
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "OK: rendered plan markdown to my_plan.md",
            "seq": 2
        },
        {
            "role":
            "assistant",
            "tool_calls": [
                {
                    "id": "c2",
                    "tool_name": "file_system---write_file",
                    "arguments": '{"path": "out.txt", "content": "x"}'
                },
                # plan copied into the session dir (outside the workspace)
                {
                    "id": "c3",
                    "tool_name": "file_system---write_file",
                    "arguments":
                    '{"path": "../sess/plan_copy.md", "content": "p"}'
                },
                # rewrite of the custom-named plan the render produced -> excluded
                {
                    "id":
                    "c4",
                    "tool_name":
                    "file_system---edit_file",
                    "arguments":
                    '{"path": "my_plan.md", "old_string": "a", '
                    '"new_string": "b"}'
                },
            ],
            "seq":
            3
        },
    ]
    rows.extend({"role": "tool", "tool_call_id": call_id, "content": "ok"}
                for call_id in ("c2", "c3", "c4"))
    (tmp_path / "out.txt").write_text("x")
    (tmp_path / "my_plan.md").write_text(
        "# plan")  # exists, but is a plan file

    project = type("P", (), {"path": str(tmp_path)})()
    sm = type("SM", (),
              {"get_session_log": staticmethod(lambda s: _FakeLog(rows))})()
    monkeypatch.setattr(sessions, "find_session", lambda sid:
                        (project, _FakeSession(), sm))

    arts = sessions.list_artifacts("sid-1")
    paths = [a.path for a in arts]
    assert paths == ["out.txt"]  # only the genuine deliverable


@pytest.mark.parametrize("tool_name", [
    "file_system---write_file", "file_system---edit_file",
])
@pytest.mark.parametrize("result", [
    pytest.param(None, id="pending"),
    pytest.param({"content": "Tool call denied", "is_error": True}, id="denied"),
    pytest.param({"content": "[Interrupted: tool execution was cancelled]",
                  "is_error": True}, id="cancelled"),
    pytest.param({"content": "", "is_error": True}, id="empty-error"),
    pytest.param({"content": "Skipped", "execution_status": "skipped"}, id="skipped"),
    pytest.param({"content": "ok", "execution_status": "completed"}, id="completed"),
])
@pytest.mark.parametrize("exists", [False, True])
def test_file_summaries_require_completed_tool_results(
        monkeypatch, tmp_path, tool_name, result, exists):
    from app.backends.ms_agent import sessions

    rows = [
        {"role": "user", "content": "make a preview", "seq": 0},
        {"role": "assistant", "tool_calls": [{
            "id": "write", "tool_name": tool_name,
            "arguments": '{"path": "preview.md", "content": "draft"}',
        }], "seq": 1},
    ]
    if result is not None:
        rows.append({"role": "tool", "tool_call_id": "write", "seq": 2, **result})
    rows.append({"role": "assistant", "content": "done", "seq": 3})
    rows.append({"role": "tool", "tool_call_id": "write", "content": "ok",
                 "_source": "compaction", "seq": 4})
    if exists:
        (tmp_path / "preview.md").write_text("pre-existing content")
    project = type("P", (), {"path": str(tmp_path)})()
    sm = type("SM", (),
              {"get_session_log": staticmethod(lambda s: _FakeLog(rows))})()
    monkeypatch.setattr(sessions, "find_session", lambda sid:
                        (project, _FakeSession(), sm))

    expected = ["preview.md"] if result and not result.get("is_error") \
        and result.get("execution_status", "completed") == "completed" else []
    assert sessions.changed_files_in_rows(rows, str(tmp_path)) == expected
    assert sessions._reconstruct(rows, project)[1].changed_files == expected
    assert [a.path for a in sessions.list_artifacts("sid-1")] == expected


def test_file_summaries_keep_completed_writes_in_cancelled_round(
        monkeypatch, tmp_path):
    from app.backends.ms_agent import sessions
    from ms_agent.agent.llm_agent import build_partial_round_records

    rows = [{"role": "user", "content": "make files", "seq": 0}]
    partial = build_partial_round_records([
        {"role": "assistant", "tool_calls": [
            {"id": "saved", "tool_name": "file_system---write_file",
             "arguments": '{"path": "saved.md", "content": "saved"}'},
            {"id": "pending", "tool_name": "file_system---write_file",
             "arguments": '{"path": "pending.md", "content": "pending"}'},
        ]},
        {"role": "tool", "tool_call_id": "saved", "content": "ok"},
    ])
    rows.extend({**row, "seq": i} for i, row in enumerate(partial, 1))
    (tmp_path / "saved.md").write_text("saved")
    project = type("P", (), {"path": str(tmp_path)})()
    sm = type("SM", (),
              {"get_session_log": staticmethod(lambda s: _FakeLog(rows))})()
    monkeypatch.setattr(sessions, "find_session", lambda sid:
                        (project, _FakeSession(), sm))

    assert sessions.changed_files_in_rows(rows, str(tmp_path)) == ["saved.md"]
    assert sessions._reconstruct(rows, project)[1].changed_files == ["saved.md"]
    artifacts = sessions.list_artifacts("sid-1")
    assert [(a.path, a.deleted) for a in artifacts] == [("saved.md", False)]
    (tmp_path / "saved.md").unlink()
    assert [(a.path, a.deleted) for a in sessions.list_artifacts("sid-1")] == [
        ("saved.md", True),
    ]


def test_file_summaries_dedupe_by_successful_write_order(monkeypatch, tmp_path):
    from app.backends.ms_agent import sessions

    rows = [{"role": "user", "content": "make files", "seq": 0}]
    for i, (path, failed) in enumerate([
        ("retry.md", True), ("first.md", False),
        ("retry.md", False), ("first.md", True),
    ]):
        call_id = str(i)
        rows.extend([
            {"role": "assistant", "tool_calls": [{
                "id": call_id, "tool_name": "file_system---write_file",
                "arguments": {"path": path, "content": "draft"},
            }], "seq": i * 2 + 1},
            {"role": "tool", "tool_call_id": call_id,
             "content": "denied" if failed else "ok", "is_error": failed,
             "seq": i * 2 + 2},
        ])
    rows.append({"role": "assistant", "content": "done", "seq": 9})
    project = type("P", (), {"path": str(tmp_path)})()
    sm = type("SM", (),
              {"get_session_log": staticmethod(lambda s: _FakeLog(rows))})()
    monkeypatch.setattr(sessions, "find_session", lambda sid:
                        (project, _FakeSession(), sm))

    expected = ["first.md", "retry.md"]
    assert sessions.changed_files_in_rows(rows, str(tmp_path)) == expected
    assert sessions._reconstruct(rows, project)[1].changed_files == expected
    assert [a.path for a in sessions.list_artifacts("sid-1")] == expected


class _FakeSkill:

    def __init__(self, skill_id, name, content):
        self.skill_id = skill_id
        self.name = name
        self.description = f"{name} desc"
        self.content = content
        self.skill_path = f"/skills/{skill_id}"


class _FakeCatalog:

    def __init__(self, *skills):
        self._skills = {s.skill_id: s for s in skills}

    def get_skill(self, name):
        return self._skills.get(name)


class _CatalogRt:

    def __init__(self, catalog):
        self.agent = type("A", (), {"_skill_catalog": catalog})()


def test_expand_skill_request_two_tiers():
    """Tier 1 (structured ids) and tier 2 (anywhere-in-text token) both expand;
    unknown skills / no catalog fall through as plain text."""
    cat = _FakeCatalog(
        _FakeSkill("writer", "Writer",
                   "---\nname: Writer\n---\nGuide: $ARGUMENTS"))
    rt = _CatalogRt(cat)

    # Tier 1: structured id, /token anywhere in the text; args = text - token.
    kind, content, marker = chat._expand_skill_request(rt, "帮我 /Writer 改写这段",
                                                       ["writer"])
    assert kind == "submit"
    assert "Guide: 帮我 改写这段" in content  # $ARGUMENTS filled, token gone
    assert marker == {
        "original_text": "帮我 /Writer 改写这段",
        "skill_ids": ["writer"]
    }

    # Tier 2: no structured ids — first known /token found mid-text wins.
    kind, content, marker = chat._expand_skill_request(rt, "开始 /writer 润色", [])
    assert kind == "submit" and "User's request: 开始 润色" in content
    assert marker["skill_ids"] == ["writer"]

    # No-arg invocation -> the skill body submits too (the model reads it and
    # acts); the tail line flags the missing input, marker keeps the slash form.
    kind, content, marker = chat._expand_skill_request(rt, "/writer", [])
    assert kind == "submit"
    assert "Use the [Writer] skill" in content
    assert "without additional arguments" in content
    assert marker == {"original_text": "/writer", "skill_ids": ["writer"]}

    # Composer skill pick with no typed text: empty prompt, structured id only.
    # The marker falls back to the slash form for a readable replay bubble.
    kind, content, marker = chat._expand_skill_request(rt, "", ["writer"])
    assert kind == "submit" and "without additional arguments" in content
    assert marker == {"original_text": "/writer", "skill_ids": ["writer"]}

    # Unknown token / unknown structured id / no catalog -> passthrough.
    assert chat._expand_skill_request(rt, "看看 /nope 是什么", []) is None
    assert chat._expand_skill_request(rt, "普通消息", ["nope"]) is None
    assert chat._expand_skill_request(
        type("R", (), {"agent": None})(), "/x", []) is None
    # Mid-word slashes never trigger.
    assert chat._expand_skill_request(rt, "路径 a/writer 之类", []) is None


async def test_stream_message_kind_short_circuits_without_a_turn(monkeypatch):
    """The "message" expansion kind (kept as a fallback for non-submit
    CommandResult types — bare /skill now submits) answers directly: one text
    frame, no enqueued turn, lock released."""
    fake_rt = _FakeRuntime()
    monkeypatch.setattr(chat, "_resolve_or_create", lambda req:
                        (_FakeProject(), _FakeSession()))

    async def _fake_get(project, session):
        monkeypatch.setitem(chat.registry._runtimes, session.id, fake_rt)
        return fake_rt

    monkeypatch.setattr(chat.registry, "get", _fake_get)
    monkeypatch.setattr(
        chat, "_expand_skill_request", lambda rt, prompt, ids:
        ("message", "Skill: Writer", None))

    req = ChatRequest(session_id="sid-1",
                      message=ChatMessage(role="user", content="/writer"))
    frames = [json.loads(f["data"]) async for f in chat.run_turn(req)]
    # The early `session` frame precedes the reply text + terminator.
    assert [f["type"] for f in frames] == ["session", "text", "done"]
    assert frames[1]["content"] == "Skill: Writer"
    # The turn lock is taken for the sync+expand window but released for a
    # direct reply — and no turn was enqueued.
    assert not fake_rt.turn_lock.locked()
    assert fake_rt.input_queue.empty()
    assert fake_rt.watchers == 0


async def test_stream_slash_submit_enqueues_expanded_prompt_with_marker(
        monkeypatch):
    fake_rt = _FakeRuntime()
    monkeypatch.setattr(chat, "_resolve_or_create", lambda req:
                        (_FakeProject(), _FakeSession()))

    async def _fake_get(project, session):
        monkeypatch.setitem(chat.registry._runtimes, session.id, fake_rt)
        return fake_rt

    monkeypatch.setattr(chat.registry, "get", _fake_get)
    the_marker = {"original_text": "/writer go", "skill_ids": ["writer"]}
    monkeypatch.setattr(
        chat, "_expand_skill_request", lambda rt, prompt, ids:
        ("submit", "ENRICHED PROMPT", the_marker))

    req = ChatRequest(session_id="sid-1",
                      message=ChatMessage(role="user",
                                          content="/writer go",
                                          skills=["writer"]))
    frames: list[dict] = []

    async def _consume():
        async for f in chat.run_turn(req):
            frames.append(f)

    task = asyncio.create_task(_consume())
    # The expanded prompt (not the raw "/writer go") is what the agent runs,
    # and the display marker rides alongside for the input source to persist.
    item = await asyncio.wait_for(fake_rt.input_queue.get(), timeout=2)
    assert item == ("ENRICHED PROMPT", the_marker)
    fake_rt.sink.push({"type": rt_mod.TURN_END})
    await asyncio.wait_for(task, timeout=2)


def test_reconstruct_skill_invocation_shows_original_text():
    """History replay shows the user's typed text (from the display marker)
    instead of the expanded skill prompt persisted as the user row."""
    from app.backends.ms_agent.sessions import _reconstruct

    msgs = _reconstruct([
        {
            "_type": "skill_invocation",
            "original_text": "/writer 润色这段",
            "skill_ids": ["writer"],
            "seq": 0
        },
        {
            "role": "user",
            "content": "Use the [Writer] skill located at …",
            "seq": 1
        },
        {
            "role": "assistant",
            "content": "润色好了",
            "seq": 2
        },
    ])
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert msgs[0].content == "/writer 润色这段"  # original, not the wrapper
    assert msgs[1].content == "润色好了"


def _boom(msg):

    async def _fail(*a, **k):
        raise AssertionError(msg)

    return _fail


def test_sync_runtime_skills_picks_up_live_tree_drop(tmp_path):
    """Turn-boundary sync: a skill dropped into the project live tree after the
    agent was built becomes visible to the live catalog (and thus to slash
    expansion + the next system prompt)."""
    from omegaconf import OmegaConf

    from ms_agent.skill.catalog import SkillCatalog
    from ms_agent.skill.runtime import SkillRuntime
    from ms_agent.tui.managed_config import merge_skills_into_config
    from app.backends.ms_agent.common import home

    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    project = _FakeProject()
    project.path = str(proj_dir)

    cfg = OmegaConf.create({})
    merge_skills_into_config(cfg, home(),
                             project.path)  # baked at build: empty
    catalog = SkillCatalog(config=cfg.get("skills"))
    if cfg.get("skills"):
        catalog.load_from_config(cfg.skills)
    skill_runtime = SkillRuntime(catalog=catalog)
    agent = type("A", (), {"config": cfg, "_skill_runtime": skill_runtime})()
    rt = type("RT", (), {"agent": agent})()

    # Mid-session: drop a skill into the project live tree, no skills.json edit.
    tree = proj_dir / ".ms_agent" / "skills" / "late-skill"
    tree.mkdir(parents=True)
    (tree / "SKILL.md").write_text(
        "---\nname: late-skill\ndescription: added mid-session\n---\n# L\n",
        encoding="utf-8",
    )

    assert catalog.get_skill("late-skill") is None
    chat._sync_runtime_skills(rt, project)
    assert catalog.get_skill("late-skill") is not None
    assert skill_runtime.needs_refresh(
    )  # next round rebuilds the system prompt


def test_sync_runtime_skills_skips_known_clean_catalog(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from omegaconf import OmegaConf

    from app.backends.ms_agent.skill_index import skill_index

    calls = []

    class _SkillRuntime:
        def sync_with_config(self, config, *, force=True):
            calls.append(force)
            return False

    project = _FakeProject()
    project.path = str(tmp_path)
    config = OmegaConf.create({"skills": {"sources": [], "disabled": []}})
    agent = SimpleNamespace(
        config=config,
        _skill_runtime=_SkillRuntime(),
        _webui_skill_sync_token="stable-token",
    )
    rt = SimpleNamespace(agent=agent)
    monkeypatch.setattr(
        skill_index,
        "runtime_snapshot",
        lambda *args, **kwargs: SimpleNamespace(
            token="stable-token", trusted=True),
    )

    chat._sync_runtime_skills(rt, project)

    assert calls == [False]


def test_skill_change_token_is_consumed_independently_by_each_runtime(
        tmp_path, monkeypatch):
    from types import SimpleNamespace

    from omegaconf import OmegaConf

    from app.backends.ms_agent.skill_index import skill_index

    calls = []

    class _SkillRuntime:
        def __init__(self, runtime_id):
            self.runtime_id = runtime_id

        def sync_with_config(self, config, *, force=True):
            calls.append((self.runtime_id, force))
            return force

    project = _FakeProject()
    project.path = str(tmp_path)

    def _runtime(runtime_id):
        agent = SimpleNamespace(
            config=OmegaConf.create({
                "skills": {"sources": [], "disabled": []}
            }),
            _skill_runtime=_SkillRuntime(runtime_id),
            _webui_skill_sync_token="old-token",
        )
        return SimpleNamespace(agent=agent)

    monkeypatch.setattr(
        skill_index,
        "runtime_snapshot",
        lambda *args, **kwargs: SimpleNamespace(
            token="new-token", trusted=True),
    )
    first = _runtime("first")
    second = _runtime("second")

    chat._sync_runtime_skills(first, project)
    chat._sync_runtime_skills(second, project)
    chat._sync_runtime_skills(first, project)
    chat._sync_runtime_skills(second, project)

    assert calls == [
        ("first", True),
        ("second", True),
        ("first", False),
        ("second", False),
    ]


def test_untrusted_tracker_state_forces_legacy_full_sync(tmp_path,
                                                        monkeypatch):
    from types import SimpleNamespace

    from omegaconf import OmegaConf

    from app.backends.ms_agent.skill_index import skill_index

    calls = []

    class _SkillRuntime:
        def sync_with_config(self, config, *, force=True):
            calls.append(force)
            return False

    project = _FakeProject()
    project.path = str(tmp_path)
    agent = SimpleNamespace(
        config=OmegaConf.create({
            "skills": {"sources": [], "disabled": []}
        }),
        _skill_runtime=_SkillRuntime(),
        _webui_skill_sync_token="same-token",
    )
    monkeypatch.setattr(
        skill_index,
        "runtime_snapshot",
        lambda *args, **kwargs: SimpleNamespace(
            token="same-token", trusted=False),
    )

    chat._sync_runtime_skills(SimpleNamespace(agent=agent), project)

    assert calls == [True]


def test_tracker_exception_falls_back_to_legacy_full_sync(tmp_path,
                                                          monkeypatch):
    from types import SimpleNamespace

    from omegaconf import OmegaConf

    from app.backends.ms_agent.skill_index import skill_index

    calls = []

    class _SkillRuntime:
        def sync_with_config(self, config, *, force=True):
            calls.append(force)
            return False

    project = _FakeProject()
    project.path = str(tmp_path)
    agent = SimpleNamespace(
        config=OmegaConf.create({
            "skills": {"sources": [], "disabled": []}
        }),
        _skill_runtime=_SkillRuntime(),
        _webui_skill_sync_token="stable-token",
    )

    def _broken_snapshot(*args, **kwargs):
        raise RuntimeError("index unavailable")

    monkeypatch.setattr(skill_index, "runtime_snapshot", _broken_snapshot)

    chat._sync_runtime_skills(SimpleNamespace(agent=agent), project)

    assert calls == [True]
    assert agent._webui_skill_sync_token == "stable-token"


def test_resolve_permission_forwards_allow_always_to_the_handler():
    """The three-way authorization card (deny / always allow / allow once) maps
    each action straight onto the SDK's PermissionAction — notably allow_always,
    which the enforcer persists so later identical calls skip the ask."""
    from ms_agent.permission.handler import PermissionAction

    seen: list[PermissionAction] = []

    class _Handler:
        """Stands in for WebPermissionHandler through its PUBLIC surface.

        Deliberately exposes no ``_pending``: this route used to read that
        private map to decide whether a request was still open, so adding a
        field to it turned every approval click into a 500 while this test —
        mirroring the same internals — kept passing.
        """

        def __init__(self) -> None:
            self._futures = {
                "req-1": asyncio.get_event_loop().create_future()
            }

        def is_awaiting(self, request_id):
            fut = self._futures.get(request_id)
            return fut is not None and not fut.done()

        def resolve(self, request_id, response):
            seen.append(response.action)
            self._futures[request_id].set_result(response)

    async def drive():
        registry = rt_mod.RuntimeRegistry()
        registry._runtimes["s1"] = type("RT", (),
                                        {"permission_handler": _Handler()})()

        assert registry.resolve_permission("s1", "req-1",
                                           "allow_always") is True
        assert seen == [PermissionAction.ALLOW_ALWAYS]
        # Already resolved / unknown request ids are rejected, not re-answered.
        assert registry.resolve_permission("s1", "req-1",
                                           "allow_once") is False
        assert registry.resolve_permission("s1", "nope", "deny") is False
        # An action outside the SDK enum must not resolve the turn.
        registry._runtimes["s2"] = type("RT", (),
                                        {"permission_handler": _Handler()})()
        assert registry.resolve_permission("s2", "req-1",
                                           "allow_forever") is False

    asyncio.run(drive())


def test_reconstruct_replays_tool_row_narration_but_filters_placeholder():
    """Real mid-turn narration on a tool_calls row replays verbatim, but the
    framework's 'Let me do a tool calling.' placeholder (SDK filler for a
    content-less tool-call turn, present in OLD logs) is filtered — it was never
    model output."""
    from app.backends.ms_agent.sessions import _reconstruct

    rows = [
        {
            "role": "user",
            "content": "go",
            "seq": 0
        },
        {
            "role":
            "assistant",
            "content":
            "I'll check the workspace first.",
            "tool_calls": [{
                "id": "c1",
                "tool_name": "file_system---glob",
                "arguments": "{}"
            }],
            "seq":
            1
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "[]",
            "seq": 2
        },
        {
            "role":
            "assistant",
            "content":
            "Let me do a tool calling.",
            "tool_calls": [{
                "id": "c2",
                "tool_name": "file_system---grep",
                "arguments": "{}"
            }],
            "seq":
            3
        },
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": "[]",
            "seq": 4
        },
        {
            "role": "assistant",
            "content": "all done",
            "seq": 5
        },
    ]
    msgs = _reconstruct(rows)
    parts = msgs[1].parts
    # The placeholder row yields NO text part (filtered), so the two tool steps
    # sit adjacent between the real narration and the final summary.
    assert [p.kind for p in parts] == ["text", "step", "step", "text"]
    assert parts[0].text == "I'll check the workspace first."  # real narration
    assert parts[-1].text == "all done"                        # summary
    # The framework placeholder never surfaces as text.
    assert all(p.text != "Let me do a tool calling." for p in parts
               if p.kind == "text")


def test_seal_interrupted_turn_records_loop_end_duration():
    """A cancelled turn never reaches loop_end, so without this the replayed
    "processing Ns" header had no duration to show and rendered 0s. Sealing an
    interrupt records the boundary with the elapsed time up to the stop."""
    import time as _time

    class _LogWithLoopEnd(_FakeLog):

        def __init__(self, messages):
            super().__init__(messages)
            self.loop_ends: list[dict] = []

        def record_loop_end(self, event):
            self.loop_ends.append(event)

    log = _LogWithLoopEnd([
        {"role": "user", "content": "写长文"},
        # Partial answer the SDK persisted when the turn was cancelled.
        {"role": "assistant", "content": "开头…", "interrupted": True},
    ])
    rt = type("RT", (), {})()
    rt.agent = type("A", (), {"session_log": log})()
    rt.session = type("S", (), {"id": "s1"})()
    rt.project = None
    # Turn started ~2s ago on the monotonic clock the seal reads.
    rt.turn_started_at = _time.monotonic() - 2.0

    chat._seal_interrupted_turn(rt)

    assert len(log.loop_ends) == 1, "interrupt must record exactly one loop_end"
    duration = log.loop_ends[0]["duration_ms"]
    assert 1500 <= duration <= 4000, f"elapsed not carried over: {duration}"
    # The turn already ended on an assistant row → no extra placeholder row.
    assert log.get_all_messages()[-1]["content"] == "开头…"


def test_persist_loop_end_is_idempotent_per_turn():
    """One Stop drives BOTH the interrupt seal and the aborted-SSE drain, each
    calling _persist_loop_end_from_log for the same turn. Only ONE loop_end may
    be written (the 'at most one loop_end per turn' invariant)."""
    import time as _t

    class _Log:
        def __init__(self):
            self._all: list[dict] = []
            self._seq = 0

        def _next(self):
            s = self._seq
            self._seq += 1
            return s

        def get_all_messages(self):
            return [r for r in self._all if r.get("_type") is None]

        def append(self, rec):
            rec = {**rec, "seq": self._next()}
            self._all.append(rec)
            return rec["seq"]

        def record_loop_end(self, payload):
            self._all.append({"_type": "loop_end", "seq": self._next(), **payload})

        def get_loop_ends(self):
            return [r for r in self._all if r.get("_type") == "loop_end"]

    log = _Log()
    log.append({"role": "user", "content": "写长文"})
    log.append({"role": "assistant", "content": "开头…", "interrupted": True})
    rt = type("RT", (), {})()
    rt.agent = type("A", (), {"session_log": log})()
    rt.session = type("S", (), {"id": "s1"})()
    rt.project = None
    rt.turn_started_at = _t.monotonic() - 1.0

    chat._persist_loop_end_from_log(rt, "s1")  # e.g. the interrupt seal
    chat._persist_loop_end_from_log(rt, "s1")  # e.g. the aborted-SSE drain

    assert len(log.get_loop_ends()) == 1, "duplicate loop_end for one turn"


def test_interrupt_seals_while_holding_create_lock_and_removes_runtime():
    """The stop (pop + aclose + seal) runs entirely under _create_lock so a
    concurrent get() cannot build a second runtime on the same SessionLog while
    the interrupted turn is still being sealed (which lost the turn's history)."""
    reg = rt_mod.RuntimeRegistry()

    class _RT:
        async def aclose(self):
            pass

    reg._runtimes["s1"] = _RT()

    seen: dict = {}
    orig_seal = chat._seal_interrupted_turn

    def _spy(_rt):
        # interrupt() re-imports this from the chat module at call time, so the
        # patch is picked up; record whether the create lock is held right now.
        seen["locked_during_seal"] = reg._create_lock.locked()

    chat._seal_interrupted_turn = _spy
    try:
        stopped = asyncio.run(reg.interrupt("s1"))
    finally:
        chat._seal_interrupted_turn = orig_seal

    assert stopped is True
    assert seen.get("locked_during_seal") is True  # seal ran with the lock held
    assert "s1" not in reg._runtimes  # runtime removed by the stop


def test_history_step_multi_file_exists_checks_each_path(tmp_path):
    """A multi-file read persists `paths: [...]` and a comma-joined display
    `path`. Existence must be judged per-file (ALL present ⇒ exists), never by
    matching the joined string — which would false-flag every multi-read as a
    deleted file."""
    from app.backends.ms_agent.sessions import _history_step

    (tmp_path / "Dockerfile").write_text("x", encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text("y", encoding="utf-8")
    project = type("P", (), {"path": str(tmp_path)})()

    tc = {
        "id": "c1",
        "tool_name": "file_system---read_file",
        "arguments": json.dumps(
            {"paths": ["Dockerfile", "docker-compose.yml"]}
        ),
    }
    step = _history_step(tc, {}, {}, {}, project)
    assert step is not None
    assert step.meta["paths"] == ["Dockerfile", "docker-compose.yml"]
    # Both files present → exists True (not a false "deleted").
    assert step.meta["exists"] is True
    assert step.meta["path"] == "Dockerfile, docker-compose.yml"

    # One missing → the whole multi-step reads as gone.
    tc2 = {
        "id": "c2",
        "tool_name": "file_system---read_file",
        "arguments": json.dumps({"paths": ["Dockerfile", "gone.txt"]}),
    }
    step2 = _history_step(tc2, {}, {}, {}, project)
    assert step2.meta["exists"] is False


def test_resolve_or_create_touches_existing_session_updated_at(monkeypatch):
    """Reusing a session bumps its ``updated_at``.

    Session lists are ordered by that field, and the SDK only refreshes it
    inside ``SessionManager.update()`` -- appending conversation rows goes
    through SessionLog and leaves the meta file alone. Without the explicit
    touch the timestamp recorded when the title was generated, so an actively
    used conversation never rose to the top of the sidebar.
    """
    touched: list[tuple[str, tuple]] = []

    class _SM:
        def update(self, session_id, **kwargs):
            touched.append((session_id, tuple(sorted(kwargs))))

    session = _FakeSession()
    project = _FakeProject()

    monkeypatch.setattr(chat, "find_session",
                        lambda sid: (project, session, _SM()))
    monkeypatch.setattr(chat, "sm_for", lambda proj: _SM())

    got_project, got_session = chat._resolve_or_create(
        ChatRequest(session_id="sid-1", project_id=None,
                    message=ChatMessage(role="user", content="hi")))

    assert got_project is project and got_session is session
    # Touched exactly once, with NO field kwargs: the call must only move the
    # timestamp, never overwrite the name/status.
    assert touched == [("sid-1", ())]


def test_touch_session_never_raises_when_update_fails(monkeypatch):
    """Ordering is cosmetic -- a failing touch must not break the turn."""

    class _Boom:
        def update(self, *_a, **_k):
            raise RuntimeError("disk full")

    monkeypatch.setattr(chat, "sm_for", lambda proj: _Boom())
    chat._touch_session(_FakeProject(), "sid-1")  # must not raise


def test_permission_handler_announces_a_denial_to_live_viewers():
    """A final refusal must stop every viewer offering obsolete buttons."""
    import asyncio

    from ms_agent.permission.handler import (
        PermissionAction,
        PermissionResponse,
        WebPermissionHandler,
    )

    from app.backends.ms_agent import runtime as runtime_mod

    pushed: list[dict] = []

    class _Sink:
        def push(self, payload: dict) -> None:
            pushed.append(payload)

    handler = runtime_mod._persisting_permission_handler(_Sink(), lambda: None, timeout=0.01)
    asyncio.run(
        handler.ask("code_executor---shell_executor", {"command": "echo aaa"},
                    "", call_id="c1"))

    assert [e["type"] for e in pushed] == ["permission_request", "permission_resolved"]
    assert pushed[1]["state"] == "rejected"
    assert pushed[1]["call_id"] == "c1"
    assert pushed[1]["tool_name"] == "code_executor---shell_executor"


def test_permission_handler_marks_a_timeout_apart_from_a_clicked_deny():
    """Live events and history distinguish a timeout from a deliberate refusal."""
    import asyncio

    from ms_agent.permission.handler import (
        PermissionAction,
        PermissionResponse,
        WebPermissionHandler,
    )

    from app.backends.ms_agent import runtime as runtime_mod

    class _Sink:
        def __init__(self) -> None:
            self.pushed: list[dict] = []

        def push(self, payload: dict) -> None:
            self.pushed.append(payload)

    class _Log:
        def __init__(self) -> None:
            self.records: list[dict] = []

        def record_permission(self, event: dict) -> None:
            self.records.append(event)

    def _run(timeout: bool) -> tuple[_Sink, _Log]:
        sink, log = _Sink(), _Log()
        handler = runtime_mod._persisting_permission_handler(sink, lambda: log, timeout=0.01)

        async def run():
            task = asyncio.create_task(handler.ask("code_executor---shell_executor",
                {"command": "echo aaa"}, "", call_id="c1"))
            await asyncio.sleep(0)
            if not timeout:
                handler.resolve(sink.pushed[0]["request_id"],
                    PermissionResponse(action=PermissionAction.DENY))
            await task

        asyncio.run(run())
        return sink, log

    sink, log = _run(True)
    assert sink.pushed[1]["reason"] == "timeout"
    assert log.records[0]["state"] == "rejected"
    assert log.records[0]["reason"] == "timeout"

    # A deny somebody chose: same state, no reason — the card must not claim it
    # expired.
    sink, log = _run(False)
    assert sink.pushed[1]["state"] == "rejected"
    assert "reason" not in sink.pushed[1]
    assert "reason" not in log.records[0]


def test_permission_handler_announces_approval_before_the_tool_result():
    """Every viewer sees approval without losing the live card's identity."""
    import asyncio

    from ms_agent.permission.handler import (
        PermissionAction,
        PermissionResponse,
        WebPermissionHandler,
    )

    from app.backends.ms_agent import runtime as runtime_mod

    pushed: list[dict] = []

    class _Sink:
        def push(self, payload: dict) -> None:
            pushed.append(payload)

    handler = runtime_mod._persisting_permission_handler(_Sink(), lambda: None)

    async def run():
        task = asyncio.create_task(handler.ask("code_executor---shell_executor",
            {"command": "echo aaa"}, "", call_id="c1"))
        await asyncio.sleep(0)
        handler.resolve(pushed[0]["request_id"],
                        PermissionResponse(action=PermissionAction.ALLOW_ONCE))
        await task

    asyncio.run(run())
    assert [e['type'] for e in pushed] == ['permission_request', 'permission_resolved']
    meta = chat._TurnMapper('sid').map(pushed[1])[0].meta
    assert meta['state'] == 'approved'
    assert meta['request_id'] == pushed[0]['request_id']
    assert meta['call_id'] == 'c1'
    assert 'result' not in meta


@pytest.mark.asyncio
async def test_project_mode_switch_releases_only_matching_live_sessions(tmp_path):
    from types import SimpleNamespace
    from ms_agent.agent.llm_agent import LLMAgent
    from ms_agent.permission.config import PermissionConfig
    from ms_agent.permission.enforcer import PermissionEnforcer
    from ms_agent.permission.memory import PermissionMemory

    registry = rt_mod.RuntimeRegistry()
    registry._loop = asyncio.get_running_loop()
    records, tasks, sinks = [], [], []
    for i, project_id in enumerate(('mine', 'mine', 'other')):
        sink = rt_mod.QueueEventSink()
        log = SimpleNamespace(record_permission=records.append)
        handler = rt_mod._persisting_permission_handler(sink, lambda log=log: log)
        cfg = PermissionConfig(mode='ask')
        enforcer = PermissionEnforcer(cfg, handler,
            PermissionMemory(project_path=str(tmp_path / str(i))))
        agent = LLMAgent.__new__(LLMAgent)
        agent.tool_manager = SimpleNamespace(_permission_mode='ask',
            _permission_config=cfg, _permission_enforcer=enforcer)
        registry._runtimes[str(i)] = SimpleNamespace(
            project=SimpleNamespace(id=project_id), agent=agent, permission_handler=handler)
        tasks.append(asyncio.create_task(enforcer.check('mcp---echo', {}, call_id=f'c{i}')))
        sinks.append(sink)
    await asyncio.sleep(0)
    assert await asyncio.to_thread(registry.set_project_permission_mode, 'mine', 'full-access') == 2
    assert [d.action for d in await asyncio.wait_for(asyncio.gather(*tasks[:2]), 1)] == ['allow', 'allow']
    assert not tasks[2].done()
    assert {r['call_id'] for r in records} == {'c0', 'c1'}
    for i in range(2):
        request, decision = sinks[i]._events
        assert request['request_id'] == decision['request_id']
        assert decision['state'] == 'approved'
        live = chat._TurnMapper('s').map(decision)[0].meta
        replay = chat._TurnMapper('s', resolved_permissions=records).map(request)[0].meta
        assert live == replay
    registry._runtimes['2'].permission_handler.cancel_pending()
    await tasks[2]


@pytest.mark.asyncio
async def test_mode_decisions_preserve_parallel_card_identity_and_replay(tmp_path):
    from ms_agent.permission.config import PermissionConfig
    from ms_agent.permission.enforcer import PermissionEnforcer, PermissionDecision
    from ms_agent.permission.memory import PermissionMemory
    from ms_agent.permission.provider import ProviderDecision

    class Provider:
        async def decide(self, tool, args, context, suggestions):
            return ProviderDecision('deny' if args['i'] else 'allow_once')

    sink, records = rt_mod.QueueEventSink(), []
    class Log:
        record_permission = staticmethod(records.append)
    handler = rt_mod._persisting_permission_handler(sink, Log)
    enforcer = PermissionEnforcer(PermissionConfig(mode='ask'), handler,
        PermissionMemory(project_path=str(tmp_path)), Provider())
    tasks = [asyncio.create_task(enforcer.check('mcp---echo', {'i': i}, call_id=f'c{i}',
        force_decision=PermissionDecision('ask', 'review'))) for i in range(2)]
    await asyncio.sleep(0)
    enforcer.set_mode('auto')
    assert [r.action for r in await asyncio.wait_for(asyncio.gather(*tasks), 1)] == ['allow', 'deny']
    requests = sink._events[:2]
    resolutions = {e['call_id']: e for e in sink._events[2:]}
    assert len(records) == 2
    mapper = chat._TurnMapper('sid')
    for request in requests:
        mapper.map(request)
    for request in reversed(requests):
        live = mapper.map(resolutions[request['call_id']])[0].meta
        replay = chat._TurnMapper('sid', resolved_permissions=records).map(request)[0].meta
        assert live['state'] == replay['state']
        assert live['call_id'] == replay['call_id'] == request['call_id']
        if live['state'] == 'approved':
            assert live['request_id'] == request['request_id']
    assert [e['type'] for e in sink._events] == ['permission_request'] * 2 + ['permission_resolved'] * 2


def test_web_input_source_hands_attachments_to_the_sdk():
    """The composer->SDK seam. ``read_prompt`` still returns a bare ``str``;
    attachments cross through the optional ``take_attachments`` hook, and are
    cleared so a later turn cannot inherit the previous turn's images."""
    import asyncio

    from app.backends.ms_agent import runtime as rt_mod

    async def run():
        queue: asyncio.Queue = asyncio.Queue()
        src = rt_mod.WebInputSource(queue, rt_mod.QueueEventSink())
        atts = [{"type": "image", "path": "user_files/a.png"}]

        await queue.put(("look at this", None, atts))
        assert await src.read_prompt() == "look at this"
        assert src.take_attachments() == atts
        # Taken once only.
        assert src.take_attachments() == []

        # A plain-string item (the overwhelmingly common case) is unchanged and
        # carries no attachments.
        await queue.put("just text")
        assert await src.read_prompt() == "just text"
        assert src.take_attachments() == []

        # A 2-tuple (marker, no attachments) still works.
        await queue.put(("with marker", {"original_text": "orig"}))
        assert await src.read_prompt() == "with marker"
        assert src.take_attachments() == []

    asyncio.run(run())


def test_enqueue_shapes_stay_backward_compatible():
    import asyncio

    from app.backends.ms_agent import runtime as rt_mod

    async def run():
        rt = rt_mod.SessionRuntime.__new__(rt_mod.SessionRuntime)
        rt.input_queue = asyncio.Queue()
        rt.touch = lambda: None

        await rt.enqueue("a")
        assert rt.input_queue.get_nowait() == "a"

        await rt.enqueue("b", marker={"m": 1})
        assert rt.input_queue.get_nowait() == ("b", {"m": 1})

        atts = [{"type": "image", "path": "p.png"}]
        await rt.enqueue("c", attachments=atts)
        assert rt.input_queue.get_nowait() == ("c", None, atts)

    asyncio.run(run())


def test_compose_turn_path_lines_survive_split_attached_roundtrip():
    """Regression: an inline annotation on a ``- <path>`` line made replay parse
    the annotation as part of the path, producing a phantom file card that did
    not exist on disk (and a duplicate of the real one)."""
    from app.backends.ms_agent import sessions

    msg = ChatMessage(
        role="user",
        content="hi",
        files=[
            # A name containing " (" — exactly why the annotation cannot be
            # trimmed back off the path.
            ChatFile(name="screenshot (1).png",
                     path="user_files/screenshot (1).png"),
            ChatFile(name="d.pdf", path="user_files/d.pdf"),
        ],
    )
    prompt, attachments = chat._compose_turn(msg)
    _text, paths = sessions._split_attached(prompt)
    assert paths == ["user_files/screenshot (1).png", "user_files/d.pdf"]
    # And the structured attachment agrees with the parsed path, so the replay
    # merge cannot produce a duplicate.
    assert [a["path"] for a in attachments] == ["user_files/screenshot (1).png"]


# --- reasoning blocks: identity, server-authoritative time, replay safety -----
# The SDK reports `reasoning_ended` only after the whole response drains, so the
# mapper closes the block itself ahead of any frame that proves it ended, and
# names every frame with the block it belongs to.


def test_thought_is_sealed_before_the_frame_that_proves_it_ended():
    m = chat._TurnMapper()
    m.map({"type": "reasoning_started", "_ts": 100.0})
    m.map({"type": "reasoning_delta", "text": "plan it", "_ts": 100.5})
    # The model starts writing a tool call 12s later.
    out = m.map({
        "type": "tool_call_composing",
        "name": "write_file",
        "index": 0,
        "arguments_len": 512,
        "_ts": 112.0,
    })
    assert [c.type for c in out] == ["thought", "step"], (
        "the close frame must be emitted BEFORE the step it precedes")
    close = out[0]
    assert close.content == ""
    assert close.meta["duration"] == 12
    assert close.meta["block"] == 1
    # The SDK's own (late) end event must not open or close anything more.
    assert m.map({"type": "reasoning_ended", "_ts": 118.0}) == []


def test_thought_frames_carry_block_id_and_age():
    m = chat._TurnMapper()
    m.map({"type": "reasoning_started", "_ts": 0.0})
    first = m.map({"type": "reasoning_delta", "text": "a", "_ts": 0.0})[0]
    # Same second: no second age stamp.
    same_second = m.map({"type": "reasoning_delta", "text": "b", "_ts": 0.3})[0]
    later = m.map({"type": "reasoning_delta", "text": "c", "_ts": 7.0})[0]
    assert first.meta["block"] == same_second.meta["block"] == 1
    assert first.meta["elapsed_ms"] == 0
    assert "elapsed_ms" not in same_second.meta
    assert later.meta["elapsed_ms"] == 7000

    # A second block gets its own id and its own clock.
    m.map({"type": "content_delta", "text": "done thinking", "_ts": 10.0})
    m.map({"type": "reasoning_started", "_ts": 20.0})
    second = m.map({"type": "reasoning_delta", "text": "d", "_ts": 20.0})[0]
    assert second.meta["block"] == 2 and second.meta["elapsed_ms"] == 0


def test_image_delivery_does_not_cut_a_thought_in_two():
    """It draws no card and lands mid-reasoning, so it must not seal."""
    m = chat._TurnMapper()
    m.map({"type": "reasoning_started", "_ts": 0.0})
    m.map({"type": "reasoning_delta", "text": "look", "_ts": 0.1})
    out = m.map({
        "type": "image_delivered",
        "index": 0,
        "path": "user_files/a.png",
        "filename": "a.png",
        "state": "delivered",
        "_ts": 1.0,
    })
    assert [c.type for c in out] == ["step"]
    cont = m.map({"type": "reasoning_delta", "text": "ing", "_ts": 2.0})[0]
    assert cont.meta["block"] == 1, "still the same reasoning block"


def test_replay_reports_the_same_durations_as_the_live_pass():
    """What /chat/attach does: same buffered events, fresh mapper — the numbers
    must be identical (measured between the ORIGINAL events)."""
    events = [
        {"type": "reasoning_started", "_ts": 5.0},
        {"type": "reasoning_delta", "text": "think", "_ts": 5.2},
        {"type": "tool_call_composing", "name": "write_file", "index": 0,
         "arguments_len": 300, "_ts": 41.0},
        {"type": "reasoning_ended", "_ts": 44.0},
        {"type": "tool_call_started", "call_id": "c1",
         "name": "file_system---write_file",
         "arguments": {"path": "a.md", "content": "x"}, "_ts": 44.1},
    ]

    def durations(mapper):
        out = []
        for ev in events:
            for c in mapper.map(ev):
                if c.type == "thought" and c.meta.get("duration") is not None:
                    out.append((c.meta["block"], c.meta["duration"]))
        return out

    live = durations(chat._TurnMapper())
    replay = durations(chat._TurnMapper())
    assert live == replay == [(1, 36)]


def test_a_retry_closes_the_block_it_abandons():
    """A retried `step` starts a fresh block; the abandoned one must still be
    closed with the time it really ran."""
    m = chat._TurnMapper()
    m.map({"type": "reasoning_started", "_ts": 0.0})
    m.map({"type": "reasoning_delta", "text": "第一次尝试", "_ts": 1.0})
    # upstream dies; the SDK retries and starts over
    out = m.map({"type": "reasoning_started", "_ts": 9.0})
    assert [c.type for c in out] == ["thought"]
    assert out[0].meta["block"] == 1 and out[0].meta["duration"] == 9
    second = m.map({"type": "reasoning_delta", "text": "第二次尝试", "_ts": 9.0})[0]
    assert second.meta["block"] == 2
    closed = m.map({"type": "error", "message": "RemoteProtocolError", "_ts": 20.0})
    assert [c.type for c in closed] == ["thought", "error"]
    assert closed[0].meta == {"block": 2, "duration": 11, "elapsed_ms": 11000}
