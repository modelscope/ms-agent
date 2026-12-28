from __future__ import annotations

# Copyright (c) ModelScope Contributors. All rights reserved.
import asyncio
import importlib
import inspect
import json
import os.path
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from copy import deepcopy
from omegaconf import DictConfig, OmegaConf
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple, Union

from ms_agent.agent.runtime import Runtime
from ms_agent.callbacks import Callback, callbacks_mapping
from ms_agent.knowledge_search import SirchmunkSearch
from ms_agent.llm import multimodal
from ms_agent.llm.io import run_in_llm_executor
from ms_agent.llm.llm import LLM
from ms_agent.llm.message_text import (append_text, flatten_message_text,
                                       prepend_text)
from ms_agent.llm.utils import Message, ToolResult
from ms_agent.llm.vision import resolve_supports_vision
from ms_agent.memory import Memory, get_memory_meta_safe, memory_mapping
from ms_agent.memory.memory_manager import SharedMemoryManager
from ms_agent.personalization.injector import PersonalizationInjector
from ms_agent.personalization.profile import ProfileManager
from ms_agent.personalization.types import PersonalizationConfig
from ms_agent.project.paths import global_home
from ms_agent.prompting import workspace_files
from ms_agent.prompting.builtin import (BASE_AGENT_PROMPT, LIVE_FILES_HINT,
                                        MEMORY_TOOL_GUIDANCE)
from ms_agent.prompting.model_switch import (capability_signature,
                                             render_capability_change_notice)
from ms_agent.rag.base import RAG
from ms_agent.rag.utils import rag_mapping
from ms_agent.session import ContextAssembler, SessionLog
from ms_agent.session.context_assembler import ContextBudgetExceeded
from ms_agent.session.strategies import SummaryCompactor, ToolOutputPruner
from ms_agent.skill.catalog import SkillCatalog
from ms_agent.skill.prompt_injector import SkillPromptInjector
from ms_agent.skill.runtime import SkillRuntime
from ms_agent.skill.search import SkillSearchEngine
from ms_agent.skill.skill_tools import SkillToolSet
from ms_agent.tools import ToolManager
from ms_agent.ui.events import (ContentDelta, ContentEnd, ContextCompacted,
                                ErrorRaised, ImageDelivered, Notice, PlanEntry,
                                PlanUpdated, ReasoningDelta, ReasoningEnded,
                                ReasoningStarted, ToolCallCompleted,
                                ToolCallComposing, ToolCallStarted,
                                TurnCompleted, UsageInfo)
from ms_agent.utils import (async_retry, is_retryable_error, read_history,
                            save_history)
from ms_agent.utils.atomic_file import atomic_write_json
from ms_agent.utils.constants import DEFAULT_TAG, DEFAULT_USER
from ms_agent.utils.llm_utils import exception_summary
from ms_agent.utils.logger import get_logger
from ms_agent.utils.snapshot import take_snapshot
from ms_agent.utils.task_manager import TaskManager
from ..config.config import Config, ConfigLifecycleHandler
from .base import Agent

logger = get_logger()

_MISSING_ENABLE_SNAPSHOTS = object()

# Neutral, model-facing placeholder for an interrupted round that produced no
# visible content. UIs should render rows flagged ``interrupted`` from their
# metadata (not this literal), so the placeholder never needs localization.
INTERRUPTED_PLACEHOLDER = '[interrupted]'
_INTERRUPTED_TOOL_RESULT = '[Interrupted: tool execution was cancelled]'
# One keyless episode prints the setup paragraph once. Startup and the
# first message share that copy. Building a client, or clearing a key,
# ends the episode so the next one can speak.
_credential_notice_sent = False


def reset_credential_notice() -> None:
    """End the current keyless episode so the next one can speak once."""
    global _credential_notice_sent
    _credential_notice_sent = False


def build_partial_round_records(
        rows: List[Dict[str, Any]],
        marker: str = 'interrupted') -> List[Dict[str, Any]]:
    """Turn an unfinished round's in-memory rows into protocol-valid log records.

    ``marker`` is the boolean key stamped on every produced record, naming *why*
    the round ended early: ``interrupted`` (user Stop / cancellation) or
    ``errored`` (the turn raised). UIs badge these differently, so an API
    failure must not be sealed as an interruption.

    ``rows`` are the ``_msg_to_dict`` serializations of ``messages[pre_step_len:]``
    at cancellation time. Rules (each keeps replay valid on BOTH transports):

    - assistant ``tool_calls`` are kept only when their ``arguments`` parse as
      JSON (an interrupted openai-compat stream can leave truncated argument
      deltas) and they carry an id; every kept call that has no real result row
      in the segment gets a synthesized ``role:"tool"`` error result — Anthropic
      rejects a replayed ``tool_use`` without a ``tool_result`` in the next user
      message, and OpenAI equally requires a tool row per call id.
    - partial ``reasoning_content`` without a ``reasoning_signature`` moves to
      ``interrupted_reasoning`` (display-only): Anthropic thinking replay
      rejects a thinking block whose signature is missing, and the signature is
      only assigned at message_stop — which an interrupt never reached.
    - an empty segment (cancelled before the first chunk) or an assistant row
      with no content and no kept calls gets the neutral placeholder content so
      the turn reads as closed (an empty assistant block would be rejected on
      Anthropic replay, and a dangling user row would be re-answered on resume).
    - every row is flagged ``<marker>: true`` — an extra key that survives in
      the log for UI replay but is filtered out of the LLM context rebuild.
    """
    present_results = {
        row.get('tool_call_id')
        for row in rows
        if row.get('role') == 'tool' and row.get('tool_call_id')
    }
    records: List[Dict[str, Any]] = []
    for row in rows:
        rec = dict(row)
        rec[marker] = True
        if rec.get('role') != 'assistant':
            records.append(rec)
            continue
        kept_calls = []
        for tc in rec.get('tool_calls') or []:
            if not isinstance(tc, dict) or not tc.get('id'):
                continue
            args = tc.get('arguments')
            if isinstance(args, dict):
                kept_calls.append(tc)
                continue
            try:
                json.loads(args or '')
            except (TypeError, ValueError):
                continue
            kept_calls.append(tc)
        if kept_calls:
            rec['tool_calls'] = kept_calls
        else:
            rec.pop('tool_calls', None)
        if rec.get('reasoning_content') and not rec.get('reasoning_signature'):
            rec['interrupted_reasoning'] = rec.pop('reasoning_content')
        if not rec.get('content') and not kept_calls:
            # Neutral filler so the round reads as closed on replay AND stays a
            # protocol-valid assistant message on resume (empty content is
            # rejected on Anthropic; a dangling user row would be re-answered).
            # ``content_placeholder`` lets UIs identify this as synthetic filler
            # by a structured flag rather than string-matching the literal.
            rec['content'] = INTERRUPTED_PLACEHOLDER
            rec['content_placeholder'] = True
        records.append(rec)
        for tc in kept_calls:
            if tc.get('id') in present_results:
                continue
            records.append({
                'role': 'tool',
                'content': _INTERRUPTED_TOOL_RESULT,
                'tool_call_id': tc.get('id'),
                'name': tc.get('tool_name', ''),
                'is_error': True,
                marker: True,
            })
    if not records:
        records.append({
            'role': 'assistant',
            'content': INTERRUPTED_PLACEHOLDER,
            'content_placeholder': True,
            marker: True,
        })
    return records


class LLMAgent(Agent):
    """
    An agent designed to run LLM-based tasks with support for tools, memory,
    planning, callbacks, and skill integration.

    This class provides a full lifecycle for running an LLM agent, including:
    - Prompt preparation
    - Chat history management
    - External tool calling
    - Memory retrieval and updating
    - Stream or non-stream response generation
    - Callback hooks at various stages of execution
    - Skill system: skill discovery (skills_list), viewing (skill_view),
      and management (skill_manage) as standard tools

    Args:
        config (DictConfig): Pre-loaded configuration object.
        tag (str): The name of this class defined by the user.
        trust_remote_code (bool): Whether to trust remote code if any.
        **kwargs: Additional keyword arguments passed to the parent Agent constructor.

    Skills Configuration (in config.skills):
        path: Path(s) to skill directories or ModelScope repo IDs.
        sources: Structured source list (type, path, repo_id, url, etc.).
        auto_discover: Auto-scan CWD/skills/ directory.
        enable_manage: Enable skill_manage tool for runtime CRUD.
        whitelist: Skill ID whitelist (null=all, []=none, [ids]=specific).
        disabled: List of disabled skill IDs.
    """

    AGENT_NAME = 'LLMAgent'

    # Deprecated: the base slot now falls back to prompting.builtin
    # BASE_AGENT_PROMPT; kept only for external references.
    DEFAULT_SYSTEM = 'You are a helpful assistant.'

    DEFAULT_MAX_CHAT_ROUND = 20

    @staticmethod
    def _coerce_enable_snapshots_value(value: Any) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in ('1', 'true', 'yes', 'on')
        return bool(value)

    @staticmethod
    def resolve_enable_snapshots(config: Any) -> bool:
        """Resolve whether to take automatic pre-task snapshots.

        Default is off: there is no CLI/TUI rollback UI, and snapshotting
        the work tree (especially ``$HOME``) burns disk. Set
        ``enable_snapshots: true`` to opt in. An explicit value always wins
        (including string forms like ``\"false\"`` coerced to boolean).
        """
        if OmegaConf.is_config(config):
            raw = OmegaConf.select(
                config, 'enable_snapshots', default=_MISSING_ENABLE_SNAPSHOTS)
            if raw is not _MISSING_ENABLE_SNAPSHOTS and raw is not None:
                return LLMAgent._coerce_enable_snapshots_value(raw)
            return False
        if isinstance(config, dict):
            if 'enable_snapshots' in config and config[
                    'enable_snapshots'] is not None:
                return LLMAgent._coerce_enable_snapshots_value(
                    config['enable_snapshots'])
        return False

    TOTAL_PROMPT_TOKENS = 0
    TOTAL_COMPLETION_TOKENS = 0
    TOTAL_CACHED_TOKENS = 0
    TOTAL_CACHE_CREATION_INPUT_TOKENS = 0
    TOTAL_REASONING_TOKENS = 0
    LAST_PROMPT_TOKENS = 0
    LAST_COMPLETION_TOKENS = 0
    LAST_REASONING_TOKENS = 0
    TOKEN_LOCK = asyncio.Lock()

    def __init__(
        self,
        config: DictConfig = DictConfig({}),
        tag: str = DEFAULT_TAG,
        trust_remote_code: bool = False,
        **kwargs,
    ):
        if not hasattr(config, 'llm'):
            default_yaml = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), 'agent.yaml')
            llm_config = Config.from_task(default_yaml)
            # This implicit merge only borrows the default definition's
            # plumbing (llm/tools/callbacks) for partial configs. Its
            # environment contract (personalization.enabled) must NOT ride
            # along: workspace files apply only when the default assistant is
            # the *explicit* definition (bare run / tui / webui resolve), or
            # when the caller's own config opts in.
            if hasattr(llm_config, 'personalization'):
                from omegaconf import open_dict
                with open_dict(llm_config):
                    del llm_config['personalization']
            config = OmegaConf.merge(llm_config, config)
        super().__init__(config, tag, trust_remote_code)
        self.callbacks: List[Callback] = []
        self.tool_manager: Optional[ToolManager] = None
        self.task_manager: Optional[TaskManager] = None
        self._tools_cleaned = False
        self.memory_tools: List[Memory] = []
        self.rag: Optional[RAG] = None
        self.knowledge_search: Optional[SirchmunkSearch] = None
        self.llm: Optional[LLM] = None
        self.runtime: Optional[Runtime] = None
        self.session_log: Optional[SessionLog] = None
        self.context_assembler: Optional[ContextAssembler] = None
        self._decision_client = None
        # A run-scoped factory lets embedded hosts inject a typed provider
        # without putting its credentials in session data or global settings.
        self._decision_client_factory = kwargs.get('decision_client_factory')
        self._decision_supervisor = None
        self._hint_tools = set()
        self.context_operation: Optional[Dict[str, Any]] = None
        self.max_chat_round: int = 0
        self.load_cache = kwargs.get('load_cache', False)
        self.config.load_cache = self.load_cache
        self.mcp_server_file = kwargs.get('mcp_server_file', None)
        self.mcp_config: Dict[str, Any] = self.parse_mcp_servers(
            kwargs.get('mcp_config', {}))
        self.mcp_client = kwargs.get('mcp_client', None)
        self.mcp_runtime = kwargs.get('mcp_runtime', None)
        self.config_handler = self.register_config_handler()

        # Skill system (initialized in prepare_skills)
        self._skill_catalog = None
        self._skill_injector = None
        # Conditional system-prompt segment; set by _register_memory_tool once
        # the memory tool actually registered (never mutates config.prompt).
        self._memory_guidance = ''
        self._semantic_guidance = ''
        self._rollback_messages: Optional[List[Message]] = None

        # Skill runtime (initialized in prepare_skills)
        self._skill_runtime: Optional[SkillRuntime] = None
        self._plugin_runtime = None

        # Slash-command router for interactive input (lazily built)
        self._command_router = None

        # Whether this run is an interactive session (resolved in run_loop).
        # Gates both the initial >>> prompt and the mid-turn InputCallback.
        self._interactive = False

        # Optional injected PermissionHandler (TUI/WebUI/Server). When None,
        # _select_permission_handler() picks by mode + interactivity.
        self._permission_handler = kwargs.get('permission_handler', None)

        # Optional injected QuestionHandler (TUI/WebUI/Server) — the seam the
        # ask_user_question tool consults. When None nobody can be asked, and
        # the tool is not registered at all (see ToolManager).
        self._question_handler = kwargs.get('question_handler', None)

        # Structured event sink — the UI-agnostic output seam (ms_agent.ui).
        # When set, the agent emits semantic AgentEvents (content / reasoning /
        # tool / ...) that a TUI renders and a WebUI backend forwards. When
        # None, output goes to stdout (current CLI behavior, byte-identical).
        # This is the seam that validates the WebUI contract.
        self._event_sink = kwargs.get('event_sink', None)

        # Async input source (awaitable read_prompt). When set, the interactive
        # loop reads the next prompt through it (TUI now, WebUI queue later),
        # so the read never blocks the event loop or fights the renderer for
        # the terminal — the enabling seam for the native (route-A) lifecycle.
        # When None, the legacy sync console_io / input() path is used.
        self._input_source = kwargs.get('input_source', None)
        self._input_controller = kwargs.get('input_controller', None)

        # Attachments belonging to the FIRST user turn, parked between the
        # interactive read in run_loop and create_messages (whose input is a
        # bare string). Cleared as soon as create_messages consumes them, so a
        # later turn can never inherit the first turn's images. Mid-conversation
        # turns bypass this entirely — InputCallback builds their Message.
        self._pending_attachments: List[Dict[str, Any]] = []

        # Personalization (lazy-loaded in _build_personalization_section)
        self._profile_manager = ProfileManager()

        # Per-source fingerprints of the hot-reloadable head files as of the
        # last state the model was told about (None until initialized from the
        # session sidecar or the first build). Drift against this baseline
        # fires a durable update notice on the next user turn.
        self._prompt_surface: Optional[Dict[str, str]] = None
        # TUI assigns this. Called after the user turn is in hand and before
        # it is persisted, and once before the opening create_messages.
        # None on WebUI and every other host.
        self._on_user_turn = None
        self._llm_fp: Optional[str] = None
        self._mcp_fp: Optional[str] = None

    async def _acquire_skill_usage(self):
        from ms_agent.config.skills_manager import SkillsConfigManager
        from ms_agent.skill.management.io import complete_io
        from ms_agent.skill.management.usage import (SkillUseLease,
                                                     close_skill_lease)
        from ms_agent.skill.sources import SkillSourceType, parse_skill_source
        from ms_agent.utils.workspace_context import resolve_workspace_root

        if getattr(self, '_skill_usage', None) is not None:
            return
        manager = SkillsConfigManager(str(global_home()))
        skills = getattr(self.config, 'skills', None)
        paths = []
        sources = getattr(skills, 'sources', None)
        if sources:
            paths.extend(
                source.path for source in sources
                if getattr(source, 'enabled', True)
                and source.type == SkillSourceType.LOCAL_DIR.value
                and getattr(source, 'path', None))
        else:
            raw_paths = getattr(skills, 'path', None) or []
            if isinstance(raw_paths, str):
                raw_paths = [raw_paths]
            for raw in raw_paths:
                source = parse_skill_source(str(raw))
                if source.type == SkillSourceType.LOCAL_DIR and source.path:
                    paths.append(source.path)
        lease = SkillUseLease(
            manager=manager,
            project_path=str(resolve_workspace_root(self.config)),
            input_paths=paths)
        try:
            await complete_io(lease.__enter__)
        except BaseException:
            close_skill_lease(lease)
            raise
        self._skill_usage = lease

    def _release_skill_usage(self):
        from ms_agent.skill.management.usage import close_skill_lease

        lease = getattr(self, '_skill_usage', None)
        if lease is not None:
            close_skill_lease(lease)
            self._skill_usage = None

    async def prepare_skills(self):
        """Initialize the skill system from config.skills.

        Sets up SkillCatalog, SkillPromptInjector, and registers
        SkillToolSet into ToolManager.
        """
        if not hasattr(self.config, 'skills') or not self.config.skills:
            return

        skills_config = self.config.skills
        self._skill_catalog = SkillCatalog(config=skills_config)
        self._skill_catalog.load_from_config(skills_config)

        prompt_injection = getattr(skills_config, 'prompt_injection', 'all')
        update_notice = bool(getattr(skills_config, 'update_notice', False))
        self._skill_injector = SkillPromptInjector(
            self._skill_catalog,
            prompt_injection=prompt_injection,
            update_notice=update_notice)

        search_cfg = getattr(skills_config, 'search', None)
        search_backend = getattr(search_cfg, 'backend',
                                 'bm25') if search_cfg else 'bm25'
        search_kwargs = {}
        if search_cfg:
            if hasattr(search_cfg, 'embed_model'):
                search_kwargs['embed_model'] = search_cfg.embed_model
            if hasattr(search_cfg, 'fusion'):
                search_kwargs['fusion'] = search_cfg.fusion
        search_engine = SkillSearchEngine(
            self._skill_catalog, backend=search_backend, **search_kwargs)

        enable_manage = getattr(skills_config, 'enable_manage', False)
        skill_toolset = SkillToolSet(
            self.config,
            self._skill_catalog,
            enable_manage=enable_manage,
            tool_manager=self.tool_manager,
            search_engine=search_engine)
        await skill_toolset.connect()
        self.tool_manager.register_tool(skill_toolset)

        # Index just this newly added tool into the live registry; a full
        # reindex_tool() would re-touch already-indexed (and runtime-owned MCP)
        # tools.
        await self.tool_manager.index_extra_tool(skill_toolset)

        self._check_skill_tool_dependencies()

        self._skill_runtime = SkillRuntime(
            catalog=self._skill_catalog,
            injector=self._skill_injector,
        )
        # Notice mode: the host announces skill changes inside the
        # conversation, so the system prompt stays byte-stable per session
        # (tail-only updates; prefix cache never breaks).
        self._skill_runtime.head_refresh_enabled = not update_notice
        self._skill_runtime.set_system_content_builder(
            self._build_system_content)
        if getattr(self, '_plugin_runtime', None) is not None:
            self._plugin_runtime.skill_runtime = self._skill_runtime
            self._plugin_runtime._sync_skill_runtime(self.config)
        self._publish_skill_runtime()

    def _publish_skill_runtime(self) -> None:
        """Slash commands see Runtime, the same way they see MCP.

        Disk scan stays the fallback until a session has loaded skills.
        """
        session = getattr(self, 'runtime', None)
        if session is not None and self._skill_runtime is not None:
            session._skill_runtime = self._skill_runtime

        # Wire /skill-name slash commands. Without this the SkillCommandBridge
        # is never registered and `/skill-id args` falls through to the model as
        # raw text (only "works" when the skill happens to be in the system
        # prompt). Registering it makes `/skill-id` dispatch to SUBMIT_PROMPT,
        # including *disabled* skills (per meeting decision). The bridge is the
        # only router interceptor (plugins use register()), so reset first to
        # rebind to the current catalog across restarts without duplicates.
        from ms_agent.command.skill_bridge import SkillCommandBridge
        router = self._get_command_router()
        router._interceptors.clear()
        SkillCommandBridge(self._skill_catalog).register(router)

    def _build_system_content(self) -> str:
        """Build the full system prompt content.

        Layering (docs: prompt-context design-final §2):
        ① BASE — explicit ``prompt.system`` replaces the built-in base prompt
          (and only this layer);
        ② SOUL.md persona + ③④⑤ instructions/profile files — environment
          layers, gated by ``personalization.enabled`` (schema default false;
          the packaged default agent.yaml opts in);
        ⑥ memory guidance — conditional, present only after the memory tool
          registered (see _register_memory_tool);
        ⑦ skill section — unchanged.
        Used by create_messages() and SkillRuntime.maybe_refresh_system_prompt().
        """
        content = self.system or BASE_AGENT_PROMPT
        sections = {}

        if self._personalization_enabled():
            soul = workspace_files.soul_content()
            if soul:
                content += '\n\n' + soul
            personalization = self._build_personalization_section()
            if personalization:
                sections['instructions'] = personalization
                content += '\n\n' + personalization
            if soul or personalization:
                # Self-knowledge of the hot-reload contract; without it the
                # model tends to tell users its prompt is a static snapshot.
                # {home} resolves the logical ~/.ms_agent labels to the real
                # directory so agent-side edits target the right files.
                content += '\n\n' + LIVE_FILES_HINT.format(
                    home=str(global_home()))

        internals = self._build_workspace_internals_section()
        if internals:
            content += '\n\n' + internals

        if self._memory_guidance:
            content += '\n\n' + self._memory_guidance
        if getattr(self, '_semantic_guidance', ''):
            content += '\n\n' + self._semantic_guidance

        if self._skill_injector:
            # Through the runtime when present: in update_notice mode it pins
            # the skill section to its session-start snapshot (byte-stable;
            # changes go through in-conversation notices) while the rest of
            # the head stays hot-reloadable.
            if self._skill_runtime is not None:
                skill_section = self._skill_runtime.build_skill_section()
            else:
                skill_section = self._skill_injector.build_skill_prompt_section(
                )
            if skill_section:
                sections['skills'] = skill_section
                content += '\n\n' + skill_section

        # Attribute only sections of the exact prompt that was assembled.
        # Keep the text in memory. The session snapshot stores counts only.
        self._system_sections = (content, sections)
        return content

    def _build_workspace_internals_section(self) -> str:
        """Describe where the framework's own records live.

        Which of the two descriptions applies is decided by where the session
        log ACTUALLY writes, not by what the working directory happens to
        contain: a mounted project may well have a user-owned ``sessions/``
        directory of its own, and describing that as framework transcripts
        would be false. The directory-existence check is only the fallback for
        callers that run without a session log.
        """
        from ms_agent.prompting.builtin import (FORK_PLAN_HINT,
                                                SESSION_PLAN_HINT,
                                                TRANSCRIPTS_INSIDE,
                                                TRANSCRIPTS_OUTSIDE,
                                                WORKSPACE_RECORDS_HINT)
        from ms_agent.utils.workspace_context import resolve_workspace_root

        try:
            workspace_root = Path(resolve_workspace_root(self.config))
        except Exception:  # noqa: BLE001 - never break prompt assembly
            return ''
        try:
            home = str(global_home())
        except Exception:  # noqa: BLE001
            home = '~/.ms_agent'

        directory = getattr(
            getattr(self, 'session_log', None), 'directory', None)
        records_inside = None
        if directory is not None:
            try:
                Path(directory).relative_to(workspace_root)
                records_inside = True
            except ValueError:
                records_inside = False
        if records_inside is None:
            # No session log to consult (bare SDK / tests): fall back to the
            # managed layout's signature.
            if not (workspace_root / 'sessions').is_dir():
                return ''
            records_inside = True

        if records_inside:
            # The directory the log is actually writing to, not the agent's
            # tag: naming a path that does not exist is worse than naming
            # none, since the model will go looking for it.
            session_dir = Path(directory).name if directory else None
            if not session_dir:
                session_dir = getattr(self.runtime, 'session_id', None)
            transcripts_where = TRANSCRIPTS_INSIDE.format(
                session_line=(
                    f' This conversation is `sessions/{session_dir}/`.'
                    if session_dir else ''))
        else:
            transcripts_where = TRANSCRIPTS_OUTSIDE.format(
                session_dir=str(Path(directory)))

        section = WORKSPACE_RECORDS_HINT.format(
            transcripts_where=transcripts_where, home=home)
        todo = getattr(getattr(self.config, 'tools', None), 'todo_list', None)
        if todo is not None and not getattr(todo, 'mcp', False):
            plan_json = getattr(todo, 'plan_filename', None)
            plan_md = getattr(todo, 'plan_md_filename', None)
            if plan_json and plan_md:
                output_dir = str(
                    getattr(self.config, 'output_dir', workspace_root))
                section += '\n\n' + SESSION_PLAN_HINT.format(
                    plan_json=os.path.abspath(
                        os.path.join(output_dir, plan_json)),
                    plan_md=os.path.abspath(os.path.join(output_dir, plan_md)))
                get_metadata = getattr(
                    getattr(self, 'session_log', None), 'get_metadata', None)
                if get_metadata and get_metadata().get(
                        'fork_after_seq') is not None:
                    section += ' ' + FORK_PLAN_HINT
        return section

    def _check_skill_tool_dependencies(self):
        """Warn if skills are enabled but essential tools are missing."""
        if (not self._skill_catalog
                or not self._skill_catalog.get_enabled_skills()):
            return

        has_tools = hasattr(self.config, 'tools') and self.config.tools
        warnings = []

        if not has_tools or not hasattr(self.config.tools, 'file_system'):
            warnings.append('file_system (read_file, write_file) - needed for '
                            'reading skill scripts and writing outputs')

        if not has_tools or not hasattr(self.config.tools, 'code_executor'):
            warnings.append(
                'code_executor (python, shell execution) - needed for '
                'running skill scripts')

        if warnings:
            logger.warning(
                'Skills are configured but the following recommended tools '
                'are not enabled. Skills that depend on these tools may not '
                'work correctly:\n' + '\n'.join(f'  - {w}' for w in warnings)
                + "\nAdd them to your agent config under 'tools:' to enable.")

    def _clear_read_caches(self) -> None:
        """Clear FileSystemTool read dedup caches after disk state changes."""
        if self.tool_manager is None:
            return
        for tool in self.tool_manager.extra_tools:
            if hasattr(tool, '_read_cache'):
                tool._read_cache.clear()

    def consume_rollback_messages(self) -> Optional[List[Message]]:
        """Return and clear pending in-memory history after rollback."""
        messages = self._rollback_messages
        self._rollback_messages = None
        return messages

    def _apply_pending_rollback(self,
                                messages: List[Message]) -> List[Message]:
        pending = self.consume_rollback_messages()
        return pending if pending is not None else messages

    def rollback(self,
                 commit_hash: str) -> tuple[bool, Optional[List[Message]]]:
        """Restore output_dir to snapshot and truncate message history.

        Returns:
            (success, truncated_messages). On success, truncated_messages is
            the history that should drive the active run_loop; the next step
            will pick it up automatically via _apply_pending_rollback().
        """
        from ms_agent.utils.snapshot import restore_snapshot
        ok, message_count = restore_snapshot(self.output_dir, commit_hash)
        if not ok:
            return False, None
        # Truncate saved history to the message count at snapshot time
        _, saved_messages = read_history(self.output_dir, self.tag)
        if saved_messages and message_count < len(saved_messages):
            save_history(self.output_dir, self.tag, self.config,
                         saved_messages[:message_count])
        self._clear_read_caches()
        _, truncated = read_history(self.output_dir, self.tag)
        self._rollback_messages = truncated
        return True, truncated

    def register_callback(self, callback: Callback):
        """
        Register a new callback to be triggered during the agent's lifecycle.

        Args:
            callback (Callback): The callback instance to add.
        """
        self.callbacks.append(callback)

    def parse_mcp_servers(self, mcp_config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Parse MCP server configurations from a file or dictionary.

        Args:
            mcp_config (Dict[str, Any]): Raw MCP configuration data.

        Returns:
            Dict[str, Any]: Merged configuration including file-based overrides.
        """
        mcp_config = mcp_config or {}
        if self.mcp_server_file is not None and os.path.isfile(
                self.mcp_server_file):
            with open(self.mcp_server_file, 'r') as f:
                config = json.load(f)
                config.update(mcp_config)
                return config
        return mcp_config

    @contextmanager
    def config_context(self):
        if self.config_handler is not None:
            self.config = self.config_handler.task_begin(self.config, self.tag)
        yield
        if self.config_handler is not None:
            self.config = self.config_handler.task_end(self.config, self.tag)

    def register_config_handler(self) -> Optional[ConfigLifecycleHandler]:
        """
        Registers a `ConfigLifecycleHandler` based on the configuration's `handler` field.

        This method dynamically imports and instantiates a subclass of `ConfigLifecycleHandler`
        defined in an external module. Requires `trust_remote_code=True` and a valid `local_dir`.

        Raises:
            AssertionError: If the handler cannot be found or loaded due to security restrictions or invalid paths.
        """
        handler_file = getattr(self.config, 'handler', None)
        if handler_file is not None:
            local_dir = self.config.local_dir
            assert self.config.trust_remote_code, (
                f'[External Code]A Config Lifecycle handler '
                f'registered in the config: {handler_file}. '
                f'\nThis is external code, if you trust this workflow, '
                f'please specify `--trust_remote_code true`')
            assert (
                local_dir is not None
            ), 'Using external py files, but local_dir cannot be found.'
            if local_dir not in sys.path:
                sys.path.insert(0, local_dir)

            handler_module = importlib.import_module(handler_file)
            module_classes = {
                name: cls
                for name, cls in inspect.getmembers(handler_module,
                                                    inspect.isclass)
            }
            handler = None
            for name, handler_cls in module_classes.items():
                if (handler_cls.__bases__[0] is ConfigLifecycleHandler
                        and handler_cls.__module__ == handler_file):
                    handler = handler_cls()
            assert (
                handler is not None
            ), f'Config Lifecycle handler class cannot be found in {handler_file}'
            return handler
        return None

    def register_callback_from_config(self):
        """
        Dynamically load and instantiate callbacks defined in the configuration.

        Raises:
            AssertionError: If untrusted external code is referenced without permission.
        """
        local_dir = self.config.local_dir if hasattr(self.config,
                                                     'local_dir') else None
        if hasattr(self.config, 'callbacks'):
            callbacks = self.config.callbacks or []
            for _callback in callbacks:
                subdir = os.path.dirname(_callback)
                assert (
                    local_dir is not None
                ), 'Using external py files, but local_dir cannot be found.'
                if subdir:
                    subdir = os.path.join(local_dir, str(subdir))
                _callback = os.path.basename(_callback)
                if _callback not in callbacks_mapping:
                    if not self.trust_remote_code:
                        raise AssertionError(
                            '[External Code Found] Your config file contains external code, '
                            'instantiate the code may be UNSAFE, if you trust the code, '
                            'please pass `trust_remote_code=True` or `--trust_remote_code true`'
                        )
                    if local_dir not in sys.path:
                        sys.path.insert(0, local_dir)
                    if subdir and subdir not in sys.path:
                        sys.path.insert(0, subdir)
                    if _callback.endswith('.py'):
                        _callback = _callback[:-3]
                    callback_file = importlib.import_module(_callback)
                    module_classes = {
                        name: cls
                        for name, cls in inspect.getmembers(
                            callback_file, inspect.isclass)
                    }
                    for name, cls in module_classes.items():
                        # Find cls which base class is `Callback`
                        if issubclass(
                                cls, Callback) and cls.__module__ == _callback:
                            self.callbacks.append(cls(self.config))  # noqa
                elif _callback == 'input_callback':
                    # Interactive input is gated by the resolved interactive
                    # mode (see _resolve_interactive), not by mere presence in
                    # `callbacks:`, and shares the agent's single router so the
                    # initial-prompt and mid-turn paths never diverge.
                    if self._interactive:
                        self.callbacks.append(callbacks_mapping[_callback](
                            self.config,
                            persist_context=self._persist_manual_compaction,
                            command_router=self._get_command_router(),
                            input_source=self._input_source,
                            event_sink=self._event_sink))
                else:
                    self.callbacks.append(callbacks_mapping[_callback](
                        self.config))

        # Ensure interactive input is available whenever this is an interactive
        # session, even if the config never listed `input_callback`.
        input_cls = callbacks_mapping.get('input_callback')
        if (self._interactive and input_cls is not None and
                not any(isinstance(cb, input_cls) for cb in self.callbacks)):
            self.callbacks.append(
                input_cls(
                    self.config,
                    persist_context=self._persist_manual_compaction,
                    command_router=self._get_command_router(),
                    input_source=self._input_source,
                    event_sink=self._event_sink))

    async def on_task_begin(self, messages: List[Message]):
        self.log_output(f'Agent {self.tag} task beginning.')
        if self.resolve_enable_snapshots(self.config):
            _user_content = next(
                (flatten_message_text(getattr(m, 'content', ''))[:80]
                 for m in messages if getattr(m, 'role', '') == 'user'),
                '',
            )
            take_snapshot(
                self.output_dir,
                f'[pre] {_user_content}'
                if _user_content else '[pre] new task',
                message_count=len(messages),
            )
        await self.loop_callback('on_task_begin', messages)

    async def on_task_end(self, messages: List[Message]):
        self.log_output(f'Agent {self.tag} task finished.')
        await self.loop_callback('on_task_end', messages)

    async def on_generate_response(self, messages: List[Message]):
        await self.loop_callback('on_generate_response', messages)

    async def on_tool_call(self, messages: List[Message]):
        await self.loop_callback('on_tool_call', messages)

    async def after_tool_call(self, messages: List[Message], **kwargs):
        if await self._consume_steering(messages):
            await self.loop_callback('after_tool_call', messages)
            return
        assistant = messages[-1]
        would_stop = assistant.role == 'assistant' and not assistant.tool_calls
        supervisor = getattr(self, '_decision_supervisor', None)
        rule_feedback = False
        if supervisor is not None:
            from ms_agent.callbacks.repetition_guard import RepetitionGuardCallback
            from ms_agent.decision.evidence import evidence
            snapshot = evidence(self.session_log.records())
            for callback in self.callbacks:
                if not isinstance(callback, RepetitionGuardCallback):
                    continue
                prior = [
                    r for r in self.session_log.records()
                    if r.get('_type') == 'decision_event' and r.get('task_id')
                    == snapshot.task_id and r.get('phase') == 'process'
                    and r.get('action') == 'intervene'
                ]
                if getattr(callback, '_decision_task',
                           None) != snapshot.task_id:
                    callback._warnings_given = sum(
                        r.get('reason') == 'repetition_rule' for r in prior)
                    callback._warned_keys.clear()
                    callback._decision_task = snapshot.task_id
                callback._decision_evaluated = True
                if would_stop or (
                        len(prior) >= supervisor.options['max_reflections']
                        and callback._warnings_given < callback.max_warnings):
                    continue
                start = next(
                    (i for i in range(len(messages) - 1, -1, -1)
                     if messages[i].role == 'user'
                     and not getattr(messages[i], '_decision_feedback', False)
                     and not getattr(messages[i], '_context_summary', False)),
                    0)
                current_task = messages[start:]
                count = len(current_task)
                await callback.after_tool_call(self.runtime, current_task)
                if len(current_task) > count:
                    rule_feedback = True
                    for msg in current_task[count:]:
                        msg._decision_feedback = True
                    messages.extend(current_task[count:])
                    self.session_log.record_decision({
                        'task_id':
                        snapshot.task_id,
                        'phase':
                        'process',
                        'action':
                        'stopped' if self.runtime.should_stop else 'intervene',
                        'reason':
                        'repetition_rule',
                        'tool_count':
                        len(snapshot.tools),
                        'tool_round_count':
                        snapshot.tool_round_count
                    })
            if rule_feedback:
                await self.loop_callback('after_tool_call', messages)
                return

        hook_runtime = getattr(self, '_hook_runtime', None)
        if would_stop and hook_runtime is not None and not hook_runtime.is_empty:
            from ms_agent.hooks.context import (append_stop_blocking_feedback,
                                                apply_hook_result_to_messages)

            last_text = assistant.content if isinstance(
                assistant.content, str) else ''
            stop = await hook_runtime.run_stop(
                reason='no_tool_calls',
                last_assistant_message=last_text,
                stop_hook_active=getattr(self.runtime, 'stop_hook_active',
                                         False),
            )
            if stop.action in ('block', 'deny'):
                append_stop_blocking_feedback(messages, stop.reason)
                messages[-1]._decision_feedback = True
                self.runtime.should_stop = False
                self.runtime.stop_hook_active = True
                await self.loop_callback('after_tool_call', messages)
                return
            apply_hook_result_to_messages(messages, stop, hook_event='Stop')

        if supervisor is not None:
            feedback = await supervisor.check(
                finishing=would_stop,
                visible_messages=messages,
                reply=assistant.content
                if isinstance(assistant.content, str) else '',
                hard_stop=self.runtime.should_stop
                or self.runtime.round >= self.max_chat_round)
            # A correction arriving during review takes precedence over
            # feedback computed from the earlier task state.
            if await self._consume_steering(messages):
                await self.loop_callback('after_tool_call', messages)
                return
            if feedback:
                message = Message(role='user', content=feedback)
                message._decision_feedback = True
                messages.append(message)
                self.runtime.should_stop = False
                await self.loop_callback('after_tool_call', messages)
                return
        if would_stop:
            # Stop hooks can await arbitrary work. Recheck after that await,
            # then close admission synchronously with the final decision.
            if await self._consume_steering(messages):
                await self.loop_callback('after_tool_call', messages)
                return
            controller = getattr(self, '_input_controller', None)
            if controller is not None:
                controller.finish()
            await self.add_memory(messages, add_type='add_after_step', **kwargs)
            self.runtime.should_stop = True
            if self.session_log is not None:
                self.session_log.record_turn_checkpoint(
                    self.runtime.round, self._checkpoint_state())
        await self.loop_callback('after_tool_call', messages)

    def _prepare_controlled_input(self, messages):
        controller = getattr(self, '_input_controller', None)
        if not controller or not controller.active_input or not messages:
            return
        message = messages[-1]
        item = controller.inputs[controller.active_input]
        if (message.role != 'user' or item['state'] != 'pending'
                or getattr(message, 'input_id', None)):
            return
        message.input_id = item['input_id']
        message._input_prepared = True
        from ms_agent.hooks.context import HookAttachment
        message.hook_attachments = [
            HookAttachment(**a)
            for a in item['prepared'].get('hook_attachments', [])
        ]

    def _append_session_message(self, message, *, initial=False):
        # A step marks its input so it cannot be mistaken for newly generated
        # output. In a new run that same returned history is the seed itself.
        if not initial and getattr(message, '_step_context', False):
            return None
        controller = getattr(self, '_input_controller', None)
        row = self._msg_to_dict(message)
        if controller is not None:
            seq = controller.append_message(row)
            input_id = getattr(message, 'input_id', None)
            if seq is not None and input_id and self._event_sink is not None:
                from ms_agent.ui.events import InputDelivered
                self._event_sink.emit(
                    InputDelivered(
                        input_id=input_id,
                        turn_id=controller.active_turn,
                        segment_id=controller.segment_id,
                        message=controller.inputs[input_id]['request']
                        ['message']))
            return seq
        return self.session_log.append(row)

    async def _consume_steering(self, messages):
        controller = getattr(self, '_input_controller', None)
        if (controller is None or not controller.has_steering()
                or (messages and messages[-1].tool_calls)):
            return False
        from uuid import uuid4

        from ms_agent.hooks.context import HookAttachment
        consumed = False
        while True:
            items = controller.take_steering()
            if not items:
                break
            for item in items:
                controller._validate_steering_preparation(item['prepared'])
            for item in items:
                prepared = item['prepared']
                message = Message(
                    role='user',
                    content=prepared['prompt'],
                    attachments=prepared.get('attachments') or [])
                message.input_id = item['input_id']
                message._input_prepared = True
                message.hook_attachments = [
                    HookAttachment(**a)
                    for a in prepared.get('hook_attachments', [])
                ]
                messages.append(message)
                await self._attach_memory_recall(messages)
                controller.segment_id = uuid4().hex
                self._append_session_message(message)
                consumed = True
        if consumed:
            self.runtime.should_stop = False
        return consumed

    async def loop_callback(self, point, messages: List[Message]):
        """
        Trigger a specific callback hook across all registered callbacks.

        Args:
            point (str): Name of the callback method to call.
            messages (List[Message]): Current message history.
        """
        for callback in self.callbacks:
            if point == 'after_tool_call' and getattr(
                    callback, '_decision_evaluated', False):
                callback._decision_evaluated = False
                continue
            await getattr(callback, point)(self.runtime, messages)

    async def parallel_tool_call(self,
                                 messages: List[Message]) -> List[Message]:
        """
        Execute multiple tool calls in parallel and append results to the message list.

        Each result is turned into its tool message and ANNOUNCED
        (``ToolCallCompleted``, plus ``PlanUpdated`` for todo tools) the moment
        that call returns — not once the whole batch has. A round can contain
        one call blocked on a human's approval next to calls that are already
        finished, and those must be able to report themselves as finished.
        The messages are still appended in call order, matching ``tool_calls``.

        Args:
            messages (List[Message]): Current conversation history.

        Returns:
            List[Message]: Updated message list including tool responses.
        """
        tool_calls = messages[-1].tool_calls
        results: Dict[int, Message] = {}

        def _on_result(index: int, tool_call, raw, duration_s: float) -> None:
            tool_call_result_format = ToolResult.from_raw(raw)
            _new_message = Message(
                role='tool',
                content=tool_call_result_format.text,
                tool_call_id=tool_call['id'],
                name=tool_call['tool_name'],
                resources=tool_call_result_format.resources,
                tool_detail=tool_call_result_format.tool_detail,
                hook_attachments=tool_call_result_format.hook_attachments,
                is_error=tool_call_result_format.is_error,
                # Images the tool produced. Carried on the tool Message so the
                # transports can put them in the IMAGE channel; the text channel
                # keeps only the short status.
                attachments=tool_call_result_format.attachments,
            )

            if _new_message.tool_call_id is None:
                # If tool call id is None, add a random one
                _new_message.tool_call_id = str(uuid.uuid4())[:8]
                tool_call['id'] = _new_message.tool_call_id
            # This call's OWN wall clock. It used to be the batch's span
            # attributed to every call in it, which over-reported every fast
            # tool that shared a round with a slow one.
            _new_message._duration_ms = int(duration_s * 1000)
            results[index] = _new_message
            self.log_output(_new_message.content)
            self._emit_tool_completed(_new_message, duration_s)

        await self.tool_manager.parallel_call_tool(
            tool_calls, on_result=_on_result)
        assert len(results) == len(tool_calls)
        for index in range(len(tool_calls)):
            messages.append(results[index])
        return messages

    def _emit_tool_completed(self, message: Message,
                             duration_s: float) -> None:
        """Report one finished tool call to the UI (and the plan it may carry)."""
        if self._event_sink is None:
            return
        content = (
            message.content
            if isinstance(message.content, str) else str(message.content))
        is_error = bool(getattr(message, 'is_error', False))
        self._event_sink.emit(
            ToolCallCompleted(
                call_id=str(getattr(message, 'tool_call_id', '') or ''),
                name=str(getattr(message, 'name', '') or ''),
                result=content or '',
                attachments=list(message.attachments or []),
                error=(content or 'tool call failed') if is_error else None,
                duration_s=round(duration_s, 3),
                execution_status=getattr(message, 'execution_status',
                                         'completed'),
                skip_reason=getattr(message, 'skip_reason', None)))
        if getattr(message, 'execution_status', None) == 'skipped':
            return
        # todo/split_task tool results drive the plan panel.
        plan = self._extract_plan_from_tool_result(message)
        if plan is not None:
            self._event_sink.emit(PlanUpdated(entries=plan))

    def _select_permission_handler(self, mode: str):
        """Pick the PermissionHandler by mode + runtime environment.

        - An explicitly injected handler (``set_permission_handler`` / the
          ``permission_handler`` kwarg) always wins — this is how the TUI /
          WebUI / Server supply their own confirmation UI.
        - ``ask`` (aliases ``restricted`` / ``interactive``) in an interactive
          terminal session -> ``CLIPermissionHandler`` (the ``[y/s/a/e/n]``
          prompt), so non-whitelisted tools actually ask the user. ``auto``
          uses the same prompt so an uncertain model decision can escalate.
        - ``full-access`` and non-interactive runs -> ``AutoPermissionHandler``
          (SafetyGuard still enforces the floor).
        """
        if self._permission_handler is not None:
            return self._permission_handler
        from ms_agent.permission import (AutoPermissionHandler,
                                         CLIPermissionHandler,
                                         normalize_permission_mode)

        try:
            canonical = normalize_permission_mode(mode)
        except ValueError:
            canonical = mode
        if canonical in ('ask', 'auto') and self._interactive:
            return CLIPermissionHandler()
        return AutoPermissionHandler()

    def _build_permission_objects(self):
        """Create SafetyGuard and PermissionEnforcer from config if configured."""
        from ms_agent.permission import (PermissionConfig, PermissionEnforcer,
                                         PermissionMemory, SafetyGuard)

        raw = {}
        if hasattr(self.config, 'permission'):
            raw = dict(
                self.config.permission) if self.config.permission else {}

        from ms_agent.utils.workspace_context import resolve_workspace_root

        workspace_root = str(resolve_workspace_root(self.config))
        perm_config = PermissionConfig.from_dict(
            raw, project_root=workspace_root)

        allowed_dirs = list(
            perm_config.safety.effective_allowed_directories(workspace_root))
        read_only_dirs = list(perm_config.safety.read_only_directories)
        safety_guard = SafetyGuard(
            config=perm_config.safety,
            allowed_dirs=allowed_dirs,
            read_only_dirs=read_only_dirs,
            workspace_root=workspace_root,
        )

        handler = self._select_permission_handler(perm_config.mode)
        memory = PermissionMemory(project_path=workspace_root)
        provider = getattr(self, '_permission_decision_provider', None)
        if provider is None and perm_config.mode == 'auto':
            provider = self._default_permission_provider(perm_config)
        enforcer = PermissionEnforcer(
            config=perm_config,
            handler=handler,
            memory=memory,
            provider=provider,
        )

        return safety_guard, enforcer, perm_config

    def _default_permission_provider(self, perm_config):
        """The session model, unless config asks for a separate approver."""
        if perm_config.decision_provider == 'agent':
            return None
        llm = getattr(self, 'llm', None)
        if llm is None or getattr(llm, '_setup_stub', False):
            return None
        from ms_agent.permission.provider import LlmDecisionProvider
        from ms_agent.utils.workspace_context import resolve_workspace_root

        workspace_root = str(resolve_workspace_root(self.config))
        safety = perm_config.safety
        return LlmDecisionProvider(
            llm,
            effective_policy={
                'workspace_root':
                workspace_root,
                'allowed_directories':
                safety.effective_allowed_directories(workspace_root),
                'read_only_directories':
                safety.read_only_directories,
                'read_policy':
                safety.read_policy,
                'allow_temp_dir':
                safety.allow_temp_dir,
                'tool_allow_rules':
                perm_config.whitelist,
                'tool_confirmation_rules':
                perm_config.ask_rules,
                'tool_deny_rules':
                perm_config.blacklist,
            },
        )

    def set_permission_handler(self, handler) -> None:
        """Inject a custom PermissionHandler (TUI/WebUI/Server) before run."""
        self._permission_handler = handler

    def _select_question_handler(self):
        """Use host interaction for main agents; subagents cannot ask directly."""
        from ms_agent.interaction import AutoQuestionHandler
        if getattr(self.config, 'ms_agent_subagent', False):
            return AutoQuestionHandler()
        if self._question_handler is not None:
            return self._question_handler
        return AutoQuestionHandler()

    def set_question_handler(self, handler) -> None:
        """Inject the question handler before preparing tools."""
        self._question_handler = handler

    def set_permission_mode(self, mode: str) -> str:
        """Apply a normalized mode to future calls and pending approvals."""
        from dataclasses import replace

        from ms_agent.permission.config import normalize_permission_mode

        mode = normalize_permission_mode(mode)
        tm = self.tool_manager
        if tm is not None:
            tm._permission_mode = mode
            if getattr(tm, '_permission_config', None) is not None:
                tm._permission_config = replace(
                    tm._permission_config, mode=mode)
            enf = getattr(tm, '_permission_enforcer', None)
            if enf is not None:
                if mode == 'auto' and enf._provider is None:
                    enf._provider = self._default_permission_provider(
                        tm._permission_config)
                enf.set_mode(mode)
        return mode

    async def prepare_tools(self):
        """Initialize and connect the tool manager."""
        import uuid

        from ms_agent.hooks.bridge import CallbackToHookBridge
        from ms_agent.hooks.factory import build_hook_runtime
        from ms_agent.plugins.runtime import PluginRuntime
        from ms_agent.utils.workspace_context import resolve_workspace_root

        self._tools_cleaned = False
        self.task_manager = TaskManager()

        safety_guard, permission_enforcer, perm_config = self._build_permission_objects(
        )
        session_id = (
            self.runtime.session_id or getattr(self, 'tag', None)
            or str(uuid.uuid4()))
        raw_hooks = {}
        if hasattr(self.config, 'hooks') and self.config.hooks:
            raw_hooks = OmegaConf.to_container(
                self.config.hooks, resolve=True) or {}
        enabled_executors = frozenset(
            raw_hooks.get('enabled_executors', ['command']) or ['command'])
        self._plugin_runtime = PluginRuntime(
            skill_runtime=self._skill_runtime,
            mcp_runtime=self.mcp_runtime,
        )
        self._plugin_runtime.start_sync(
            str(resolve_workspace_root(self.config)),
            session_id,
            config=self.config,
            enabled_executors=enabled_executors,
        )
        self._register_plugin_commands()
        plugin_mcp_servers = self._plugin_runtime.load_result.mcp_servers
        if plugin_mcp_servers:
            from ms_agent.plugins.runtime import dedupe_mcp_server_names
            plugin_mcp_servers = dedupe_mcp_server_names(
                plugin_mcp_servers,
                set(self.mcp_config.setdefault('mcpServers', {}).keys()),
            )
            self._plugin_runtime.load_result.mcp_servers = plugin_mcp_servers
            self.mcp_config['mcpServers'].update(plugin_mcp_servers)
        hook_runtime = build_hook_runtime(
            self.config,
            session_id=session_id,
            plugin_hook_registries=self._plugin_runtime.load_result.
            hook_registries,
        )
        mcp_rt = self.mcp_runtime
        if mcp_rt is not None and getattr(self, 'runtime', None) is not None:
            # Slash commands only see this Runtime, not the agent. The failure
            # record /mcp list and /mcp get read lives on the MCP runtime.
            self.runtime._mcp_runtime = mcp_rt
        # The TUI still has to show its prompt. Waiting here would put a
        # cold npx in front of the first keystroke. That session waits on
        # the first message instead. A one-shot run has no later message,
        # so it waits now, and only for a few seconds.
        wait_for_mcp = getattr(self, '_on_user_turn', None) is None
        if mcp_rt is not None and plugin_mcp_servers:
            from ms_agent.config.mcp_schema import ResolvedMCPConfig
            merged_servers = {
                state.name: dict(state.config)
                for state in mcp_rt.list_servers()
            }
            merged_servers.update(plugin_mcp_servers)
            await mcp_rt.apply_config(
                ResolvedMCPConfig(mcp_servers=merged_servers),
                wait=wait_for_mcp,
            )

        self.tool_manager = ToolManager(
            self.config,
            self.mcp_config if mcp_rt is None else {},
            self.mcp_client,
            permission_enforcer=permission_enforcer,
            safety_guard=safety_guard,
            permission_mode=perm_config.mode,
            read_policy=perm_config.safety.read_policy,
            hook_runtime=hook_runtime,
            permission_config=perm_config,
            question_handler=self._select_question_handler(),
            trust_remote_code=self.trust_remote_code,
            mcp_callable_check=mcp_rt.is_callable if mcp_rt else None,
            mcp_failure_handler=self._on_mcp_failure if mcp_rt else None,
            mcp_unavailable_detail=mcp_rt.unavailable_detail
            if mcp_rt else None,
            mcp_success_handler=mcp_rt.record_success if mcp_rt else None,
        )
        if mcp_rt is not None:
            self.tool_manager._skip_mcp_reindex = True
        if self._plugin_runtime.agent_registry.has_agents():
            self.tool_manager.ensure_plugin_agent_tools(
                self._plugin_runtime.agent_registry, )
        if hook_runtime.has_session_handlers:
            self.register_callback(
                CallbackToHookBridge(self.config, hook_runtime))
        self._hook_runtime = hook_runtime
        if not self.runtime.session_id:
            self.runtime.session_id = hook_runtime.session_id
        if mcp_rt is not None and not mcp_rt.is_started:
            await mcp_rt.start(wait=wait_for_mcp)
        await self.tool_manager.connect()
        if self.runtime is not None:
            self.runtime.tool_manager = self.tool_manager
        if mcp_rt is not None:
            mcp_rt.bind_tool_manager(self.tool_manager)
            await mcp_rt.sync_tools()
        for tool in self.tool_manager.extra_tools:
            if hasattr(tool, 'set_task_manager'):
                tool.set_task_manager(self.task_manager)

    async def cleanup_tools(self):
        """Best-effort teardown for MCP transports and extra tools.

        ``streamablehttp_client`` (MCP SDK) holds an anyio cancel scope that
        must be exited by the same task that entered it. Cancelling that
        owner, or letting ``CancelledError`` leak out of jupyter kernel
        shutdown, prints a crash-like traceback on TUI ``/quit``. Those
        errors are teardown noise — swallow them here.
        """
        if self._tools_cleaned:
            return
        self._tools_cleaned = True

        async def _quiet(awaitable, label: str) -> None:
            try:
                await awaitable
            except asyncio.CancelledError:
                logger.debug('%s interrupted during cleanup', label)
            except Exception as exc:  # noqa: BLE001 - never fail the session on teardown
                logger.debug('%s failed during cleanup: %s', label, exc)

        if self.task_manager is not None:
            try:
                self.task_manager.kill_all()
            except Exception:  # noqa: BLE001
                logger.debug(
                    'task_manager.kill_all failed during cleanup',
                    exc_info=True)
        if self.mcp_runtime is not None:
            await _quiet(self.mcp_runtime.stop(), 'mcp_runtime.stop')
        if getattr(self, '_decision_client', None) is not None:
            await _quiet(self._decision_client.aclose(), 'decision client')

        if self.tool_manager is not None:
            await _quiet(self.tool_manager.cleanup(), 'tool_manager.cleanup')
        # Drain scheduled memory ingestion so a teardown right after the last
        # turn cannot lose its write. Flush only — memory instances are shared
        # across agents of the same store (SharedMemoryManager), so CLOSING
        # them here would yank the store out from under a sibling agent; the
        # owner of the shared instance decides when to close (e.g. via
        # SharedMemoryManager.close_matching).
        for tool in self.memory_tools:
            flush = getattr(tool, 'flush_pending', None)
            if flush is not None:
                try:
                    await flush(timeout=15)
                except (asyncio.CancelledError,
                        Exception) as e:  # noqa: BLE001
                    logger.debug('memory flush on cleanup failed: %s', e)
            note = getattr(tool, 'user_notice', None)
            if note:
                self._emit_user_notice(str(note))
                try:
                    tool.user_notice = None
                except Exception:
                    logger.debug('clear memory notice failed', exc_info=True)

    @property
    def stream(self):
        generation_config = getattr(self.config, 'generation_config',
                                    DictConfig({}))
        return getattr(generation_config, 'stream', False)

    @property
    def stream_output(self) -> bool:
        """Whether stream mode should print generated tokens locally."""
        generation_config = getattr(self.config, 'generation_config',
                                    DictConfig({}))
        return bool(getattr(generation_config, 'stream_output', True))

    @property
    def show_reasoning(self) -> bool:
        """Whether to print model reasoning/thinking content in stream mode.

        Notes:
            - This only affects local console output.
            - Reasoning is carried by `Message.reasoning_content` (if the backend provides it).
        """
        generation_config = getattr(self.config, 'generation_config',
                                    DictConfig({}))
        return bool(getattr(generation_config, 'show_reasoning', False))

    @property
    def reasoning_output(self) -> str:
        """Where to print reasoning content when `show_reasoning=True`.

        Supported values:
            - "stderr" (default): keep stdout clean for assistant final text
            - "stdout": interleave reasoning with assistant output on stdout
        """
        generation_config = getattr(self.config, 'generation_config',
                                    DictConfig({}))
        return str(getattr(generation_config, 'reasoning_output', 'stdout'))

    _THINKING_SEP = '─' * 40

    def _reasoning_stream(self):
        if self.reasoning_output.lower() == 'stdout':
            return sys.stdout
        return sys.stderr

    def _write_reasoning(self, text: str, dim: bool = False):
        if not text:
            return
        stream = self._reasoning_stream()
        use_ansi = hasattr(stream, 'isatty') and stream.isatty()
        if dim and use_ansi:
            text = f'\033[2m{text}\033[0m'
        stream.write(text)
        stream.flush()

    def _write_thinking_header(self):
        stream = self._reasoning_stream()
        use_ansi = hasattr(stream, 'isatty') and stream.isatty()
        line = f'{self._THINKING_SEP[:15]} thinking {self._THINKING_SEP[25:]}'
        if use_ansi:
            stream.write(f'\033[2m{line}\033[0m\n')
        else:
            stream.write(line + '\n')
        stream.flush()

    def _write_thinking_footer(self):
        stream = self._reasoning_stream()
        use_ansi = hasattr(stream, 'isatty') and stream.isatty()
        if use_ansi:
            stream.write(f'\n\033[2m{self._THINKING_SEP}\033[0m\n')
        else:
            stream.write(f'\n{self._THINKING_SEP}\n')
        stream.flush()

    # ── output seam ────────────────────────────────────────────────────────
    # These route each output write to the structured event sink when one is
    # injected, else to stdout. The no-sink branch calls the exact same code as
    # before the seam existed, so CLI output stays byte-identical.

    def _emit_reasoning_start(self) -> None:
        # Wall-clock the reasoning stream so its elapsed time can be persisted
        # (display/replay only — see handle_new_response + _msg_to_dict).
        self._reasoning_started_at = time.monotonic()
        if self._event_sink is not None:
            self._event_sink.emit(ReasoningStarted())
        else:
            self._write_thinking_header()

    def _emit_reasoning_delta(self, text: str) -> None:
        if self._event_sink is not None:
            self._event_sink.emit(ReasoningDelta(text))
        else:
            self._write_reasoning(text, dim=True)

    def _emit_reasoning_end(self) -> None:
        started = getattr(self, '_reasoning_started_at', None)
        if started is not None:
            self._last_reasoning_duration = round(time.monotonic() - started)
            self._reasoning_started_at = None
        if self._event_sink is not None:
            self._event_sink.emit(ReasoningEnded())
        else:
            self._write_thinking_footer()

    def _emit_content(self, text: str) -> None:
        if self._event_sink is not None:
            self._event_sink.emit(ContentDelta(text))
        else:
            sys.stdout.write(text)
            sys.stdout.flush()

    def _emit_content_end(self) -> None:
        if self._event_sink is not None:
            self._event_sink.emit(ContentEnd())
        else:
            sys.stdout.write('\n')

    #: Bytes of tool-call arguments between two ``ToolCallComposing`` events.
    #: Small enough that a multi-file write reports progress several times a
    #: second, large enough that a short call emits once and stops.
    _COMPOSING_STEP = 256

    @staticmethod
    def _is_writing_tool_call(message) -> bool:
        """Whether this streamed message has begun a tool call. The name arrives
        before the arguments, so a NAMED call is the first sign the response
        moved from thinking to calling (same test ``_emit_tool_composing`` uses).
        """
        for call in getattr(message, 'tool_calls', None) or []:
            if isinstance(call, dict) and (call.get('tool_name')
                                           or call.get('name')):
                return True
        return False

    def _emit_tool_composing(self, message, announced: Dict[int, int]) -> None:
        """Report tool calls the model is still writing.

        Streaming hands us the assistant message repeatedly, with each tool
        call's ``arguments`` growing chunk by chunk. Nothing has run yet — this
        is purely so the UI can say "preparing write_file…" instead of showing
        nothing at all while a large call is transmitted.

        Silent for a UI-less run (no event sink), and throttled so short calls
        emit once rather than once per chunk.
        """
        if self._event_sink is None:
            return
        for index, call in enumerate(
                getattr(message, 'tool_calls', None) or []):
            if not isinstance(call, dict):
                continue
            name = str(call.get('tool_name') or '')
            if not name:
                continue  # the name always precedes the arguments; wait for it
            size = len(str(call.get('arguments') or ''))
            last = announced.get(index)
            if last is not None and size - last < self._COMPOSING_STEP:
                continue
            announced[index] = size
            self._event_sink.emit(
                ToolCallComposing(index=index, name=name, arguments_len=size))

    def _record_image_deliveries(self, messages: List[Message]) -> None:
        """Publish and persist this request's per-image outcome.

        The transport computes it while formatting (``_last_deliveries``); this
        forwards it to the UI and writes it once onto the attachment that
        produced it.

        **The record only ever moves forward.** It answers "has the model ever
        received this picture in this conversation", not "what happened on the
        turn it was attached to". The difference is not academic: an image sent
        while the switch was off and shown later when it was on kept a permanent
        "degraded", so a text-only model arriving afterwards was told the picture
        had never been seen — and RETRACTED a correct description of it as a
        hallucination (measured). Once seen is seen.

        Reached defensively: the LLM object may be a legacy engine, a router
        provider or a test double, and none of them should be able to break a
        turn by not having images.
        """
        source = self.llm
        for attr in ('transport', '_transport'):
            inner = getattr(source, attr, None)
            if inner is not None and hasattr(inner, '_last_deliveries'):
                source = inner
                break
        deliveries = getattr(source, '_last_deliveries', None) or []
        if not deliveries:
            return

        by_path = {}
        for delivery in deliveries:
            by_path.setdefault(getattr(delivery, 'path', ''), delivery)
        for message in messages:
            for attachment in getattr(message, 'attachments', None) or []:
                if not isinstance(attachment, dict):
                    continue
                if attachment.get('delivery') == multimodal.DELIVERED:
                    continue  # already seen; nothing can un-see it
                delivery = by_path.get(str(attachment.get('path') or ''))
                if delivery is not None:
                    attachment['delivery'] = getattr(delivery, 'state', '')

        if self.session_log is not None:
            try:
                self.session_log.record_image_delivery([{
                    'path':
                    getattr(d, 'path', ''),
                    'state':
                    getattr(d, 'state', ''),
                    'reason':
                    getattr(d, 'reason', ''),
                } for d in deliveries])
            except Exception:  # noqa: BLE001 — bookkeeping must not fail a turn
                logger.warning('persist image delivery failed', exc_info=True)

        if self._event_sink is None:
            return
        for delivery in deliveries:
            self._event_sink.emit(
                ImageDelivered(
                    index=getattr(delivery, 'index', 0),
                    path=getattr(delivery, 'path', ''),
                    filename=getattr(delivery, 'filename', ''),
                    state=getattr(delivery, 'state', ''),
                    reason=getattr(delivery, 'reason', '')))

    @staticmethod
    def _extract_plan_from_tool_result(msg):
        """Parse a todo / split_task tool result into a list of PlanEntry, or
        None. Feeds the WebUI plan/todo panel (and the TUI plan render). Mirrors
        the ACP server's plan extraction so both consumers agree."""
        name = getattr(msg, 'name', '') or ''
        short = name.split('---')[-1] if '---' in name else name
        if 'todo' not in short and short != 'split_task':
            return None
        content = msg.content if isinstance(msg.content, str) else str(
            msg.content)
        try:
            data = json.loads(content)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        todos = (
            data.get('todos') if isinstance(data, dict) else
            data if isinstance(data, list) else None)
        if not isinstance(todos, list):
            return None
        entries = []
        for it in todos:
            if isinstance(it, dict):
                entries.append(
                    PlanEntry(
                        content=str(
                            it.get('content') or it.get('description')
                            or it.get('task') or ''),
                        status=str(it.get('status') or 'pending')))
        return entries or None

    @property
    def system(self):
        return getattr(
            getattr(self.config, 'prompt', DictConfig({})), 'system', None)

    @property
    def query(self):
        query = getattr(
            getattr(self.config, 'prompt', DictConfig({})), 'query', None)
        if not query:
            query = input('>>>')
        return query

    def _get_command_router(self):
        """Lazily build the slash-command router (builtin commands)."""
        if self._command_router is None:
            from ms_agent.command import (CommandRouter,
                                          register_builtin_commands)

            router = CommandRouter()
            register_builtin_commands(router)
            self._command_router = router
            self._register_plugin_commands()
        return self._command_router

    def _register_plugin_commands(self) -> None:
        if self._command_router is None or self._plugin_runtime is None:
            return
        from ms_agent.plugins.commands import register_plugin_commands
        register_plugin_commands(
            self._command_router,
            self._plugin_runtime.load_result.command_defs,
        )

    def _resolve_interactive(self, messages) -> bool:
        """Decide whether this run is an interactive session.

        An explicit ``config.interactive`` (or ``--interactive`` propagated
        into config) wins. Otherwise interactivity is implicit: only when no
        task was supplied (``messages is None``) AND stdin is a TTY. This keeps
        piped/redirected input, SDK calls, and sub-agent invocations (which all
        pass explicit messages) from ever blocking on ``input()``.
        """
        explicit = getattr(self.config, 'interactive', None)
        if explicit is not None:
            return bool(explicit)
        if messages is not None:
            return False
        # A configured prompt.query is a preset single-shot task, not a session.
        configured = getattr(
            getattr(self.config, 'prompt', DictConfig({})), 'query', None)
        if configured:
            return False
        return sys.stdin.isatty()

    def _awaits_credentials(self) -> bool:
        """Whether this surface can pause the turn and collect an API key.

        WebUI sets ``interactive`` so the session stays multi-turn, and its
        input source cannot host the setup prompt. Only a terminal (TUI input,
        or CLI stdin) waits. Everywhere else a missing key is an error.
        """
        if not self._interactive:
            return False
        source = self._input_source
        if source is None:
            return True
        return bool(getattr(source, 'supports_credential_prompt', True))

    def _has_restorable_history(self) -> bool:
        """True when this run should resume from the session log rather than
        read an initial prompt.

        Guards against the prompt-then-discard on resume: without this, the
        interactive first ``>>>`` read happens *before* history restore, so the
        user's first line would be thrown away when the log is loaded. When a
        resumable log exists (``load_cache`` + non-empty ``SessionLog``), skip
        the initial prompt; restore seeds context and the loop then prompts for
        the next turn via ``InputCallback``.
        """
        if not self.load_cache or self.session_log is None:
            return False
        try:
            return bool(self.session_log.get_all_messages())
        except Exception:
            return False

    async def create_messages(
            self, messages: Union[List[Message], str]) -> List[Message]:
        """
        Convert input into a standardized list of messages.

        Args:
            messages (Union[List[Message], str]): Input prompt or existing message history.

        Returns:
            List[Message]: Standardized message history including system and user prompts.
        """
        if isinstance(messages, list):
            pass
        else:
            assert isinstance(
                messages, str
            ), f'inputs can be either a list or a string, but current is {type(messages)}'
            messages = [
                Message(role='system', content=''),
                Message(
                    role='user',
                    content=messages or self.query,
                    # Attachments for the FIRST turn. The interactive read that
                    # produced this prompt happens in run_loop, which stashes
                    # them here — the string-in signature cannot carry them, and
                    # a session's first message is exactly when a user attaches
                    # something.
                    attachments=self._pending_attachments or []),
            ]
        self._pending_attachments = []

        messages[0].content = self._build_system_content()

        return messages

    def _personalization_enabled(self) -> bool:
        """Environment contract: does this definition accept workspace files?

        Schema default is **false** so self-contained yamls (task pipelines
        like deep_research) stay byte-identical regardless of what lives in
        the user's home. The packaged default agent.yaml — the general
        assistant that bare CLI / TUI / WebUI all run — opts in explicitly.
        """
        p_config = getattr(self.config, 'personalization', None)
        if p_config is None:
            return False
        return bool(getattr(p_config, 'enabled', False))

    def _build_personalization_section(self) -> str:
        """Sections ③④⑤: file-first with legacy-field fallback.

        The fallback criterion is "file strips to empty", NOT "file exists" —
        ensure-materialized templates are comment-only and must not shadow a
        legacy settings/project field before the user writes anything.
        """
        p_config = getattr(self.config, 'personalization', None)
        legacy_global = (getattr(p_config, 'global_instruction', '')
                         or '') if p_config else ''
        legacy_project = (getattr(p_config, 'project_instruction', '')
                          or '') if p_config else ''
        config = PersonalizationConfig(
            global_instruction=workspace_files.global_instructions_block(
                legacy_fallback=legacy_global),
            project_instruction=workspace_files.project_instructions_block(
                getattr(self, 'output_dir', None),
                legacy_fallback=legacy_project),
            user_profile=workspace_files.profile_block(),
        )
        return PersonalizationInjector.build(config)

    async def do_rag(self, messages: List[Message]):
        """Process RAG to enrich the user query with context.

        Args:
            messages (List[Message]): The message list to process.
        """
        user_message = messages[1] if len(messages) > 1 else None
        if user_message is None or user_message.role != 'user':
            return

        query = user_message.content

        # Handle traditional RAG
        if self.rag is not None:
            user_message.content = await self.rag.query(query)
        # Handle sirchmunk knowledge search
        if self.knowledge_search is not None:
            search_result = await self.knowledge_search.query(query)
            search_details = self.knowledge_search.get_search_details()

            user_message.searching_detail = search_details
            user_message.search_result = search_result

            if search_result:
                context = search_result
                user_message.content = (
                    f'Relevant context retrieved from codebase search:\n\n{context}\n\n'
                    f'User question: {query}')

    async def load_memory(self):
        """Initialize and append memory tool instances based on the configuration provided in the global config.

        For ``unified_memory``, this also:
        - Passes the agent's LLM instance to the orchestrator
        - Registers the ``memory`` / ``memory_read`` tools into ToolManager
        - Injects memory-usage guidance into the system prompt

        Raises:
            AssertionError: If a specified memory type in the config does not exist in memory_mapping.
        """
        self.config: DictConfig
        if hasattr(self.config, 'memory'):
            for mem_instance_type, _memory in self.config.memory.items():
                assert mem_instance_type in memory_mapping, (
                    f'{mem_instance_type} not in memory_mapping, '
                    f'which supports: {list(memory_mapping.keys())}')

                shared_memory = await SharedMemoryManager.get_shared_memory(
                    self.config, mem_instance_type)

                ignore_roles = getattr(_memory, 'ignore_roles', [])
                shared_memory.should_early_add_after_task = (
                    'assistant' in ignore_roles and 'tool' in ignore_roles)
                shared_memory.early_add_after_task_done = False

                self.memory_tools.append(shared_memory)

                # Wire unified_memory into the tool system
                if mem_instance_type == 'unified_memory':
                    await self._register_memory_tool(shared_memory)

    async def _register_memory_tool(self, orchestrator):
        """Register the memory tool into ToolManager and inject prompt guidance."""
        from ms_agent.memory.unified.memory_tool import MemoryTool

        if not hasattr(orchestrator, 'get_tool_schemas'):
            return

        # Pass the LLM to the orchestrator for consolidation / extraction.
        if self.llm is not None:
            orchestrator.set_llm(self.llm)
            orchestrator.init_update_queue()

        # Tool-less backends (e.g. mem0: ingestion via on_messages, retrieval
        # via inject) get neither the MemoryTool registration nor the usage
        # prompt — injecting "use the memory tools" guidance without tools
        # would mislead the model.
        try:
            has_tools = bool(orchestrator.get_tool_schemas())
        except Exception:
            has_tools = False
        if not has_tools:
            return

        # Register memory tool into the agent's tool system
        if self.tool_manager is not None:
            mem_tool = MemoryTool(self.config, orchestrator)
            self.tool_manager.register_tool(mem_tool)
            # Index only the new tool. A full reindex_tool() would re-list every
            # MCP server, duplicating the runtime-owned MCP index and possibly
            # resurfacing tools for disabled/degraded servers.
            await self.tool_manager.index_extra_tool(mem_tool)
            logger.info('[unified_memory] Memory tool registered')

        # Register the usage guidance as an assembly segment (design-final §2
        # rule 3). The previous approach mutated config.prompt.system in
        # place, which made the config object a hidden prompt writer and broke
        # the "definition is read-only" contract.
        self._memory_guidance = MEMORY_TOOL_GUIDANCE

    def _schedule_add_memory_after_task(self, messages, timestamp=None):

        def _add_memory():
            asyncio.run(
                self.add_memory(
                    messages, add_type='add_after_task', timestamp=timestamp))

        loop = asyncio.get_running_loop()
        loop.run_in_executor(None, _add_memory)

    async def prepare_rag(self):
        """Load and initialize the RAG component from the config."""
        if hasattr(self.config, 'rag'):
            rag = self.config.rag
            if rag is not None:
                assert rag.name in rag_mapping, (
                    f'{rag.name} not in rag_mapping, '
                    f'which supports: {list(rag_mapping.keys())}')
                self.rag: RAG = rag_mapping(rag.name)(self.config)

    async def prepare_knowledge_search(self):
        """Load and initialize the knowledge search component from the config."""
        if self.knowledge_search is not None:
            return
        if hasattr(self.config, 'knowledge_search'):
            ks_config = self.config.knowledge_search
            if ks_config is not None:
                self.knowledge_search: SirchmunkSearch = SirchmunkSearch(
                    self.config)

    async def _attach_memory_recall(self, messages: List[Message]) -> None:
        """Durably attach vector-memory recall to a NEW user turn.

        Runs exactly once per user turn, right before the turn is persisted:
        the recall block becomes part of the message in the SessionLog (the
        same mechanism skill update notices use), so it
        - survives per-round context reassembly (the model's own history
          keeps showing what it actually saw), and
        - keeps the request a strict prefix-extension of the previous one
          (maximal prefix-cache reuse — an ephemeral per-round attach
          diverged at the previous user message and re-prefilled the whole
          last turn).
        Backends without ``recall_block`` (e.g. the file backend, whose
        snapshot rides in the system prompt) are unaffected.
        """
        if not self.memory_tools or not messages:
            return
        last = messages[-1]
        if getattr(last, 'role', None) != 'user':
            return
        # Read the text out of whatever shape the content is in, rather than
        # bailing on a block list: a multimodal turn that silently got no memory
        # recall is a far worse outcome than one whose query came from its text.
        content = flatten_message_text(last.content)
        if not content:
            return
        # The turn may already carry other <system-reminder> blocks (skill
        # update notice prefixed by the host, prompt-files update notice) —
        # they must not suppress recall, and must not leak into the retrieval
        # query. Idempotency is per-block: the backend's own marker.
        query = workspace_files.REMINDER_BLOCK_RE.sub('', content).strip()
        if not query:
            return
        for tool in self.memory_tools:
            recall = getattr(tool, 'recall_block', None)
            if recall is None:
                continue
            marker = getattr(tool, 'recall_marker', None)
            if marker and marker in content:
                return  # this turn already carries a recall block
            try:
                block = await recall(query)
            except Exception as e:
                logger.warning(f'[memory] recall attach skipped: {e}')
                continue
            if block:
                if block in content:
                    return  # marker-less backend, identical block attached
                # append_text keeps the shape: a str grows, a block list gains a
                # trailing text block (concatenating onto a list would raise).
                last.content = append_text(last.content, block)
                return

    def _attach_skill_update_notice(self, messages):
        """Use the current catalog at a new turn, commit only after logging it.

        Queue admission and in-task steering must not advance this baseline.
        The unchanged sidecar format also resumes older WebUI sessions.
        Hosts must opt in; TUI continues delivering its own notices.
        """
        skills = getattr(getattr(self, 'config', None), 'skills', None)
        catalog = getattr(self, '_skill_catalog', None)
        log = getattr(self, 'session_log', None)
        if (not getattr(skills, 'update_notice', False)
                or not getattr(skills, 'update_notice_in_sdk', False)
                or catalog is None or log is None or not messages
                or messages[-1].role != 'user'):
            return None
        from ms_agent.skill.notice import pending_notice

        notice, commit = pending_notice(catalog, log)
        if notice:
            messages[-1].content = prepend_text(messages[-1].content, notice)
        return commit

    # ── prompt-files update notices (hot-reload perception) ──────────────
    #
    # The head hot-reloads silently (content compare each round). These
    # helpers give the model the missing *event*: per-source fingerprints are
    # tracked against what the model was last told, and drift is announced as
    # a durable <system-reminder> prefixed to the next user message — same
    # delivery contract as skill update notices (part of the persisted turn,
    # survives reassembly, prefix-cache friendly). Mid-turn edits are
    # announced at the next turn boundary; the *content* still applies
    # immediately through the per-round refresh.

    def _prompt_surface_sidecar(self) -> Optional[Path]:
        if self.session_log is None:
            return None
        return self.session_log.directory / 'prompt_surface.json'

    def _current_prompt_surface(self) -> Dict[str, str]:
        return workspace_files.head_source_fingerprints(
            getattr(self, 'output_dir', None))

    def _commit_prompt_surface(self, surface: Dict[str, str]) -> None:
        """The model has now been told this state — persist it."""
        self._prompt_surface = surface
        path = self._prompt_surface_sidecar()
        if path is None:
            return
        try:
            atomic_write_json(
                path, {
                    'version': 1,
                    'sources': surface
                }, indent=1)
        except OSError as e:
            logger.warning(f'[prompt-surface] sidecar save failed: {e}')

    def _load_prompt_surface(self) -> Optional[Dict[str, str]]:
        path = self._prompt_surface_sidecar()
        if path is None:
            return None
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        sources = data.get('sources')
        return sources if isinstance(sources, dict) else None

    def _init_prompt_surface(self) -> None:
        """Session start (fresh first turn): begin tracking, announce nothing
        — the head was just built from these very files."""
        if not self._personalization_enabled():
            return
        self._commit_prompt_surface(self._current_prompt_surface())

    def _attach_prompt_update_notice(self, messages: List[Message]):
        """Prefix a durable update notice to a NEW user turn on drift.

        Returns a commit callable to invoke AFTER the turn is persisted (safe
        over-notify: an interrupted turn re-fires the notice next time, never
        silently drops it), or None when nothing was attached.
        """
        if not self._personalization_enabled():
            return None
        if not messages:
            return None
        last = messages[-1]
        if getattr(last, 'role', None) != 'user':
            return None

        baseline = self._prompt_surface
        if baseline is None:
            baseline = self._load_prompt_surface()
        current = self._current_prompt_surface()
        if baseline is None:
            # Resumed session predating surface tracking: unknowable drift.
            # Start tracking silently rather than spamming every legacy
            # resume with a vague "may have changed".
            self._commit_prompt_surface(current)
            return None

        # A label missing from the baseline (schema growth) never fires.
        changed = sorted(label for label, digest in current.items()
                         if label in baseline and baseline[label] != digest)
        if not changed:
            if current.keys() - baseline.keys():
                self._commit_prompt_surface(current)
            return None

        notice = workspace_files.render_update_notice(changed)
        # Shape-preserving prepend; on a block list the notice becomes the first
        # text block, which also matches the providers' label-before-payload
        # preference.
        last.content = prepend_text(last.content, notice)
        return lambda: self._commit_prompt_surface(current)

    def _capability_signature(self) -> str:
        """Who is answering, and whether they may be shown pictures."""
        llm = getattr(self.config, 'llm', None)
        return capability_signature(
            str(getattr(llm, 'model', '') or ''),
            resolve_supports_vision(self.config))

    def _attach_model_switch_notice(self, messages: List[Message]):
        """Prefix a durable notice to a NEW user turn when capabilities changed.

        Returns a commit callable to invoke AFTER the turn is persisted (so an
        interrupted turn re-fires rather than silently dropping the notice), or
        None when nothing was attached. Same contract as
        :meth:`_attach_prompt_update_notice`.

        Fires only on a real user turn — a tool round is not a moment the user
        changed anything, and announcing it there would spend context on
        nothing.
        """
        if self.session_log is None or not messages:
            return None
        last = messages[-1]
        if getattr(last, 'role', None) != 'user':
            return None
        current = self._capability_signature()
        previous = self.session_log.active_model
        if previous == current:
            return None

        def _commit() -> None:
            self.session_log.active_model = current

        notice = render_capability_change_notice(previous, current)
        if notice is None:
            # First turn of a session, or a change in something this notice does
            # not speak for: record the baseline, say nothing.
            _commit()
            return None
        last.content = prepend_text(last.content, notice)
        return _commit

    async def condense_memory(self, messages: List[Message]) -> List[Message]:
        """Inject long-term memory context into the message list.

        Runs every configured memory tool's ``run`` hook, which adds memory
        context (``<long-term-memory>`` blocks, MEMORY.md snapshot, facts,
        etc.).  It never trims or compresses messages — context compression is
        handled by :class:`ContextAssembler` before this method is called.
        """
        for memory_tool in self.memory_tools:
            messages = await memory_tool.run(messages)
        return messages

    def _persist_manual_compaction(self, messages: List[Message]) -> None:
        if self.session_log is not None:
            self.session_log.commit_compaction(
                [self._msg_to_dict(m) for m in messages], {
                    'strategy': 'manual_tool_pruner',
                    'boundary_before': self.session_log.last_consolidated
                })

    def _checkpoint_state(self) -> dict:
        state = {'active_model': self.session_log.active_model}
        route = self.session_log.initial_model_route
        if route:
            state['initial_model_route'] = route
        for name in ('prompt_surface', 'skill_surface'):
            try:
                state[name] = json.loads(
                    (self.session_log.directory / f'{name}.json').read_text())
            except (OSError, ValueError):
                pass
        return state

    async def _prepare_decision(self):
        from ms_agent.config.decision import DecisionSettings, profile
        from ms_agent.project.paths import global_home
        from ms_agent.tools.context_read import ContextReadTool
        self._hint_tools = set()
        self._semantic_guidance = ''
        if self.session_log is None:
            if getattr(
                    getattr(self.config, 'execution', None), 'mode',
                    'standard') == 'decision':
                raise ValueError('Decision mode requires session logging')
            return
        # Original-history reads also serve standard summaries, keeping the
        # tool schema stable across execution modes.
        tool = ContextReadTool(self.config, self.session_log)
        self.tool_manager.register_tool(tool)
        await self.tool_manager.index_extra_tool(tool)
        if getattr(
                getattr(self.config, 'execution', None), 'mode',
                'standard') != 'decision':
            return
        from ms_agent.decision.service import ManagedDecisionClient
        from ms_agent.decision.supervisor import DecisionSupervisor
        from ms_agent.session.strategies.decision_compactor import DecisionContextCompactor
        settings = DecisionSettings(global_home())
        raw = getattr(self.config, 'decision', None)
        cfg = profile(
            OmegaConf.to_container(raw, resolve=True) if raw else settings.
            snapshot())
        factory = getattr(self, '_decision_client_factory', None)
        if factory is None:
            if not cfg.get('base_url'):
                cfg = settings.snapshot(value=cfg)
            factory = lambda: settings.client(cfg)
        self._decision_client = ManagedDecisionClient(factory)
        self._decision_profile = cfg
        self._initial_router = None
        self._initial_route_checked = False
        if cfg.get('routing', {}).get('enabled'):
            from ms_agent.decision.routing import InitialModelRouter
            self._initial_router = InitialModelRouter(
                self._decision_client, cfg['routing'], self.session_log,
                emit=self._emit_decision, usage=self._record_semantic_usage)
        if cfg.get('retrieval', {}).get('enabled'):
            from ms_agent.tools.filesystem_tool import FileSystemTool
            from ms_agent.tools.semantic import SemanticTools
            # Only expose local reads where the ordinary local filesystem
            # backend is available; never reinterpret sandbox paths on host.
            if any(isinstance(t, FileSystemTool)
                   for t in self.tool_manager.extra_tools):
                semantic = SemanticTools(
                    self.config, self._decision_client, options=cfg['retrieval'],
                    safety=self.tool_manager._safety_guard,
                    permissions=self.tool_manager._permission_enforcer,
                    emit=self._record_semantic_usage)
                self.tool_manager.register_tool(semantic)
                await self.tool_manager.index_extra_tool(semantic)
                from ms_agent.tools.semantic import semantic_guidance
                schemas = await semantic.get_tools()
                names = {t['tool_name'].split('---')[-1]
                         for group in schemas.values() for t in group}
                self._semantic_guidance = semantic_guidance(names, cfg['retrieval'])
                if cfg['retrieval'].get('task_hint'):
                    self._hint_tools = names
        self._decision_supervisor = DecisionSupervisor(
            self._decision_client,
            cfg['supervision'],
            self.session_log,
            self._emit_decision,
            is_current=lambda: getattr(self, '_rollback_messages', None) is
            None and not self.runtime.should_stop)
        if self.context_assembler is not None and self.context_assembler.strategies:
            # Decision mode never falls back to age/position pruning, even
            # when a legacy config explicitly listed that strategy.
            self.context_assembler.strategies = [
                DecisionContextCompactor(
                    self.llm,
                    client=self._decision_client
                    if cfg['context']['enabled'] else None,
                    options=cfg['context'],
                    log=self.session_log,
                    emit=self._emit_decision)
            ]

    async def _attach_semantic_hint(self, messages):
        """Attach once, before persisting an accepted user turn, never on steer."""
        tools = getattr(self, '_hint_tools', None)
        if (not tools or not messages or self.runtime.should_stop
                or getattr(self, '_rollback_messages', None) is not None):
            return
        last = messages[-1]
        if (last.role != 'user' or not isinstance(last.content, str)
                or getattr(last, 'delivery', None) == 'steer'
                or getattr(last, '_decision_feedback', False)
                or getattr(last, '_context_summary', False)
                or '[Available tools]' in last.content):
            return
        from ms_agent.decision.hints import suggest_tool
        original = last.content
        query = workspace_files.REMINDER_BLOCK_RE.sub('', original).strip()
        hint = await suggest_tool(query, tools, self._decision_client,
                                  self._record_semantic_usage)
        if (hint and messages and messages[-1] is last and last.content == original
                and not self.runtime.should_stop
                and getattr(self, '_rollback_messages', None) is None):
            last.content += ('\n\n<system-reminder>[Available tools] ' + hint
                             + '</system-reminder>')

    def _record_semantic_usage(self, payload):
        # Decision requests need their own identity, not the active generation
        # model's usage scope. Raw materials never enter the usage journal.
        if self.session_log is not None:
            from uuid import uuid4
            from ms_agent.llm.cost import normalize_usage, estimate_cost
            usage = payload.get('usage', {})
            normalized = normalize_usage({
                'prompt_tokens': usage.get('input_tokens'),
                'completion_tokens': usage.get('output_tokens', 0)})
            cfg = getattr(self, '_decision_profile', None) or {}
            entry = {'record_id': uuid4().hex,
                     'model': payload.get('model') or cfg.get('model', ''),
                     'protocol': cfg.get('protocol', 'systemone'),
                     'usage': normalized,
                     'raw_usage': usage, 'usage_available': 'input_tokens' in usage,
                     'usage_status': 'complete' if 'input_tokens' in usage else 'unknown',
                     'cost': estimate_cost(None, normalized),
                     'operation': payload.get('phase', 'retrieval')}
            self.session_log.record_usage(entry)

    async def _apply_initial_model_route(self, messages):
        router = getattr(self, '_initial_router', None)
        if router is None or getattr(self, '_initial_route_checked', False):
            return
        from ms_agent.llm.runtime_token import llm_runtime_token
        token = llm_runtime_token(self.config)
        selected = await router.choose(
            self.config, messages, tools=await self.tool_manager.get_tools(),
            is_current=lambda: not self.runtime.should_stop
            and token == llm_runtime_token(self.config))
        self._initial_route_checked = True
        if selected is not self.config:
            # Construct before changing live configuration. A bad candidate
            # must not leave the default client paired with another model ID.
            try:
                rebuilt = LLM.from_config(selected)
            except Exception:
                from ms_agent.decision.routing import identity
                router._save(identity(self.config), identity(self.config),
                             'candidate_initialization_failed')
                return
            self.config.llm = selected.llm
            self.config.generation_config = selected.generation_config
            rebuilt.config = self.config
            self.llm = rebuilt
            self._llm_fp = llm_runtime_token(self.config)
            self.runtime.llm = self.llm
            self._bind_memory_llm()
            if self.context_assembler:
                for strategy in self.context_assembler.strategies:
                    if hasattr(strategy, 'llm'):
                        strategy.llm = self.llm

    def _emit_decision(self, payload):
        from ms_agent.ui.events import DecisionActivity
        # Retrieval and routing already report usage directly to the journal.
        if (payload.get('phase') in ('finish', 'process', 'context')
                and 'usage' in payload):
            self._record_semantic_usage(payload)
        if self._event_sink is not None:
            self._event_sink.emit(
                DecisionActivity(
                    selected_model=(payload.get('selected') or {}).get('model', ''),
                    **{
                        key: payload[key]
                        for key in ('phase', 'action', 'reason', 'evidence_id',
                                    'elapsed_ms') if key in payload
                    }))
        if payload.get('phase') == 'context' and self.session_log is not None:
            self.session_log.record_decision(payload)

    def _init_session_log(self) -> None:
        """Create SessionLog and ContextAssembler if session logging is enabled.

        Both blocks are optional; sensible defaults apply when omitted.  Full
        YAML schema::

            # Append-only message log (source of truth for history).
            session_log:
              enabled: true            # default true; set false to disable
              dir: output/sessions     # default: <output_dir>/sessions
              session_key: my-session  # default: random session_<hex>
              # Token budget passed to the ContextAssembler:
              context_limit: 128000    # max tokens kept in the live window
              reserved_buffer: 20000   # legacy compression trigger buffer

            # Non-destructive context compaction (rebuilt every loop round).
            compaction:
              enabled: true            # default true; false -> no strategies
              context_limit: 128000    # overrides session_log.context_limit
              reserved_buffer: 20000
              strategies:
                - name: summary_compactor
                  enabled: true
              # tool_output_pruner is opt-in: it may remove unique evidence.

        With ``compaction.enabled: false`` the assembler is created with an
        empty strategy list (history is still logged, just never compressed).
        """
        session_cfg = getattr(self.config, 'session_log', None)
        enabled = getattr(session_cfg, 'enabled',
                          True) if session_cfg else True
        if not enabled:
            return

        session_dir = getattr(session_cfg, 'dir',
                              None) if session_cfg else None
        if session_dir is None:
            # Sessions live globally, keyed by the work dir (Claude Code style),
            # decoupled from output_dir. An explicit session_log.dir (set by the
            # WebUI/Server per project) still wins. Legacy <output_dir>/sessions
            # is migrated forward if present.
            from ms_agent.project.paths import global_sessions_dir
            output_dir = getattr(self.config, 'output_dir', 'output')
            session_dir = str(global_sessions_dir(output_dir))
            legacy_dir = os.path.join(output_dir, 'sessions')
            if os.path.isdir(legacy_dir) and not os.path.isdir(session_dir):
                try:
                    import shutil
                    shutil.copytree(legacy_dir, session_dir)
                except Exception:
                    pass

        session_key = getattr(session_cfg, 'session_key',
                              None) if session_cfg else None
        controller = getattr(self, '_input_controller', None)
        self.session_log = (
            controller.log if controller is not None else SessionLog(
                session_dir, session_key=session_key))

        compaction_cfg = getattr(self.config, 'compaction', None)
        compaction_enabled = (
            getattr(compaction_cfg, 'enabled', True)
            if compaction_cfg else True)

        if not compaction_enabled:
            self.context_assembler = ContextAssembler(
                session_log=self.session_log,
                strategies=[],
                config=self._build_assembler_config(compaction_cfg,
                                                    session_cfg),
            )
            return

        strategies = self._build_compaction_strategies(compaction_cfg)
        assembler_config = self._build_assembler_config(
            compaction_cfg, session_cfg)
        flush_callback = self._make_memory_flush_callback()

        self.context_assembler = ContextAssembler(
            session_log=self.session_log,
            strategies=strategies,
            config=assembler_config,
            memory_flush_callback=flush_callback,
        )

    def _build_compaction_strategies(self, compaction_cfg):
        """Build the strategy list from YAML ``compaction.strategies``."""
        if compaction_cfg and hasattr(compaction_cfg, 'strategies'):
            strategies = []
            for s_cfg in compaction_cfg.strategies:
                name = getattr(s_cfg, 'name', '')
                if not getattr(s_cfg, 'enabled', True):
                    continue
                if name == 'tool_output_pruner':
                    strategies.append(ToolOutputPruner())
                elif name == 'summary_compactor':
                    strategies.append(SummaryCompactor(llm=self.llm))
                else:
                    logger.warning(f'Unknown compaction strategy: {name}')
            return strategies

        return [SummaryCompactor(llm=self.llm)]

    def _build_assembler_config(self, compaction_cfg, session_cfg):
        """Merge compaction params from ``compaction`` and ``session_log``."""
        config: Dict[str, Any] = {}

        if session_cfg:
            for key in ('context_limit', 'reserved_buffer', 'prune_protect'):
                val = getattr(session_cfg, key, None)
                if val is not None:
                    config[key] = val

        if compaction_cfg:
            for key in ('context_limit', 'reserved_buffer'):
                val = getattr(compaction_cfg, key, None)
                if val is not None:
                    config[key] = val
            if hasattr(compaction_cfg, 'strategies'):
                for s_cfg in compaction_cfg.strategies:
                    if getattr(s_cfg, 'name', '') == 'tool_output_pruner':
                        pp = getattr(s_cfg, 'prune_protect', None)
                        if pp is not None:
                            config['prune_protect'] = pp

        from ms_agent.llm.context_budget import runtime_budget
        config.update(
            runtime_budget(self.config, getattr(self, '_observed_context', None)))
        config['model'] = getattr(
            getattr(self.config, 'llm', None), 'model', '')
        config.setdefault('prune_protect',
                          min(40000, config['compression_threshold'] // 3))
        for key in ('summary_prompt', 'summary_max_tokens',
                    'summary_input_tokens', 'summary_input_char_limit',
                    'summary_max_calls', 'summary_reasoning_effort'):
            value = getattr(compaction_cfg, key, None)
            if value is not None:
                config[key] = value
        return config

    def _emit_compaction_status(self, operation):
        from ms_agent.ui.events import ContextCompactionStatus
        if self._event_sink is not None:
            self._event_sink.emit(
                ContextCompactionStatus(
                    operation_id=operation['id'],
                    trigger=operation['trigger'],
                    status=operation['status'],
                    reason=operation.get('reason', ''),
                    started_at_ms=operation.get('started_at_ms', 0)))

    async def compact_context(self,
                              *,
                              force=False,
                              trigger='auto',
                              injected_tokens=0,
                              overflow=False):
        """Shared automatic, button and slash path. The caller owns the session.

        Manual callers wait for the input boundary; this method never appends
        a user prompt or runs the main conversation model after summarizing.
        """
        import uuid

        if self.context_assembler is None or self.session_log is None:
            return {'status': 'unavailable'}
        assembler = self.context_assembler
        config = self._build_assembler_config(
            getattr(self.config, 'compaction', None),
            getattr(self.config, 'session_log', None))
        tools = await self.tool_manager.get_tools()
        from ms_agent.session.strategies.tool_pruner import _estimate_tokens
        from ms_agent.llm.token_budget import request_key
        if config.get('context_identity'):
            config['request_key'] = request_key(config['context_identity'], tools)
        config['tool_tokens'] = _estimate_tokens(
            json.dumps(tools, ensure_ascii=False)) if tools else 0
        # Strategies work on the durable window. Reserve space for additions
        # that only exist in the live request, without persisting them.
        config['injected_tokens'] = injected_tokens
        config.update(
            force_compaction=force or overflow,
            trigger=trigger,
            operation_id=uuid.uuid4().hex)
        assembler.config = config
        # Explicit manual requests can summarize even if automatic upkeep is off.
        original_strategies = assembler.strategies
        if force:
            from ms_agent.session.strategies.decision_compactor import DecisionContextCompactor
            if getattr(getattr(self.config, 'execution', None), 'mode',
                       'standard') == 'decision':
                strategy = next((s for s in original_strategies if isinstance(
                    s, DecisionContextCompactor)), None)
                if strategy is None:
                    raw = getattr(getattr(self.config, 'decision', None),
                                  'context', None)
                    strategy = DecisionContextCompactor(
                        self.llm, log=self.session_log,
                        options=OmegaConf.to_container(raw) if raw else None)
                assembler.strategies = [strategy]
            else:
                assembler.strategies = [SummaryCompactor(self.llm)]
        for strategy in assembler.strategies:
            if hasattr(strategy, 'llm'):
                strategy.llm = self.llm
        operation = {
            'id': config['operation_id'],
            'trigger': trigger,
            'status': 'running'
        }

        def announce():
            # Multiple strategies may run during one operation.
            if 'started_at_ms' in operation or operation['status'] != 'running':
                return
            operation['started_at_ms'] = int(time.time() * 1000)
            self._emit_compaction_status(operation)

        try:
            if force:
                self.session_log.record_context_operation(operation)
            elif self._event_sink is not None and assembler.strategies:
                # Strategies run in a worker. Emit on the owning event loop.
                loop = asyncio.get_running_loop()

                def on_start():
                    loop.call_soon_threadsafe(announce)

                config['_on_compaction_start'] = on_start
            self.context_operation = operation
            from ms_agent.llm.cost import usage_scope
            with usage_scope(self.session_log.record_usage, self.config,
                             'compaction'):
                messages = await assembler.assemble_async(
                    is_current=lambda: getattr(self, '_rollback_messages', None)
                    is None and (force or not self.runtime.should_stop))
            events = [
                e for e in self.session_log.get_compaction_events()
                if e.get('operation_id') == operation['id']
                and e.get('status') == 'completed'
            ]
            status = 'completed' if events else ('failed' if any(
                getattr(s, 'last_result', '') == 'failed'
                for s in assembler.strategies) else 'not_needed')
            if overflow and not events:
                # A rejected window cannot continue unchanged. Record a single
                # blocked operation even when there was nothing to summarize.
                raise ContextBudgetExceeded('No smaller context available.')
            operation['status'] = status
            if events:
                operation.update(
                    before_tokens=events[0]['tokens_before'],
                    after_tokens=events[-1]['tokens_after'],
                    memory_status=events[-1].get('memory',
                                                 {}).get('status', 'skipped'))
                if self._event_sink is not None:
                    self._event_sink.emit(
                        ContextCompacted(
                            strategy=events[-1].get('strategy', ''),
                            source_lines=events[-1].get('source_lines', 0),
                            before_tokens=operation['before_tokens'],
                            after_tokens=operation['after_tokens'],
                            operation_id=operation['id'],
                            trigger=trigger,
                            memory_status=operation['memory_status']))
            return {**operation, 'messages': messages}
        except asyncio.CancelledError:
            operation['status'] = 'cancelled'
            raise
        except ContextBudgetExceeded as error:
            # A protected tool exchange or fixed instructions can exceed the
            # hard limit before any summary request can be made.
            if not force and assembler.strategies:
                announce()
            operation['status'] = 'blocked'
            reason = error.reason
            if not assembler.strategies:
                reason = 'disabled'
            elif reason == 'window_exceeded' and any(
                    getattr(s, 'last_result', '') == 'failed'
                    for s in assembler.strategies):
                reason = 'summary_overflow'
            operation['reason'] = reason
            if trigger in ('auto', 'retry'):
                self.session_log.pause_context(operation['id'])
            raise
        except Exception:
            operation['status'] = 'failed'
            raise
        finally:
            config.pop('_on_compaction_start', None)
            assembler.strategies = original_strategies
            if force or trigger != 'auto' or operation[
                    'status'] != 'not_needed':
                self.session_log.record_context_operation(operation)
            terminal = operation['status']
            if not force and terminal != 'completed' and (
                    'started_at_ms' in operation
                    or terminal in ('blocked', 'failed')):
                self._emit_compaction_status(operation)

    async def _step_with_usage(self, messages):
        from ms_agent.llm.cost import usage_scope
        sink = self.session_log.record_usage if self.session_log is not None else None
        with usage_scope(sink, self.config, 'conversation'):
            async for result in self.step(messages):
                yield result

    async def _compact_augmented_context(self, messages, notifications,
                                         trigger, *, steered):
        """Make at most one additional pass when live injections cross the
        threshold. Reapply transient input only if a new window was committed.
        """
        from ms_agent.llm.token_budget import (estimate_message_tokens,
                                               estimate_request)

        assembler = self.context_assembler
        if not assembler or not assembler.strategies:
            return messages
        budget = assembler.config
        threshold = budget.get('compression_threshold')
        if threshold is None or estimate_request(messages, budget) < threshold:
            return messages
        rows = self.session_log.get_visible_messages()
        # Steering is already in the journal but arrived after assembly.
        # It can change both the budget and which user input is protected.
        if not steered and estimate_request(rows, budget) >= threshold:
            return messages
        extra = max(
            0,
            sum(map(estimate_message_tokens, messages))
            - sum(map(estimate_message_tokens, rows)))
        if not steered and not extra:
            return messages
        result = await self.compact_context(
            trigger=trigger, injected_tokens=extra)
        if result['status'] != 'completed':
            return messages
        rebuilt = result['messages']
        if notifications:
            rebuilt.append(
                Message(role='user', content='\n'.join(notifications)))
        if self._skill_runtime:
            self._skill_runtime.maybe_refresh_system_prompt(rebuilt)
        return await self.condense_memory(rebuilt)

    async def update_context_snapshot(self, messages):
        try:
            return await self._update_context_snapshot(messages)
        except Exception:
            logger.debug('Context usage estimate unavailable', exc_info=True)
            return None

    async def _update_context_snapshot(self, messages):
        """Publish SDK estimates at request/response boundaries, never per token."""
        from ms_agent.llm.context_budget import resolve_model_metadata
        from ms_agent.session.context_status import context_snapshot, reported_usage
        from ms_agent.ui.events import ContextUpdated
        if self.session_log is None or self.context_assembler is None:
            return None
        tools = await self.tool_manager.get_tools()
        llm = getattr(self.config, 'llm', {})
        metadata = resolve_model_metadata(self.config) or {}
        rows = self.session_log.get_visible_messages()
        snapshot = context_snapshot(
            messages,
            self.context_assembler.config,
            tools=tools,
            system_sections=getattr(self, '_system_sections', None),
            model=llm.get('model', ''),
            provider=llm.get('service', ''),
            catalog_revision=metadata.get('catalog_revision'),
            signature=getattr(self, '_context_config_signature', ''),
            window_start=self.session_log.last_consolidated,
            tail_seq=rows[-1]['seq'] if rows else -1)
        snapshot['auto_compaction'] = bool(self.context_assembler.strategies)
        # Request snapshots advance before a reply arrives. Carry one completed
        # display sample across tool steps and reloads, never into admission.
        sample = None
        usage = reported_usage(rows)
        if usage:
            sample = dict(reported_usage=usage,
                          estimated_breakdown=snapshot['estimated_breakdown'])
        else:
            prior = self.session_log.get_metadata().get('context_snapshot') or {}
            if isinstance(prior, dict) and all(prior.get(k) == snapshot[k] for k in (
                    'signature', 'catalog_revision', 'provider', 'model',
                    'context_limit')):
                sample = prior.get('last_reported')
        self.session_log.set_metadata_field(
            'context_snapshot', dict(snapshot, last_reported=sample))
        if self._event_sink is not None:
            self._event_sink.emit(ContextUpdated(snapshot=snapshot))
        return snapshot

    def _make_memory_flush_callback(self):
        """Attempt memory extraction before the independent context commit."""

        async def _flush(discarded_messages):
            from ms_agent.session.context_assembler import _dicts_to_messages

            outcomes = []
            for memory_tool in self.memory_tools:
                if hasattr(memory_tool, 'flush'):
                    # Use the same restore path as model context: tool-result
                    # ids/names, arguments, reasoning and media must survive.
                    msgs = _dicts_to_messages(deepcopy(discarded_messages))
                    outcomes.append(await memory_tool.flush(msgs))
            return ('updated' if 'updated' in outcomes else 'unchanged' if any(
                o != 'skipped' for o in outcomes) else 'skipped')

        return _flush

    def log_output(self, content: Union[str, list]):
        """
        Log formatted output with a tag prefix.

        Args:
            content (Union[str, list]): Content to log. Can be a string or a list (for multimodal content).
        """
        # Handle multimodal content (list type)
        if isinstance(content, list):
            # Extract text from multimodal content
            text_parts = []
            for item in content:
                if isinstance(item, dict):
                    if item.get('type') == 'text':
                        text_parts.append(item.get('text', ''))
                    elif item.get('type') == 'image_url':
                        img_url = item.get('image_url', {}).get('url', '')
                        text_parts.append(f'[Image: {img_url[:50]}...]')
            content = ' '.join(text_parts)

        # Ensure content is a string
        if not isinstance(content, str):
            content = str(content)

        if len(content) > 1024:
            content = content[:512] + '\n...\n' + content[-512:]
        for line in content.split('\n'):
            for _line in line.split('\\n'):
                logger.info(f'[{self.tag}] {_line}')

    def handle_new_response(self, messages: List[Message],
                            response_message: Message):
        assert response_message is not None, 'No response message generated from LLM.'
        if response_message.tool_calls:
            self.log_output('[tool_calling]:')
            for tool_call in response_message.tool_calls:
                tool_call = deepcopy(tool_call)
                if isinstance(tool_call['arguments'], str):
                    try:
                        tool_call['arguments'] = json.loads(
                            tool_call['arguments'])
                    except json.decoder.JSONDecodeError:
                        pass
                self.log_output(
                    json.dumps(tool_call, ensure_ascii=False, indent=4))

        if messages[-1] is not response_message:
            messages.append(response_message)

        # NOTE: a tool-call-only assistant turn is left with EMPTY content on
        # purpose. It used to be filled with a 'Let me do a tool calling.'
        # placeholder, but that leaked into both the session log and the model
        # context (a fake assistant utterance). An assistant message carrying
        # tool_calls needs no text on any supported transport — the provider
        # adapters serialize empty content as null/omitted (OpenAI family) or as
        # tool_use blocks with no text block (Anthropic). See _format_input_message.

        # Stamp the reasoning elapsed time onto the assistant message so it can
        # be persisted for replay (display only — never re-enters the LLM, see
        # _msg_to_dict; the attribute is not a dataclass field so to_dict_clean
        # skips it). Cleared after use so it doesn't leak to the next message.
        dur = getattr(self, '_last_reasoning_duration', None)
        if dur is not None and getattr(response_message, 'reasoning_content',
                                       ''):
            response_message._reasoning_duration = dur
        self._last_reasoning_duration = None

    def _append_task_notifications(self,
                                   messages: List[Message]) -> List[Message]:
        """Inject drained TaskManager completion notices as a user message."""
        if self.task_manager is None:
            return messages
        notes = self.task_manager.drain_notifications()
        if not notes:
            return messages
        body = '[Background task updates]\n' + '\n'.join(notes)
        messages.append(Message(role='user', content=body))
        return messages

    @staticmethod
    def _close_llm_stream(llm, response=None) -> None:
        """Best-effort cleanup, including a response returned after cancellation."""
        for close in (getattr(llm, 'interrupt',
                              None), getattr(response, 'close', None)):
            if callable(close):
                try:
                    close()
                except Exception:  # teardown must not mask the original error
                    pass

    @contextmanager
    def _request_boundary(self):
        """Only classify failures opening a request or getting its first chunk."""
        from ms_agent.llm.context_budget import provider_overflow, runtime_budget
        try:
            yield
        except Exception as error:
            limit = provider_overflow(error)
            if limit is None:
                raise
            if limit:
                budget = runtime_budget(self.config)
                if not budget['model_context_limit']:
                    self._observed_context = (budget['context_identity'], limit)
            raise ContextBudgetExceeded(
                'The provider rejected the context length.',
                provider_rejected=True) from error

    async def _generate_response(self, messages, tools):
        """Open a synchronous model request without blocking the event loop.

        Cancellation cannot stop a Python worker thread. If the request returns
        after its caller has gone, the worker closes that response instead of
        abandoning it. The lock covers only ownership transfer, never I/O.
        """
        from ms_agent.llm.context_budget import request_output, runtime_budget
        from ms_agent.llm.token_budget import request_key
        from ms_agent.session.context_assembler import check_context_budget

        budget = runtime_budget(self.config,
                                getattr(self, '_observed_context', None))
        budget['request_key'] = request_key(budget['context_identity'], tools)
        used = check_context_budget(messages, budget, tools)
        output_kwargs = request_output(self.config, budget, used)
        from ms_agent.llm.router import LLMProvider
        from ms_agent.utils.llm_utils import (raise_if_cancelled,
                                              request_cancellation)

        lock = threading.Lock()
        llm = self.llm
        owner = llm.transport if isinstance(llm, LLMProvider) else llm
        cancelled = threading.Event()
        abandoned = False
        response = None

        def generate():
            nonlocal response
            with request_cancellation(owner, cancelled):
                raise_if_cancelled(cancelled)
                result = llm.generate(messages, tools=tools, **output_kwargs)
                raise_if_cancelled(cancelled, owner)
                with lock:
                    discard = abandoned
                    if not discard:
                        response = result
                if discard:
                    self._close_llm_stream(llm, result)
                return result

        try:
            with self._request_boundary():
                return await run_in_llm_executor(generate)
        except asyncio.CancelledError:
            cancelled.set()
            with lock:
                abandoned = True
                result = response
            self._close_llm_stream(llm, result)
            raise

    # retry_if: a hard 4xx (bad payload, content filter, auth) is a verdict on
    # the request, not a transient fault — retrying it 5× only adds ~40s of
    # backoff before the same failure surfaces.
    @async_retry(
        max_attempts=Agent.retry_count, delay=1.0, retry_if=is_retryable_error)
    async def step(
        self, messages: List[Message]
    ) -> AsyncGenerator[List[Message], Any]:  # type: ignore
        """
        Execute a single step in the agent's interaction loop.

        This method performs the following operations in sequence:
        1. Deep copies the current message history to avoid mutation issues.
        2. Refines memory based on the current conversation state.
        3. Triggers pre-response callbacks.
        5. Generates a response from the LLM using available tools.
        6. Optionally streams the response output to stdout.
        7. Triggers post-response callbacks.
        8. Handles parallel tool calls if needed.
        9. Triggers post-tool-call callbacks.
        10. Returns the updated message history.

        The step may be retried up to two times on failure due to the `@async_retry` decorator.

        Args:
            messages (List[Message]): Current message history.

        Returns:
            List[Message]: Updated message history after this step.
        """
        self._prepare_controlled_input(messages)
        await self._consume_steering(messages)
        shared_messages = messages
        messages = deepcopy(messages)
        messages = self._append_task_notifications(messages)
        from ms_agent.hooks.context import (apply_hook_result_to_messages,
                                            condense_hook_attachments_for_llm,
                                            extract_latest_user_prompt)
        messages = condense_hook_attachments_for_llm(messages)

        # UserPromptSubmit for multi-turn user input (InputCallback path)
        hook_runtime = getattr(self, '_hook_runtime', None)
        if (hook_runtime is not None and not hook_runtime.is_empty and messages
                and messages[-1].role == 'user' and self.runtime.round > 0
                and not getattr(messages[-1], '_decision_feedback', False)
                and not getattr(messages[-1], '_context_summary', False)
                and getattr(self, '_input_controller', None) is None):
            prompt_text = extract_latest_user_prompt(messages)
            submit = await hook_runtime.run_user_prompt_submit(prompt_text)
            if submit.action in ('deny', 'block'):
                if messages and messages[-1].role == 'user':
                    messages.pop()
                messages.append(
                    Message(
                        role='system',
                        content=(
                            f'UserPromptSubmit operation blocked by hook:\n'
                            f'{submit.reason}\n\nOriginal prompt: {prompt_text}'
                        ),
                    ))
                self.runtime.should_stop = True
                yield messages
                return
            apply_hook_result_to_messages(
                messages, submit, hook_event='UserPromptSubmit')

        # Expanded hook context can shift the slice used for round persistence.
        for message in messages:
            message._step_context = True
        generated_response = (
            not self.load_cache) or messages[-1].role != 'assistant'
        if generated_response:
            await self.on_generate_response(messages)
            tools = await self.tool_manager.get_tools()
            shared_len = len(shared_messages)
            if await self._consume_steering(shared_messages):
                messages.extend(deepcopy(shared_messages[shared_len:]))
                messages = condense_hook_attachments_for_llm(messages)
                for message in messages:
                    message._step_context = True

            if self.stream:
                if self.stream_output:
                    self.log_output('[assistant]:')
                _content = ''
                _reasoning = ''
                is_first = True
                _response_message = None
                _printed_reasoning_header = False
                _printed_reasoning_footer = False
                # index -> arguments length already announced, so a long tool
                # call reports progress instead of going silent (see
                # ui.events.ToolCallComposing).
                _composing: Dict[int, int] = {}
                _reported_images = False
                from ms_agent.llm.router import LLMProvider
                from ms_agent.utils.llm_utils import request_cancellation
                _llm = self.llm
                _owner = (
                    _llm.transport if isinstance(_llm, LLMProvider) else _llm)
                _gen = await self._generate_response(messages, tools)
                _NO_MORE = object()
                _stopped = threading.Event()
                _stream_lock = threading.Lock()

                def _next_chunk(_g=_gen):
                    # Cancellation must never close an iterator during its worker's next().
                    with _stream_lock:
                        if _stopped.is_set():
                            return _NO_MORE
                        try:
                            with request_cancellation(
                                    _owner, _stopped, bind_owner=False):
                                return next(_g)
                        except StopIteration:
                            return _NO_MORE
                        finally:
                            if _stopped.is_set():
                                self._close_llm_stream(None, _g)

                try:
                    while True:
                        if is_first:
                            with self._request_boundary():
                                _chunk = await run_in_llm_executor(_next_chunk)
                        else:
                            _chunk = await run_in_llm_executor(_next_chunk)
                        if _chunk is _NO_MORE:
                            break
                        _response_message = _chunk
                        if is_first:
                            messages.append(_response_message)
                            is_first = False

                        if self.stream_output and self.show_reasoning:
                            reasoning_text = (
                                getattr(_response_message, 'reasoning_content',
                                        '') or '')
                            # Some providers may reset / shorten content across chunks.
                            if len(reasoning_text) < len(_reasoning):
                                _reasoning = ''
                            new_reasoning = reasoning_text[len(_reasoning):]
                            if new_reasoning:
                                if not _printed_reasoning_header:
                                    self._emit_reasoning_start()
                                    _printed_reasoning_header = True
                                self._emit_reasoning_delta(new_reasoning)
                                _reasoning = reasoning_text

                        new_content = _response_message.content[len(_content):]
                        if self.stream_output and new_content:
                            if _printed_reasoning_header and not _printed_reasoning_footer:
                                self._emit_reasoning_end()
                                _printed_reasoning_footer = True
                            self._emit_content(new_content)
                        _content = _response_message.content
                        # Thinking ends when the model starts writing a tool call,
                        # not when the response drains — for a call carrying a
                        # whole file those are a minute apart, and both the UI
                        # timer and the persisted `reasoning_duration` read this
                        # boundary. Mirrors the content branch above.
                        if (_printed_reasoning_header
                                and not _printed_reasoning_footer and
                                self._is_writing_tool_call(_response_message)):
                            self._emit_reasoning_end()
                            _printed_reasoning_footer = True
                        self._emit_tool_composing(_response_message,
                                                  _composing)
                        if not _reported_images:
                            # After the first chunk, not before it: the payload's
                            # delivery record is written while formatting, and a
                            # gateway that answers 200 and then refuses the
                            # images is only discovered once the stream starts.
                            # Reporting earlier would confidently say "delivered"
                            # for exactly the requests that were not.
                            self._record_image_deliveries(messages)
                            _reported_images = True
                        messages[-1] = _response_message
                        yield messages
                finally:
                    _stopped.set()
                    if not _reported_images:
                        # A turn that produced nothing still attached images, and
                        # what became of them is still worth saying.
                        self._record_image_deliveries(messages)
                        _reported_images = True
                    self._close_llm_stream(_llm)
                    if _stream_lock.acquire(blocking=False):
                        try:
                            self._close_llm_stream(None, _gen)
                        finally:
                            _stream_lock.release()
                if self.stream_output:
                    if _printed_reasoning_header and not _printed_reasoning_footer:
                        self._emit_reasoning_end()

                    # Handle reasoning summaries that arrive after content
                    if self.show_reasoning and _response_message is not None:
                        final_reasoning = getattr(
                            _response_message, 'reasoning_content', '') or ''
                        if final_reasoning and not _printed_reasoning_header:
                            self._emit_reasoning_start()
                            self._emit_reasoning_delta(final_reasoning)
                            self._emit_reasoning_end()

                    self._emit_content_end()
            else:
                _response_message = await self._generate_response(
                    messages, tools)
                if self.show_reasoning:
                    reasoning_text = (
                        getattr(_response_message, 'reasoning_content', '')
                        or '')
                    if reasoning_text:
                        self._emit_reasoning_start()
                        self._emit_reasoning_delta(reasoning_text)
                        self._emit_reasoning_end()
                if _response_message.content:
                    if self._event_sink is not None:
                        self._emit_content(_response_message.content)
                        self._emit_content_end()
                    self.log_output('[assistant]:')
                    self.log_output(_response_message.content)

            # Price the individual responses BEFORE save_history/SessionLog.
            from ms_agent.llm.cost import price_usage_records
            price_usage_records(_response_message, self.config)
            for record in _response_message.usage_records:
                self.log_output('[usage_cost] '
                                + json.dumps(record, ensure_ascii=False))
            # Response generated
            self.handle_new_response(messages, _response_message)
            if (_response_message.usage_records
                    and _response_message.usage_records[-1].get('usage_available')):
                from ms_agent.llm.context_budget import context_identity
                from ms_agent.llm.token_budget import prefix_digest, request_key
                key = request_key(context_identity(self.config), tools)
                record = _response_message.usage_records[-1]
                record['context_digest'] = prefix_digest(messages, key)
            await self.on_tool_call(messages)
        else:
            # Set load_cache to `false` to avoid affect later operations
            self.load_cache = False
            # Meaning the latest message is `assistant`, this prevents a different response if there are sub-tasks.
            _response_message = messages[-1]
        self.save_history(messages)

        if _response_message.tool_calls:
            controller = getattr(self, '_input_controller', None)
            skip_tools = controller is not None and controller.has_steering()
            if self._event_sink is not None:
                for tc in _response_message.tool_calls:
                    self._event_sink.emit(
                        ToolCallStarted(
                            call_id=str(tc.get('id') or ''),
                            name=str(
                                tc.get('tool_name') or tc.get('name') or ''),
                            arguments=tc.get('arguments')))
            # Each call stamps its own ``_duration_ms`` (persistence/replay) and
            # emits its own ToolCallCompleted / PlanUpdated as it finishes —
            # inside parallel_tool_call, not after the batch, so one call held
            # up by an approval doesn't hold back its finished siblings.
            if skip_tools:
                from ms_agent.session.input_controller import \
                    skipped_tool_result
                for call in _response_message.tool_calls:
                    result = skipped_tool_result(call)
                    messages.append(result)
                    self._emit_tool_completed(result, 0)
            else:
                messages = await self.parallel_tool_call(messages)

        # usage
        # NOTE: token accounting must run BEFORE after_tool_call. The interactive
        # InputCallback fires inside after_tool_call and may read these counters
        # (e.g. /usage, /context); updating them first keeps those views current.
        prompt_tokens = _response_message.prompt_tokens
        completion_tokens = _response_message.completion_tokens
        cached_tokens = getattr(_response_message, 'cached_tokens', 0) or 0
        cache_creation_input_tokens = (
            getattr(_response_message, 'cache_creation_input_tokens', 0) or 0)
        reasoning_tokens = getattr(_response_message, 'reasoning_tokens',
                                   0) or 0
        if not generated_response:
            # Restoring a saved assistant is not a new API response/charge.
            prompt_tokens = completion_tokens = cached_tokens = 0
            cache_creation_input_tokens = reasoning_tokens = 0

        async with LLMAgent.TOKEN_LOCK:
            LLMAgent.TOTAL_PROMPT_TOKENS += prompt_tokens
            LLMAgent.TOTAL_COMPLETION_TOKENS += completion_tokens
            LLMAgent.TOTAL_CACHED_TOKENS += cached_tokens
            LLMAgent.TOTAL_CACHE_CREATION_INPUT_TOKENS += cache_creation_input_tokens
            LLMAgent.TOTAL_REASONING_TOKENS += reasoning_tokens
            LLMAgent.LAST_PROMPT_TOKENS = prompt_tokens
            LLMAgent.LAST_COMPLETION_TOKENS = completion_tokens
            LLMAgent.LAST_REASONING_TOKENS = reasoning_tokens

        # after_tool_call() is invoked by run_loop AFTER this step yields (not
        # here): its interactive InputCallback blocks awaiting the next prompt,
        # and step() is under @async_retry, so a quit/EOF here would re-run the
        # step and re-generate/re-persist. Keeping it out of the retry scope lets
        # run_loop persist this turn's assistant reply *before* the blocking read
        # (fixes: last answer lost / resume re-answering the last user turn).

        # tokens in the current step
        self.log_output(
            f'[usage] prompt_tokens: {prompt_tokens}, completion_tokens: {completion_tokens}'
        )
        if reasoning_tokens:
            self.log_output(
                f'[usage_reasoning] reasoning_tokens: {reasoning_tokens}')
        if cached_tokens or cache_creation_input_tokens:
            self.log_output(
                f'[usage_cache] cache_hit: {cached_tokens}, cache_created: {cache_creation_input_tokens}'
            )
        # total tokens for the process so far
        self.log_output(
            f'[usage_total] total_prompt_tokens: {LLMAgent.TOTAL_PROMPT_TOKENS}, '
            f'total_completion_tokens: {LLMAgent.TOTAL_COMPLETION_TOKENS}')
        if LLMAgent.TOTAL_CACHED_TOKENS or LLMAgent.TOTAL_CACHE_CREATION_INPUT_TOKENS:
            self.log_output(
                f'[usage_cache_total] total_cache_hit: {LLMAgent.TOTAL_CACHED_TOKENS}, '
                f'total_cache_created: {LLMAgent.TOTAL_CACHE_CREATION_INPUT_TOKENS}'
            )

        if self._event_sink is not None:
            self._event_sink.emit(
                TurnCompleted(
                    usage=UsageInfo(
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        reasoning_tokens=reasoning_tokens,
                        total_prompt_tokens=LLMAgent.TOTAL_PROMPT_TOKENS,
                        total_completion_tokens=LLMAgent.
                        TOTAL_COMPLETION_TOKENS)))

        yield messages

    def _emit_user_notice(self, text: str) -> None:
        """One line the user can act on. Not a log-level change."""
        if self._event_sink is not None:
            self._event_sink.emit(Notice(level='warning', text=text))
            return
        logger.error(text)

    async def _on_mcp_failure(
        self,
        name: str,
        phase: str,
        message: str,
        *,
        tool_name: str | None = None,
        exc: BaseException | None = None,
    ) -> None:
        """Count an MCP failure and, once it is unusable, reconnect later.

        The chat stays quiet. ``/mcp list`` shows the status. Quit still
        cleans up quietly.
        """
        runtime = self.mcp_runtime
        if runtime is None:
            return
        degraded = await runtime.record_failure(
            name, phase, message, tool_name=tool_name, exc=exc)
        if not degraded:
            return
        # Config is unchanged, so the next turn would skip MCP apply.
        # Clear the fingerprint and name the server so that turn reconnects.
        self._mcp_fp = None
        pending = getattr(self, '_mcp_reconnect_names', None)
        if pending is None:
            pending = set()
            self._mcp_reconnect_names = pending
        pending.add(name)

    def prepare_llm(self):
        """Initialize the LLM model from the configuration."""
        self.llm: LLM = LLM.from_config(self.config)
        from ms_agent.llm.runtime_token import llm_runtime_token
        self._llm_fp = llm_runtime_token(self.config)
        # A client exists, so the next keyless episode may speak again.
        reset_credential_notice()

    def _stub_llm_for_setup(self) -> None:
        """Placeholder so slash commands can run before a key exists."""
        from types import SimpleNamespace
        model = str(
            OmegaConf.select(self.config, 'llm.model', default='') or '')
        self.llm = SimpleNamespace(
            config=self.config, model=model, _setup_stub=True)

    def _emit_credential_setup(self, exc: BaseException) -> None:
        # Startup and the first message of one keyless episode share this copy.
        global _credential_notice_sent
        if _credential_notice_sent:
            return
        _credential_notice_sent = True
        from ms_agent.llm.credentials import missing_api_key_setup_text
        service = str(
            OmegaConf.select(self.config, 'llm.service', default='') or '')
        text = missing_api_key_setup_text(exc, service)
        if self._event_sink is not None:
            self._event_sink.emit(Notice(level='warning', text=text))
        else:
            logger.warning(text)

    def _emit_pending_turn_resume(self) -> None:
        """The parked sentence is going out now that a client can be built."""
        from ms_agent.llm.credentials import PENDING_TURN_RESUME
        if self._event_sink is not None:

            # Not ``info``: that level is drawn as a command panel. This is
            # one status line, same weight as the other dim notices.
            self._event_sink.emit(
                Notice(level='status', text=PENDING_TURN_RESUME))
        else:
            logger.info(PENDING_TURN_RESUME)

    def _llm_credentials_present(self) -> bool:
        """True when a client can be built, so the waiting sentence can run."""
        from ms_agent.llm.llm import LLM
        try:
            LLM.from_config(self.config)
        except Exception:
            return False
        return True

    def _bind_memory_llm(self) -> None:
        """Point memory tools at the client that was just built."""
        for orch in list(getattr(self, 'memory_tools', None) or []):
            set_llm = getattr(orch, 'set_llm', None)
            if set_llm is None or self.llm is None:
                continue
            try:
                set_llm(self.llm)
            except Exception:
                logger.debug('memory llm rebind skipped', exc_info=True)

    async def _ensure_llm_ready(self, messages):
        """Build a real LLM after the first prompt, looping on missing keys."""
        from ms_agent.llm.credentials import client_rejected_missing_key
        if not getattr(self.llm, '_setup_stub',
                       False) and self.llm is not None:
            return messages
        self._credential_reprompted = False
        waited = False
        while True:
            try:
                self.prepare_llm()
                if self.runtime is not None:
                    self.runtime.llm = self.llm
                self._bind_memory_llm()
                if (waited and not self._credential_reprompted
                        and isinstance(messages, str) and messages.strip()):
                    self._emit_pending_turn_resume()
                return messages
            except Exception as e:
                if not (self._awaits_credentials()
                        and client_rejected_missing_key(e)):
                    raise
                waited = True
                self._stub_llm_for_setup()
                if self.runtime is not None:
                    self.runtime.llm = self.llm
                self._emit_credential_setup(e)
                from ms_agent.command.interactive import InteractiveSession
                session = InteractiveSession(
                    self._get_command_router(),
                    source='tui' if self._input_source is not None else 'cli',
                    input_source=self._input_source,
                    event_sink=self._event_sink)
                turn = await session.run_turn(
                    messages=None,
                    runtime=self.runtime,
                    retry_when=self._llm_credentials_present)
                if turn.action == 'quit':
                    self.runtime.should_stop = True
                    return None
                if turn.text:
                    messages = turn.text
                    self._pending_attachments = turn.attachments
                    self._credential_reprompted = True

    async def _hold_turn_until_llm_ready(self, messages, step_end_len) -> None:
        """A cleared key waits the same way a session that never had one does.

        The line that arrived with no client is not sent and not logged.
        The next line the user submits is, once a client can be built.
        Slash commands keep working. Quit ends the session. The turn is
        not failed, and the yellow setup panel is not used.
        """
        if not getattr(self.llm, '_setup_stub', False):
            return
        pending = None
        query = ''
        if (len(messages) > step_end_len
                and getattr(messages[-1], 'role', None) == 'user'):
            pending = messages[step_end_len:]
            content = pending[-1].content
            query = content if isinstance(content, str) else ''
            self._pending_attachments = getattr(pending[-1], 'attachments',
                                                None)
            del messages[step_end_len:]
        try:
            ready = await self._ensure_llm_ready(query)
        except Exception:
            if pending is not None:
                messages.extend(pending)
            raise
        if self.runtime.should_stop or ready is None:
            self.runtime.should_stop = True
            return
        if pending is not None and not getattr(self, '_credential_reprompted',
                                               False):
            messages.extend(pending)
            return
        if isinstance(ready, str) and ready:
            messages.append(
                Message(
                    role='user',
                    content=ready,
                    attachments=getattr(self, '_pending_attachments', None)
                    or []))

    def prepare_runtime(self):
        """Initialize the runtime context."""
        self.runtime: Runtime = Runtime(llm=self.llm)

    def read_history(self, messages: List[Message],
                     **kwargs) -> Tuple[DictConfig, Runtime, List[Message]]:
        """
        Load previous chat history from disk if available.

        Args:
            messages (List[Message]): Input message or history to resume from.

        Returns:
            Tuple[DictConfig, Runtime, List[Message]]: Updated config, runtime, and message history.
        """
        if isinstance(messages, str):
            query = messages
        else:
            query = messages[1].content
        if not query or not self.load_cache:
            return self.config, self.runtime, messages

        config, _messages = read_history(self.output_dir, self.tag)
        if config is not None and _messages is not None:
            # The yaml on disk has no keys. Fill them from settings / mcp.json
            # so this legacy resume does not ask for the key again.
            from ms_agent.utils.history_secrets import refill_history_config
            refill_history_config(config, getattr(self, 'output_dir', None))
            from omegaconf import open_dict

            from ms_agent.config.secrets import HOME_FIELD, secret_home
            with open_dict(config):
                config[HOME_FIELD] = str(secret_home(self.config))
                if getattr(self.config, '_managed_credentials', False):
                    # Historical config restores execution state, not retired
                    # WebUI credentials. Include auxiliary model/tool configs.
                    config.llm = self.config.llm
                    config.tools = self.config.tools
                    if getattr(self.config, 'memory', None) is not None:
                        config.memory = self.config.memory
                    config._managed_credentials = True
            if hasattr(config, 'runtime'):
                runtime = Runtime(llm=self.llm)
                runtime.from_dict(config.runtime)
                delattr(config, 'runtime')
                if self.mcp_runtime is not None:
                    runtime._mcp_runtime = self.mcp_runtime
            else:
                runtime = self.runtime
            if _messages[-1].role == 'tool':
                # Ignore and redo the last tool response
                # This is because it's the last calling, the unhandled error may be started from here
                _messages = _messages[:-1]
            return config, runtime, _messages
        else:
            return self.config, self.runtime, messages

    def get_user_id(self, default_user_id=DEFAULT_USER) -> Optional[str]:
        user_id = default_user_id
        if hasattr(self.config, 'memory') and self.config.memory:
            for memory_config in self.config.memory:
                if hasattr(memory_config, 'user_id') and memory_config.user_id:
                    user_id = memory_config.user_id
                    break
        return user_id

    def _get_step_memory_info(self, memory_config: DictConfig):
        user_id, agent_id, run_id, memory_type = get_memory_meta_safe(
            memory_config, 'add_after_step')
        if all(value is None
               for value in [user_id, agent_id, run_id, memory_type]):
            return None, None, None, None
        user_id = user_id or getattr(memory_config, 'user_id', None)
        return user_id, agent_id, run_id, memory_type

    def _get_run_memory_info(self, memory_config: DictConfig):
        user_id, agent_id, run_id, memory_type = get_memory_meta_safe(
            memory_config,
            'add_after_task',
            default_user_id=getattr(memory_config, 'user_id', None),
        )
        if all(value is None
               for value in [user_id, agent_id, run_id, memory_type]):
            return None, None, None, None
        user_id = user_id or getattr(memory_config, 'user_id', None)
        agent_id = agent_id or self.tag
        memory_type = memory_type or None
        return user_id, agent_id, run_id, memory_type

    async def add_memory(self, messages: List[Message], add_type, **kwargs):
        from ms_agent.llm.cost import usage_scope
        log = getattr(self, 'session_log', None)
        with usage_scope(log.record_usage if log else None, self.config,
                         'memory'):
            return await self._add_memory(messages, add_type, **kwargs)

    async def _add_memory(self, messages: List[Message], add_type, **kwargs):
        messages = [
            m for m in messages
            if not getattr(m, '_decision_feedback', False)
        ]
        if hasattr(self.config, 'memory') and self.config.memory:
            for tool, (_, memory_config) in zip(self.memory_tools,
                                                self.config.memory.items()):
                timestamp = kwargs.get('timestamp', '')
                if add_type == 'add_after_task':
                    user_id, agent_id, run_id, memory_type = self._get_run_memory_info(
                        memory_config)
                    should_early = getattr(tool, 'should_early_add_after_task',
                                           False)
                    early_done = getattr(tool, 'early_add_after_task_done',
                                         False)

                    if timestamp == 'early':
                        if not (should_early and not early_done):
                            # pass memory tool.run
                            continue
                        tool.early_add_after_task_done = True
                    else:
                        if early_done:
                            # pass memory tool.run
                            continue

                else:
                    user_id, agent_id, run_id, memory_type = self._get_step_memory_info(
                        memory_config)

                if not any(v is not None
                           for v in [user_id, agent_id, run_id, memory_type]):
                    continue
                # Ingestion runs an extraction LLM + embeddings (seconds).
                # Backends that support it take the write off the turn's
                # critical path — schedule_add returns immediately and the
                # write serializes against retrieval on the store's own lock.
                # Others (legacy memory types) keep the awaited behaviour.
                if add_type == 'add_after_step' and hasattr(
                        tool, 'schedule_add'):
                    tool.schedule_add(
                        messages,
                        user_id=user_id,
                        agent_id=agent_id,
                        run_id=run_id,
                        memory_type=memory_type)
                    continue
                await tool.add(
                    messages,
                    user_id=user_id,
                    agent_id=agent_id,
                    run_id=run_id,
                    memory_type=memory_type)

    def save_history(self, messages: List[Message], **kwargs):
        """
        Save current chat history to disk for future resuming.

        Args:
            messages (List[Message]): Current message history to save.
        """
        query = None
        if len(messages) > 1 and messages[1].role == 'user':
            query = messages[1].content
        elif messages:
            query = messages[0].content
        if not query:
            return

        if not getattr(self.config, 'save_history', True):
            return

        config: DictConfig = deepcopy(self.config)
        config.runtime = self.runtime.to_dict()
        save_history(
            self.output_dir, task=self.tag, config=config, messages=messages)

    @staticmethod
    def _msg_to_dict(msg: Message) -> Dict[str, Any]:
        """Convert a Message to a plain dict for SessionLog.

        Preserves ``prompt_tokens`` and ``completion_tokens`` individually
        so that :class:`ContextAssembler` strategies can leverage API-reported
        usage data for accurate overflow detection.
        """
        d: Dict[str, Any] = {'role': msg.role, 'content': msg.content or ''}
        for key in ('input_id', 'turn_id', 'message_id', 'segment_id',
                    'execution_status', 'skip_reason', '_input_prepared'):
            value = getattr(msg, key, None)
            if value is not None:
                d[key] = value
        if msg.tool_calls:
            d['tool_calls'] = msg.tool_calls
        # Image refs must survive to disk: the SessionLog is the source of truth
        # a resumed session rebuilds context from, so dropping them here means
        # attached images vanish on reload (and on every context reassembly).
        # They are references, not bytes — cheap to persist.
        if getattr(msg, 'attachments', None):
            d['attachments'] = msg.attachments
        if hasattr(msg, 'tool_call_id') and msg.tool_call_id:
            d['tool_call_id'] = msg.tool_call_id
        if hasattr(msg, 'name') and msg.name:
            d['name'] = msg.name
        if getattr(msg, 'reasoning_content', ''):
            d['reasoning_content'] = msg.reasoning_content
            # Anthropic thinking blocks must be replayed verbatim (with their
            # signature) in a tool follow-up, so both round-trip. OpenAI-compat
            # transports drop reasoning via their input_msg allowlist, so this
            # never re-enters an OpenAI-style call.
            if getattr(msg, 'reasoning_signature', ''):
                d['reasoning_signature'] = msg.reasoning_signature
        # Display-only timings (stamped as plain attributes, not dataclass
        # fields, so to_dict_clean/asdict never send them to the model).
        if getattr(msg, '_reasoning_duration', None) is not None:
            d['reasoning_duration'] = msg._reasoning_duration
        if getattr(msg, '_duration_ms', None) is not None:
            d['duration_ms'] = msg._duration_ms
        for key in ('decision_feedback', 'context_summary', 'origin_seq'):
            value = getattr(msg, '_' + key, None)
            if value is not None:
                d[key] = value
        if getattr(msg, 'is_error', False):
            d['is_error'] = True
        prompt_tokens = int(getattr(msg, 'prompt_tokens', 0) or 0)
        completion_tokens = int(getattr(msg, 'completion_tokens', 0) or 0)
        if prompt_tokens:
            d['prompt_tokens'] = prompt_tokens
        if completion_tokens:
            d['completion_tokens'] = completion_tokens
        if prompt_tokens or completion_tokens:
            d['tokens'] = prompt_tokens + completion_tokens
        for key in ('cached_tokens', 'cache_creation_input_tokens',
                    'reasoning_tokens', 'usage_records', 'id',
                    '_responses_output_items'):
            value = getattr(msg, key, None)
            if value:
                d[key] = deepcopy(value)
        if getattr(msg, 'hook_attachments', None):
            d['hook_attachments'] = msg.to_dict()['hook_attachments']
        if getattr(msg, '_usage_invalidated', False):
            d['_usage_invalidated'] = True
        if getattr(msg, 'context_summary', False):
            d['context_summary'] = True
        return d

    def _persist_partial_round(self,
                               messages: List[Message],
                               pre_step_len: int,
                               marker: str = 'interrupted') -> None:
        """Seal an unfinished round into the SessionLog (best-effort).

        Called from run_loop's cancellation handler AND its exception handler,
        where the normal round-boundary persistence can no longer run.
        Serializes the round's in-memory rows and appends the protocol-repaired
        records built by :func:`build_partial_round_records`. Synchronous file
        I/O only (safe inside a cancelled task); never raises — sealing must not
        break the unwind.

        Sealing is not cosmetic: without it the log tail stays on a ``user`` or
        ``tool`` row, and the next resume rebuilds that same round and re-calls
        the model instead of reading the user's new prompt (see run_loop's
        ``load_cache`` guard). ``marker`` records why the round ended —
        ``interrupted`` for Stop, ``errored`` for a raised turn.
        """
        if self.session_log is None:
            return
        # Stamp the thinking elapsed onto the interrupted round's partial
        # reasoning message, else the row persists no `reasoning_duration` and
        # replay shows "thought 0s". Two cancel points need it:
        #  (a) cancelled MID-reasoning — `_emit_reasoning_end` never ran, so the
        #      elapsed was never computed; finalize it now from the start stamp;
        #  (b) reasoning already ended and cancel hit during BODY streaming — the
        #      elapsed is parked in `_last_reasoning_duration`, but
        #      `handle_new_response` (which normally stamps it) never ran.
        started = getattr(self, '_reasoning_started_at', None)
        if started is not None:
            dur = round(time.monotonic() - started)
            self._reasoning_started_at = None
        else:
            dur = getattr(self, '_last_reasoning_duration', None)
        if dur is not None:
            for msg in reversed(messages[pre_step_len:]):
                if (msg.role == 'assistant'
                        and getattr(msg, 'reasoning_content', '')
                        and getattr(msg, '_reasoning_duration', None) is None):
                    msg._reasoning_duration = dur
                    break
        try:
            controller = getattr(self, '_input_controller', None)
            rows = [
                self._msg_to_dict(msg) for msg in messages[pre_step_len:]
                if not getattr(msg, '_step_context', False) and not (
                    controller is not None and msg.role == 'user'
                    and getattr(msg, 'input_id', None) in controller.inputs)
            ]
            for record in build_partial_round_records(rows, marker=marker):
                # The WebUI fallback checks the current turn's rows. An
                # untagged SDK seal looks like a second unfinished request.
                if controller is not None and controller.active_turn:
                    controller.append_message(record)
                else:
                    self.session_log.append(record)
        except Exception:
            logger.warning('persist partial round failed', exc_info=True)

    def _report_mcp_availability(self, messages):
        failures = getattr(
            getattr(self.tool_manager, 'servers', None), 'startup_failures',
            {})
        if not failures or not messages or messages[-1].role != 'user':
            return messages
        from ms_agent.ui.events import Notice

        detail = '\n'.join(f'{name}: {reason}'
                           for name, reason in failures.items())
        if self._event_sink is not None:
            self._event_sink.emit(
                Notice(level='warning', text=detail, code='mcp_unavailable'))
        if self.session_log is not None:
            self.session_log.record_notice({
                'text': detail,
                'level': 'warning',
                'code': 'mcp_unavailable'
            })
        # External diagnostics are for the UI, never instructions for the LLM.
        # This fixed capability notice is added before pre_step_len so it does
        # not become durable conversation history or survive a reconnection.
        return [
            *messages,
            Message(
                role='system',
                content=
                ('Some optional MCP servers are unavailable this session. '
                 'Continue using available tools; do not claim to have used the '
                 'missing capabilities.'))
        ]

    async def run_loop(self, messages: Union[List[Message], str],
                       **kwargs) -> AsyncGenerator[Any, Any]:
        """Run the agent loop (LLM generation + tool calling).

        Skills, when configured, are exposed as standard tools
        (skills_list, skill_view, skill_manage) and injected into
        the system prompt—no special routing needed.

        Args:
            messages: Input prompt string or list of Message objects.
        """
        # Bound BEFORE the try so the exception handler can always read it:
        # setup (agent/LLM construction, credential resolution) raises well
        # before the round loop, and an unbound local there would turn a clean
        # provider error into an UnboundLocalError. None = no round to seal.
        pre_step_len: Optional[int] = None
        try:
            self.max_chat_round = getattr(self.config, 'max_chat_round',
                                          LLMAgent.DEFAULT_MAX_CHAT_ROUND)
            # Resolve interactive mode once; it gates both the initial >>>
            # prompt below and InputCallback registration just after.
            self._interactive = self._resolve_interactive(messages)
            self.register_callback_from_config()
            from ms_agent.llm.credentials import client_rejected_missing_key
            try:
                self.prepare_llm()
            except Exception as e:
                if not (self._awaits_credentials()
                        and client_rejected_missing_key(e)):
                    raise
                self._stub_llm_for_setup()
                self._emit_credential_setup(e)
            self.prepare_runtime()
            self.runtime.acquire_skill_usage = self._acquire_skill_usage
            self.runtime.release_skill_usage = self._release_skill_usage
            await self._acquire_skill_usage()
            self.runtime.compact_context = self.compact_context
            self.runtime.resume_pending_context = lambda: self.session_log.resume_pending_context(
            )
            self.runtime.clear_pending_context = lambda: self.session_log.set_metadata_field(
                'pending_context', None) if self.session_log else None
            await self.prepare_tools()
            await self.prepare_skills()
            await self.load_memory()
            await self.prepare_rag()
            await self.prepare_knowledge_search()
            self._init_session_log()
            await self._prepare_decision()
            self.runtime.tag = self.tag

            self.task_manager = TaskManager()
            for tool in self.tool_manager.extra_tools:
                if hasattr(tool, 'set_task_manager'):
                    tool.set_task_manager(self.task_manager)

            if messages is None:
                configured = getattr(
                    getattr(self.config, 'prompt', DictConfig({})), 'query',
                    None)
                if configured:
                    messages = configured
                elif self._interactive:
                    # On resume (restorable history), skip the initial prompt:
                    # restore below seeds context and the loop then prompts for
                    # the next turn via InputCallback. Leaving messages None here
                    # lets the restore block fill it.
                    if not self._has_restorable_history():
                        from ms_agent.command.interactive import \
                            InteractiveSession
                        session = InteractiveSession(
                            self._get_command_router(),
                            source='tui'
                            if self._input_source is not None else 'cli',
                            input_source=self._input_source,
                            event_sink=self._event_sink)
                        self._release_skill_usage()
                        turn = await session.run_turn(
                            messages=None, runtime=self.runtime)
                        if turn.action == 'quit':
                            # Exited at the interactive prompt without a task.
                            self.runtime.should_stop = True
                            await self.cleanup_tools()
                            return
                        await self._acquire_skill_usage()
                        messages = turn.text
                        if self._on_user_turn is not None:
                            await self._on_user_turn(None)
                        # create_messages() below builds the user Message from
                        # this string, so hand the turn's attachments over
                        # out-of-band rather than widening that signature.
                        self._pending_attachments = turn.attachments
                else:
                    # Non-interactive with no task: accept piped stdin as the
                    # query; otherwise fail clearly instead of blocking input().
                    piped = ('' if sys.stdin.isatty() else
                             sys.stdin.read().strip())
                    if not piped:
                        raise ValueError(
                            'No query provided. Pass --query, pipe input via '
                            'stdin, or run in an interactive terminal.')
                    messages = piped

            messages = await self._ensure_llm_ready(messages)
            if self.runtime.should_stop:
                await self.cleanup_tools()
                return

            # Load history and restore state
            restored_from_log = False
            if self.session_log is not None:
                restored = self.session_log.get_visible_messages()
                if restored and self.load_cache:
                    # Reuse the canonical dict->Message conversion so tool-use
                    # fields (tool_call_id, name) survive the round-trip.
                    from ms_agent.session.context_assembler import \
                        _dicts_to_messages
                    messages = _dicts_to_messages(restored)
                    # Resume: recover the round counter from the session log so
                    # we don't re-run new-task setup (skill routing,
                    # on_task_begin) or duplicate the seeded history.
                    self.runtime.round = self.session_log.round
                    restored_from_log = True
                else:
                    self.config, self.runtime, messages = self.read_history(
                        messages)
            else:
                self.config, self.runtime, messages = self.read_history(
                    messages)

            if self.runtime.round == 0 and not restored_from_log:
                # New task: create standardized messages first
                messages = await self.create_messages(messages)
                self._prepare_controlled_input(messages)

                hook_runtime = getattr(self, '_hook_runtime', None)
                if hook_runtime is not None:
                    hook_runtime.session_id = self.runtime.session_id

                # SessionStart before UserPromptSubmit (§9.3)
                await self.on_task_begin(messages)

                # UserPromptSubmit — first user message
                if (hook_runtime is not None and not hook_runtime.is_empty
                        and getattr(self, '_input_controller', None) is None):
                    from ms_agent.hooks.context import (
                        apply_hook_result_to_messages,
                        extract_latest_user_prompt)
                    prompt_text = extract_latest_user_prompt(messages)
                    submit = await hook_runtime.run_user_prompt_submit(
                        prompt_text)
                    if submit.action in ('deny', 'block'):
                        messages.append(
                            Message(
                                role='system',
                                content=
                                (f'UserPromptSubmit operation blocked by hook:\n'
                                 f'{submit.reason}\n\nOriginal prompt: {prompt_text}'
                                 ),
                            ))
                        await self.on_task_end(messages)
                        yield messages
                        await self.cleanup_tools()
                        return
                    apply_hook_result_to_messages(
                        messages, submit, hook_event='UserPromptSubmit')

                await self._attach_semantic_hint(messages)
                await self.do_rag(messages)
                commit_skills = self._attach_skill_update_notice(messages)
                # Durable recall attach BEFORE seeding: the block becomes part
                # of this turn in the log (skill-notice style), so it survives
                # context reassembly and keeps the prefix cache maximal.
                await self._attach_memory_recall(messages)
                # Head files were just read to build this head — baseline the
                # surface so later turns can detect (and announce) drift.
                self._init_prompt_surface()

                # Seed SessionLog with initial messages
                if self.session_log is not None:
                    for msg in messages:
                        self._append_session_message(msg, initial=True)
                    # Baseline the model here, not on the second turn: a switch
                    # made between turn 1 and turn 2 is exactly the case the
                    # notice exists for, and recording late would miss it.
                    self.session_log.active_model = (
                        self._capability_signature())
                if commit_skills is not None:
                    commit_skills()

            resume_waiting = bool(restored_from_log and messages
                                  and messages[-1].role == 'assistant'
                                  and not messages[-1].tool_calls)
            if resume_waiting and getattr(self, '_decision_supervisor',
                                          None) is not None:
                originals = [
                    r for r in self.session_log.records()
                    if r.get('role') and r.get('_source') != 'compaction'
                ]
                last = originals[-1] if originals else {}
                resume_waiting = bool(
                    last.get('interrupted') or last.get('errored') or any(
                        r.get('_type') == 'turn_checkpoint'
                        and r.get('assistant_seq') == last.get('seq')
                        for r in self.session_log.records()))
            for message in messages:
                if message.role != 'system':
                    self.log_output('[' + message.role + ']:')
                    self.log_output(message.content)
            while not self.runtime.should_stop:
                # A cleared key leaves a placeholder. Wait here, before
                # step(), the same way a session that never had a key waits.
                if getattr(self.llm, '_setup_stub', False):
                    if not self._awaits_credentials():
                        raise ValueError('No API key found for provider. '
                                         'Set config.llm.api_key.')
                    await self._hold_turn_until_llm_ready(
                        messages, len(messages))
                    if self.runtime.should_stop:
                        break
                await self._apply_initial_model_route(messages)
                # Rebuild context view from SessionLog (non-destructive
                # compression). This is the canonical history for the round, so
                # it must run before the per-round augmentations below.
                resume_requested = getattr(self.runtime,
                                           'resume_context_requested', False)
                self.runtime.resume_context_requested = False
                closed_tail = messages and messages[
                    -1].role == 'assistant' and not messages[-1].tool_calls
                assembled = None
                if self.context_assembler is not None and (not closed_tail or
                                                           resume_requested):
                    pre_step_len = len(messages)
                    assembled = await self.compact_context(
                        trigger='retry' if resume_requested else 'auto')
                    messages = assembled['messages']

                messages = self._apply_pending_rollback(messages)
                if not resume_waiting:
                    steered = await self._consume_steering(messages)
                    notifications = []
                    if self.task_manager is not None:
                        notifications = self.task_manager.drain_notifications()
                        if notifications:
                            messages.append(
                                Message(
                                    role='user',
                                    content='\n'.join(notifications)))
                    if self._skill_runtime:
                        self._skill_runtime.maybe_refresh_system_prompt(
                            messages)
                    messages = await self.condense_memory(messages)
                    if steered or (assembled
                                   and assembled['status'] == 'not_needed'):
                        pre_step_len = len(messages)
                        messages = await self._compact_augmented_context(
                            messages,
                            notifications,
                            'retry' if resume_requested else 'auto',
                            steered=steered)
                    # If assistant and tool content can be ignored, add memory earlier to reduce running time.
                    if getattr(self, '_input_controller', None) is None:
                        self._schedule_add_memory_after_task(
                            messages, timestamp='early')

                # Captured right before step() so only genuine step outputs are
                # appended to the SessionLog (ephemeral injections are excluded).
                messages = self._report_mcp_availability(messages)
                if not resume_waiting:
                    await self.update_context_snapshot(messages)
                pre_step_len = len(messages)
                if not resume_waiting:
                    try:
                        for attempt in range(2):
                            try:
                                async for messages in self._step_with_usage(messages):
                                    messages = self._apply_pending_rollback(messages)
                                    yield messages
                                break
                            except ContextBudgetExceeded as rejected:
                                # Never retry the same payload, replay tools, or
                                # force compaction when the user disabled it.
                                if (attempt or not rejected.provider_rejected
                                        or not self.context_assembler
                                        or not self.context_assembler.strategies):
                                    raise
                                result = await self.compact_context(overflow=True)
                                messages = result['messages']
                                if notifications:
                                    messages.append(Message(
                                        role='user', content='\n'.join(notifications)))
                                if self._skill_runtime:
                                    self._skill_runtime.maybe_refresh_system_prompt(messages)
                                messages = await self.condense_memory(messages)
                                pre_step_len = len(messages)
                                await self.update_context_snapshot(messages)
                    except (asyncio.CancelledError, GeneratorExit):
                        # The turn was interrupted mid-round (task cancelled, or the
                        # consumer closed the generator). Round persistence below
                        # never runs, so faithfully seal what this round produced —
                        # partial assistant text/reasoning, validated tool_calls
                        # plus synthesized interrupted tool results — before the
                        # cancellation unwinds. Sync file I/O only; must re-raise.
                        self._persist_partial_round(messages, pre_step_len)
                        # An interrupted round is never ingested into long-term
                        # memory: a half-finished answer is not durable
                        # conversational truth. Advance the ingest ledger past it
                        # (sync, in-memory + small file write) so the next turn's
                        # delta does not sweep the partial content in either.
                        # THIS ROUND ONLY -- the same slice `_persist_partial_round`
                        # takes. Handing over the whole history would mark earlier
                        # rounds as ingested too, including one a background ingest
                        # is still writing (extraction takes seconds), which loses
                        # it: the write finds an empty delta, or fails and is denied
                        # its retry.
                        for _mem_tool in self.memory_tools:
                            if hasattr(_mem_tool, 'mark_ingested'):
                                try:
                                    _mem_tool.mark_ingested(
                                        messages[pre_step_len:])
                                except Exception:  # noqa: E722 - never mask cancel
                                    pass
                        raise

                # Persist THIS round's step output (assistant + any tool
                # messages) NOW — before after_tool_call below, whose interactive
                # InputCallback blocks awaiting the next prompt. Without this a
                # turn's assistant reply would only be persisted when the next
                # turn starts (so a session's last answer is lost and resume
                # re-answers the last user turn). after_tool_call runs here (not
                # inside step) to stay outside step()'s @async_retry scope.
                step_end_len = len(messages)
                if self.session_log is not None:
                    for msg in messages[pre_step_len:step_end_len]:
                        self._append_session_message(msg)

                if not resume_waiting:
                    await self.update_context_snapshot(messages)

                if not resume_waiting and self.session_log is not None:
                    pending = self.session_log.get_metadata().get(
                        'pending_context')
                    if pending and pending.get('status') == 'resuming':
                        self.session_log.set_metadata_field(
                            'pending_context', None)

                if resume_waiting:
                    self.runtime.should_stop = True
                    await self.loop_callback('after_tool_call', messages)
                else:
                    await self.after_tool_call(messages, **kwargs)
                    steering_added = (
                        len(messages) > step_end_len
                        and getattr(messages[-1], '_input_prepared', False))
                    if (self._on_user_turn is not None
                            and len(messages) > step_end_len
                            and not steering_added
                            and not getattr(messages[-1], '_decision_feedback', False)):
                        await self._on_user_turn(messages)
                    # Drop happened on this line. Hold before the line is logged,
                    # so a missing key matches a session that never had one.
                    await self._hold_turn_until_llm_ready(
                        messages, step_end_len)
                    if self.runtime.should_stop:
                        break
                resume_waiting = False
                # New user turn (interactive multi-turn): attach the durable
                # augmentations BEFORE the slice below persists them — same
                # semantics as the round-0 attach. Order: state notice first
                # (prompt-files drift, prefixed), then recall (appended; its
                # query strips reminder blocks so notices never pollute it).
                commit_surface = None
                commit_model = None
                commit_skills = None
                if (len(messages) > step_end_len
                        and not getattr(messages[-1], '_decision_feedback', False)
                        and not getattr(messages[-1], '_input_prepared', False)):
                    self._prepare_controlled_input(messages)
                    commit_skills = self._attach_skill_update_notice(messages)
                    commit_surface = self._attach_prompt_update_notice(
                        messages)
                    commit_model = self._attach_model_switch_notice(messages)
                    await self._attach_semantic_hint(messages)
                    await self._attach_memory_recall(messages)
                self.runtime.round += 1

                # Persist whatever after_tool_call appended (the next user
                # message) and the round counter, so a later resume picks up here.
                if self.session_log is not None:
                    for msg in messages[step_end_len:]:
                        self._append_session_message(msg)
                    self.session_log.round = self.runtime.round
                if commit_surface is not None:
                    # Only now is the notice durably part of the turn — an
                    # interrupted persist re-fires it next time (over-notify,
                    # never silent-drop).
                    commit_surface()
                if commit_skills is not None:
                    commit_skills()
                if commit_model is not None:
                    commit_model()

                self.save_history(messages)

                # +1 means the next round the assistant may give a conclusion
                if self.runtime.round >= self.max_chat_round + 1:
                    if not self.runtime.should_stop:
                        cutoff_msg = Message(
                            role='assistant',
                            content=
                            f'Task {messages[1].content} was cutted off, because '
                            f'max round({self.max_chat_round}) exceeded.',
                        )
                        messages.append(cutoff_msg)
                        if self.session_log is not None:
                            self.session_log.append(
                                self._msg_to_dict(cutoff_msg))
                        self.save_history(messages)
                    self.runtime.should_stop = True
                    yield messages

            # save memory
            await self.on_task_end(messages)
            await self.cleanup_tools()
            yield messages

            self._schedule_add_memory_after_task(messages)

        except Exception as e:
            detail = exception_summary(e)
            logger.warning(detail)
            if isinstance(
                    e, ContextBudgetExceeded) and self.session_log is not None:
                pending = self.session_log.get_metadata().get(
                    'pending_context')
                if not pending or pending.get('status') != 'paused':
                    import uuid
                    identity = uuid.uuid4().hex
                    self.session_log.pause_context(identity)
                    self.context_operation = {
                        'id': identity,
                        'trigger': 'auto',
                        'status': 'blocked',
                        'reason': e.reason
                    }
                    self.session_log.record_context_operation(
                        self.context_operation)
                    self._emit_compaction_status(self.context_operation)
            # Seal the round FIRST. A raised turn leaves the log tail on a
            # `user`/`tool` row, and run_loop's resume guard only skips the
            # model call when the tail is `assistant` — so the next request
            # rebuilds this same round, re-sends the identical failing context,
            # and never reaches after_tool_call (which is what drains the queued
            # prompt). The user sees the turn "loop" while every resend is
            # silently discarded. Sealing closes the round, so the rebuilt agent
            # blocks on read_prompt and consumes the new message instead.
            if pre_step_len is not None:
                self._persist_partial_round(
                    messages, pre_step_len, marker='errored')
                if isinstance(e, ContextBudgetExceeded):
                    # The seal advances the visible tail. Publish the failed
                    # request's estimate against it, including tool schemas.
                    await self.update_context_snapshot(messages)
            if self._event_sink is not None:
                # A run_loop turn-abort is non-recoverable (the turn produced no
                # usable assistant output); mark it so live == persisted/replay.
                self._event_sink.emit(
                    ErrorRaised(message=detail, recoverable=False))
            # Persist the turn/API error as a display-only record. It is filtered
            # out of get_all_messages(), so it never re-enters the LLM context on
            # resume (unrecoverable), but history can replay that it happened.
            if self.session_log is not None:
                try:
                    self.session_log.record_error({
                        'message': detail,
                        'error_type': type(e).__name__,
                        'recoverable': False,
                        'round': self.runtime.round,
                    })
                    self.session_log.set_metadata_field('status', 'error')
                except Exception:
                    pass
            # TUI/WebUI already rendered ErrorRaised. The yaml `help` blurb
            # ("A commonly use config…") is for headless CLI, not a second
            # crash dump in an interactive session.
            if self._event_sink is None and hasattr(self.config, 'help'):
                logger.error(
                    f'[{self.tag}] Runtime error, please follow the instructions:\n\n {self.config.help}'
                )
            raise e
        finally:
            # CancelledError / GeneratorExit skip the Exception handler and
            # used to leave streamable_http owner tasks for the event-loop
            # shutdown to cancel — that is what dumps the MCP SDK traceback.
            self._release_skill_usage()
            if getattr(self, 'session_log', None) is not None:
                try:
                    self.session_log.recover_pending_context()
                except Exception:
                    logger.warning(
                        'Failed to recover pending context', exc_info=True)
            try:
                await self.cleanup_tools()
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                logger.debug('run_loop cleanup_tools failed', exc_info=True)

    async def run(
            self, messages: Union[List[Message], str], **kwargs
    ) -> Union[List[Message], AsyncGenerator[List[Message], Any]]:
        stream = kwargs.get('stream', False)
        with self.config_context():
            if stream:
                OmegaConf.update(
                    self.config, 'generation_config.stream', True, merge=True)

                async def stream_generator():
                    async for _chunk in self.run_loop(
                            messages=messages, **kwargs):
                        yield _chunk

                return stream_generator()
            else:
                res = None
                async for chunk in self.run_loop(messages=messages, **kwargs):
                    res = chunk
                return res
