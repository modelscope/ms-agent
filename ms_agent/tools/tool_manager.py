from __future__ import annotations

# Copyright (c) ModelScope Contributors. All rights reserved.
import asyncio
import importlib
import inspect
import json
import math
import os
import sys
import time
import uuid
from copy import copy
from types import TracebackType
from typing import Any, Awaitable, Callable, Dict, List, Optional

from ms_agent.llm.utils import Tool, ToolCall, ToolResult
from ms_agent.tools.agent_tool import AgentTool
from ms_agent.tools.arg_coercion import coerce_arguments
from ms_agent.tools.ask_user_tool import AskUserTool
from ms_agent.tools.base import SELF_MANAGED_TIMEOUT, ToolBase
from ms_agent.tools.code import CodeExecutionTool, LocalCodeExecutionTool
from ms_agent.tools.filesystem_tool import FileSystemTool
from ms_agent.tools.image_generator import ImageGenerator
from ms_agent.tools.image_reader_tool import ImageReaderTool

try:
    from ms_agent.tools.mcp_client import MCPClient
except ImportError:
    MCPClient = None
from ms_agent.tools.search.localsearch_tool import LocalSearchTool
from ms_agent.tools.search.sirchmunk_search import \
    effective_localsearch_settings
from ms_agent.tools.search.websearch_tool import WebSearchTool
from ms_agent.tools.todolist_tool import TodoListTool
from ms_agent.tools.video_generator import VideoGenerator
from ms_agent.utils import get_logger
from ms_agent.utils.constants import TOOL_PLUGIN_NAME

logger = get_logger()


def _must_propagate(exc: BaseException) -> bool:
    """Cancellation and unknown base exceptions still leave the tool call.

    An ExceptionGroup from a dead MCP transport is not one of those: it used
    to escape ``except Exception`` and end the turn as a generic failure.
    """
    if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit,
                        GeneratorExit)):
        return True
    if type(exc).__name__ in ('ExceptionGroup', 'BaseExceptionGroup'):
        members = getattr(exc, 'exceptions', None)
        if isinstance(members, tuple) and members:
            return all(_must_propagate(item) for item in members)
        return False
    return not isinstance(exc, Exception)


def _config_key(tool: ToolBase) -> Optional[str]:
    """The ``tools.<key>`` name /tools lists, when this object has one."""
    named = getattr(tool, 'SERVER_NAME', None)
    if isinstance(named, str) and named:
        return named
    return {
        'FileSystemTool': 'file_system',
        'CodeExecutionTool': 'code_executor',
        'LocalCodeExecutionTool': 'code_executor',
        'ImageReaderTool': 'image_reader',
        'ImageGenerator': 'image_generator',
        'VideoGenerator': 'video_generator',
        'LocalSearchTool': 'local_search',
    }.get(type(tool).__name__)


def _connect_failure_text(tool: ToolBase, exc: BaseException) -> str:
    """One line for /tools. Package installs stay on the search sentence."""
    if type(tool).__name__ == 'WebSearchTool':
        from ms_agent.config.search_settings import requires_key
        from ms_agent.tools.search.availability import notices_for_engines
        notice = notices_for_engines(
            getattr(tool, '_engine_types', ()) or (),
            getattr(tool, '_api_keys', {}) or {},
            requires_key,
        )
        if notice:
            return notice
    line = ' '.join(str(exc).split())
    if len(line) > 120:
        line = line[:119] + '…'
    return f'UNAVAILABLE: {line}'


MAX_TOOL_NAME_LEN = int(os.getenv('MAX_TOOL_NAME_LEN', 64))
# Default wait around each tool invocation (seconds). Override via config.tool_call_timeout or TOOL_CALL_TIMEOUT.
TOOL_CALL_TIMEOUT = int(os.getenv('TOOL_CALL_TIMEOUT', 120))
# Hard ceiling for a single tool call, including model-provided ``timeout`` in tool arguments.
TOOL_CALL_TIMEOUT_MAX = int(os.getenv('TOOL_CALL_TIMEOUT_MAX', 600))
MAX_CONCURRENT_TOOLS = int(os.getenv('MAX_CONCURRENT_TOOLS', 20))


def _truncate_tool_output(response: str, tool_ins: Any) -> str:
    """Bound one tool result, honouring what the tool declared about itself.

    The global cap exists so a runaway result cannot eat the context window.
    But cutting a payload in half and splicing a notice into the gap assumes
    prose: done to JSON it lands inside a string literal and the whole result
    stops parsing, so the model gets neither the data nor an error. Tools that
    bound themselves therefore opt out (or set their own budget) via
    ``ToolBase.max_output_chars``; everything else keeps the previous
    behaviour exactly.
    """
    budget = getattr(tool_ins, 'max_output_chars', None)
    if budget is None:
        budget = int(os.getenv('MAX_TOOL_OUTPUT_LEN', 20000))
    if budget == math.inf:  # self-managed: the tool guarantees its own bound
        return response
    budget = int(budget)
    if budget <= 0 or len(response) <= budget:
        return response

    keep = str(getattr(tool_ins, 'truncate_keep', 'both') or 'both')
    notice = (
        f'\n\n...[SYSTEM: Output truncated, {len(response)} chars total, '
        f'showing {{shown}}]...\n\n')
    if keep == 'head':
        return response[:budget] + notice.format(shown=f'first {budget} chars')
    if keep == 'tail':
        return notice.format(shown=f'last {budget} chars') + response[-budget:]
    half = budget // 2
    return (response[:half]
            + notice.format(shown=f'first and last {half} chars')
            + response[-half:])


def _tool_on(config, name: str) -> bool:
    """Whether a builtin tool should load: its ``tools.<name>`` key is present AND
    not explicitly disabled via ``tools.<name>.enabled: false``. Default
    ``enabled=True`` leaves configs without the flag unchanged, while letting a
    higher config layer turn a tool off (multi-level resolve)."""
    if not (hasattr(config, 'tools') and hasattr(config.tools, name)):
        return False
    tool_cfg = getattr(config.tools, name, None)
    return getattr(tool_cfg, 'enabled', True) is not False


def parse_timeout_from_tool_args(
        tool_args: Optional[Dict[str, Any]]) -> Optional[float]:
    """Read ``tools.arguments.timeout`` if present (even when omitted from JSON schema).

    Providers may still drop unknown keys before arguments reach the host; when the key
    is present, it is honored here for the asyncio wait around ``call_tool``.
    """
    if not isinstance(tool_args, dict) or 'timeout' not in tool_args:
        return None
    raw = tool_args['timeout']
    if raw is None or isinstance(raw, bool):
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        logger.warning('Ignoring invalid tools.arguments.timeout: %r', raw)
        return None
    if v != v:  # NaN
        return None
    return v


def effective_tool_wait_seconds(
    tool_args: Optional[Dict[str, Any]],
    *,
    default_sec: float,
    max_sec: float,
) -> float:
    """Per-call wait: ``min(max(requested, 1), max_sec)`` if ``timeout`` set, else clamped default."""
    cap = max(1.0, float(max_sec))
    base = min(max(float(default_sec), 1.0), cap)
    req = parse_timeout_from_tool_args(tool_args)
    if req is None:
        return base
    return min(max(req, 1.0), cap)


class ToolManager:
    """Interacting with Agent class, hold all tools
    """

    TOOL_SPLITER = '---'

    @staticmethod
    def _registered_tool_suffix(full_name: str, splitter: str) -> str:
        """Return segment after first *splitter* (tool ids may themselves contain *splitter*)."""
        if splitter not in full_name:
            return full_name
        return full_name.split(splitter, 1)[1]

    def __init__(
            self,
            config,
            mcp_config: Optional[Dict[str, Any]] = None,
            mcp_client: Optional[MCPClient] = None,
            permission_enforcer=None,
            safety_guard=None,
            permission_mode: str = 'auto',
            read_policy: str = 'loose',
            hook_runtime=None,
            permission_config=None,
            question_handler=None,
            mcp_callable_check: Optional[Callable[[str], bool]] = None,
            mcp_failure_handler: Optional[Callable[
                [str, str, str, Optional[str]], Awaitable[None]]] = None,
            mcp_unavailable_detail: Optional[Callable[[str], dict]] = None,
            mcp_success_handler: Optional[Callable[[str],
                                                   Awaitable[None]]] = None,
            **kwargs):
        self.config = config
        self.trust_remote_code = kwargs.get('trust_remote_code', False)
        self._permission_enforcer = permission_enforcer
        self._permission_config = permission_config
        self._safety_guard = safety_guard
        self._permission_mode = permission_mode
        self._read_policy = read_policy
        self._hook_runtime = hook_runtime
        self._question_handler = question_handler
        self.mcp_callable_check = mcp_callable_check
        self.mcp_failure_handler = mcp_failure_handler
        self.mcp_unavailable_detail = mcp_unavailable_detail
        self.mcp_success_handler = mcp_success_handler

        self.extra_tools: List[ToolBase] = []
        # config key -> one-line reason. /tools reads this. MCP servers are
        # not recorded here; /mcp list already shows those.
        self.connect_failures: Dict[str, str] = {}
        self.has_split_task_tool = False
        if hasattr(config, 'tools') and hasattr(config.tools,
                                                'image_generator'):
            self.extra_tools.append(ImageGenerator(config))
        if hasattr(config, 'tools') and hasattr(config.tools,
                                                'video_generator'):
            self.extra_tools.append(VideoGenerator(config))
        # image_reader is registered ONLY when an auxiliary vision model is
        # configured: without one the tool can do nothing, and an always-present
        # tool the model may call and always fail is worse than no tool at all.
        if _tool_on(config, 'image_reader'):
            from ms_agent.tools.image_reader_tool import auxiliary_config

            if auxiliary_config(config):
                self.extra_tools.append(ImageReaderTool(config))
            else:
                logger.info(
                    'tools.image_reader is enabled but '
                    'llm.vision.auxiliary.model is unset; not registering it')
        if _tool_on(config, 'file_system'):
            self.extra_tools.append(
                FileSystemTool(
                    config, trust_remote_code=self.trust_remote_code))
        if _tool_on(config, 'code_executor'):
            code_exec_cfg = getattr(config.tools, 'code_executor')
            implementation = getattr(code_exec_cfg, 'implementation',
                                     'sandbox')
            if isinstance(implementation,
                          str) and implementation.lower() == 'python_env':
                self.extra_tools.append(LocalCodeExecutionTool(config))
            elif isinstance(implementation,
                            str) and implementation.lower() == 'sandbox':
                self.extra_tools.append(CodeExecutionTool(config))
            else:
                logger.warning(
                    f'Unknown code execution implementation: {implementation},'
                    f'using sandbox instead.')
                self.extra_tools.append(CodeExecutionTool(config))
        if hasattr(config, 'tools') and hasattr(config.tools,
                                                'financial_data_fetcher'):
            from ms_agent.tools.findata.findata_fetcher import \
                FinancialDataFetcher
            self.extra_tools.append(FinancialDataFetcher(config))
        if hasattr(config,
                   'tools') and (getattr(config.tools, 'agent_tools', None)
                                 or hasattr(config.tools, 'split_task')):
            agent_tool = AgentTool(
                config, trust_remote_code=self.trust_remote_code)
            if agent_tool.enabled:
                self.extra_tools.append(agent_tool)
        if _tool_on(config, 'todo_list'):
            self.extra_tools.append(TodoListTool(config))
        # Registered only when a front-end can actually put the question to
        # someone. Withholding the tool is stronger than exposing it and
        # failing the call: a tool the model cannot see costs no round trip to
        # discover, and an agent with no way to ask has to decide — which is
        # what a headless run wants anyway.
        if _tool_on(config, 'ask_user') and getattr(
                question_handler, 'supports_questions', False):
            self.extra_tools.append(
                AskUserTool(config, question_handler=question_handler))
        if _tool_on(config, 'web_search'):
            self.extra_tools.append(WebSearchTool(config))
        if hasattr(config, 'tools') and hasattr(config.tools, 'cron'):
            cron_cfg = getattr(config.tools, 'cron', None)
            if not getattr(cron_cfg, 'mcp', False):
                from ms_agent.tools.cron_tool import CronTool
                self.extra_tools.append(CronTool(config))
        if effective_localsearch_settings(config) is not None:
            self.extra_tools.append(LocalSearchTool(config))
        if _tool_on(config, 'task_control'):
            from ms_agent.tools.task_control_tool import TaskControlTool
            self.extra_tools.append(TaskControlTool(config))
        try:
            from ms_agent.tools.acp_agent_tool import ACPAgentTool
            acp_tool = ACPAgentTool.from_config(config)
            if acp_tool is not None:
                self.extra_tools.append(acp_tool)
        except ImportError:
            pass
        try:
            from ms_agent.tools.a2a_agent_tool import A2AAgentTool
            a2a_tool = A2AAgentTool.from_config(config)
            if a2a_tool is not None:
                self.extra_tools.append(a2a_tool)
        except ImportError:
            pass
        self.tool_call_timeout = float(
            getattr(config, 'tool_call_timeout', TOOL_CALL_TIMEOUT))
        self.tool_call_timeout_max = float(
            getattr(config, 'tool_call_timeout_max', TOOL_CALL_TIMEOUT_MAX))
        local_dir = self.config.local_dir if hasattr(self.config,
                                                     'local_dir') else None
        if hasattr(config, 'tools') and hasattr(config.tools,
                                                TOOL_PLUGIN_NAME):
            plugins = getattr(config.tools, TOOL_PLUGIN_NAME)
            for plugin in plugins:
                subdir = os.path.dirname(plugin)
                _plugin = os.path.basename(plugin)
                assert local_dir is not None, 'Using external py files, but local_dir cannot be found.'
                if subdir:
                    subdir = os.path.join(local_dir, str(subdir))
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
                if _plugin.endswith('.py'):
                    _plugin = _plugin[:-3]
                plugin_file = importlib.import_module(_plugin)
                module_classes = {
                    name: cls
                    for name, cls in inspect.getmembers(
                        plugin_file, inspect.isclass)
                }
                for name, cls in module_classes.items():
                    # Find cls which base class is `ToolBase`
                    if issubclass(cls, ToolBase) and cls.__module__ == _plugin:
                        self.register_tool(cls(self.config))
        # Used temporarily during async initialization; the actual client is managed in self.servers
        self.mcp_client = mcp_client
        self.mcp_config = mcp_config
        self.servers = None
        self._managed_client = mcp_client is None

        # Initialize concurrency limiter (will be set in connect)
        self._concurrent_limiter = None
        self._init_lock = None
        self._sync_lock = asyncio.Lock()

        self._tool_index = {}
        self._mcp_index_keys: set[str] = set()
        self._skip_mcp_reindex = False

        # Used temporarily during async initialization; the actual client is managed in self.servers
        self.mcp_client = mcp_client
        self.mcp_config = mcp_config
        self.servers = None
        self._managed_client = mcp_client is None

        # Initialize concurrency limiter (will be set in connect)
        self._concurrent_limiter = None
        self._init_lock = None
        self._sync_lock = asyncio.Lock()

    def ensure_plugin_agent_tools(self, registry) -> None:
        """Attach plugin-defined subagents to AgentTool before connect()."""
        if registry is None or not registry.has_agents():
            return
        agent_tool = None
        for tool in self.extra_tools:
            if isinstance(tool, AgentTool):
                agent_tool = tool
                break
        if agent_tool is None:
            agent_tool = AgentTool(
                self.config, trust_remote_code=self.trust_remote_code)
            self.extra_tools.append(agent_tool)
        agent_tool.sync_plugin_agents(registry)

    def register_tool(self, tool: ToolBase):
        self.extra_tools.append(tool)

    async def connect(self):
        if self.mcp_client is not None:
            self.servers = self.mcp_client
            has_add = hasattr(self.servers, 'add_mcp_config')
            is_mcp = MCPClient is not None and isinstance(
                self.mcp_client, MCPClient)
            if (isinstance(self.mcp_config, dict)
                    and self.mcp_config.get('mcpServers')
                    and (is_mcp or has_add)):
                await self.servers.add_mcp_config(self.mcp_config)
                if hasattr(self.servers, 'mcp_config'):
                    self.mcp_config = self.servers.mcp_config
        elif MCPClient is not None:
            self.servers = MCPClient(self.mcp_config, self.config)
            await self.servers.connect(failure_policy='skip')
        elif (isinstance(self.mcp_config, dict)
              and self.mcp_config.get('mcpServers')):
            logger.warning_once(
                'mcp package not installed; MCP tools disabled for this run')
        self.connect_failures = {}
        for tool in self.extra_tools:
            try:
                await tool.connect()
            except Exception as e:
                logger.warning(
                    f'Tool {getattr(tool, "name", type(tool).__name__)} '
                    f'failed to connect: {e}; disabling.')
                key = _config_key(tool)
                if key:
                    self.connect_failures[key] = _connect_failure_text(tool, e)

        # reindex_tool() self-gates its MCP portion on _skip_mcp_reindex, so it
        # is always safe to call here: extra tools get indexed in every path,
        # while MCP indexing is left to the runtime when it owns it.
        await self.reindex_tool()

        # Initialize concurrency limiter
        self._concurrent_limiter = asyncio.Semaphore(MAX_CONCURRENT_TOOLS)
        logger.info(f'Tool concurrency limit set to {MAX_CONCURRENT_TOOLS}')

    async def cleanup(self):
        if self._managed_client and self.servers:
            try:
                await self.servers.cleanup()
            except (asyncio.CancelledError, Exception):  # noqa
                pass
        self.servers = None
        for tool in self.extra_tools:
            try:
                await tool.cleanup()
            except (asyncio.CancelledError, Exception):  # noqa
                pass

    def _clear_mcp_index_entries(self) -> None:
        for key in self._mcp_index_keys:
            self._tool_index.pop(key, None)
        self._mcp_index_keys.clear()

    async def _report_mcp_failure(
        self,
        server_name: str,
        phase: str,
        message: str,
        *,
        tool_name: str | None = None,
        exc: BaseException | None = None,
    ) -> None:
        if self.mcp_failure_handler is None:
            return
        from ms_agent.mcp.runtime import (classify_failure_message,
                                          is_connection_error)
        if exc is not None:
            if not is_connection_error(exc):
                return
        elif classify_failure_message(message) == 'none':
            return
        await self.mcp_failure_handler(
            server_name,
            phase,
            message,
            tool_name=tool_name,
            exc=exc,
        )

    def _build_index_key(self, server_name: str, tool_name: str) -> str:
        """Compose the registry key ``<server>---<tool>``.

        The *server* segment is truncated (the tool segment is preserved) so the
        whole key fits within ``MAX_TOOL_NAME_LEN``.
        """
        max_server_len = MAX_TOOL_NAME_LEN - len(tool_name) - len(
            self.TOOL_SPLITER)
        if len(server_name) > max_server_len:
            server_name = server_name[:max(0, max_server_len)]
        return f'{server_name}{self.TOOL_SPLITER}{tool_name}'

    def _resolve_tool_name(self, tool_name: str) -> tuple:
        """Map what the model asked for onto a registered tool.

        Some models reach for the server segment alone — ``code_executor``
        instead of ``code_executor---shell_executor`` — or for the tool
        segment alone — ``skills_list`` instead of ``skills---skills_list``.
        When that shorthand picks out exactly one registered name, the call
        proceeds and the result carries a note. A fuzzy neighbour is not
        renamed.

        Returns ``(resolved_name, note)``; ``resolved_name`` is ``None`` when
        nothing matched.
        """
        if tool_name in self._tool_index:
            return tool_name, ''
        splitter = self.TOOL_SPLITER
        prefix = f'{tool_name}{splitter}'
        matches = [key for key in self._tool_index if key.startswith(prefix)]
        if len(matches) == 1:
            return matches[0], self._resolved_note(tool_name, matches[0])
        # A unique prefix is the only shorthand that may have several tools
        # under one server. A written name that is exactly one registered
        # suffix (``skills_list`` → ``skills---skills_list``) is the same
        # kind of correction. Anything else, including a fuzzy neighbour,
        # stays an error.
        if not matches:
            # Same segment call_tool receives: everything after the first
            # separator. A tool id may itself contain ``---``.
            suffix_matches = [
                key for key in self._tool_index if splitter in key
                and self._registered_tool_suffix(key, splitter) == tool_name
            ]
            if len(suffix_matches) == 1:
                return suffix_matches[0], self._resolved_note(
                    tool_name, suffix_matches[0])
        return None, ''

    @staticmethod
    def _resolved_note(asked: str, resolved: str) -> str:
        return (f'Note: "{asked}" was resolved to "{resolved}". '
                'Use the exact tool name in subsequent calls.')

    def _unknown_tool_message(self, tool_name: str) -> str:
        """Say what to call instead, rather than how the lookup failed."""
        import difflib

        available = sorted(self._tool_index)
        close = difflib.get_close_matches(
            tool_name, available, n=3, cutoff=0.4)
        if not close:
            prefix = f'{tool_name}{self.TOOL_SPLITER}'
            close = [k for k in available if k.startswith(prefix)][:3]
        detail = (f' Closest matches: {", ".join(close)}.' if close else
                  f' Available tools: {", ".join(available[:20])}'
                  f'{" …" if len(available) > 20 else ""}.')
        return (f'Tool "{tool_name}" is not available.{detail} '
                'Use the exact tool name from the tool list.')

    def _extend_mcp_tool_index(
        self,
        tool_ins: ToolBase,
        server_name: str,
        tool_list: List[Tool],
    ) -> None:
        for tool in tool_list:
            key = self._build_index_key(server_name, tool['tool_name'])
            existing = self._tool_index.get(key)
            if existing is not None:
                # Re-adding the *same* server is expected and idempotent (both
                # sync_mcp_tools and reindex_tool feed this method). A genuine
                # collision — a *different* server truncated to the same key —
                # is the real problem the old assert used to surface, so keep it
                # visible with a warning rather than silently dropping a tool.
                if existing[1] != server_name:
                    logger.warning(
                        'MCP tool key collision on %r: keeping server %r, '
                        'ignoring %r (server names truncated to fit '
                        'MAX_TOOL_NAME_LEN=%d)', key, existing[1], server_name,
                        MAX_TOOL_NAME_LEN)
                continue
            indexed = copy(tool)
            indexed['tool_name'] = key
            self._tool_index[key] = (tool_ins, server_name, indexed)
            self._mcp_index_keys.add(key)

    async def sync_mcp_tools(
        self,
        *,
        visible_servers: set[str],
        indexable_servers: set[str],
        callable_servers: set[str],
        cached_tools_by_server: dict[str, list[dict]] | None = None,
    ) -> list[tuple[str, BaseException]]:
        """Rebuild MCP entries in ``_tool_index`` (called by MCPRuntime).

        Returns transport failures from per-server ``list_tools`` calls.
        """
        del visible_servers, callable_servers, cached_tools_by_server
        failures: list[tuple[str, BaseException]] = []
        async with self._sync_lock:
            self._clear_mcp_index_entries()
            if self.servers is None:
                return failures
            for server_name in indexable_servers:
                try:
                    if hasattr(self.servers, 'get_tools_for_server'):
                        tool_list = await self.servers.get_tools_for_server(
                            server_name)
                    else:
                        live_mcps = await self.servers.get_tools()
                        tool_list = live_mcps.get(server_name, [])
                except Exception as exc:
                    logger.warning(
                        'Failed to list tools for MCP server %s: %s',
                        server_name,
                        exc,
                    )
                    failures.append((server_name, exc))
                    continue
                if tool_list:
                    self._extend_mcp_tool_index(self.servers, server_name,
                                                tool_list)
        return failures

    async def index_extra_tool(self, tool_ins: ToolBase) -> None:
        """Index a single already-registered extra tool into the live registry.

        Unlike :meth:`reindex_tool` this never re-lists MCP servers, so it is
        safe to call after startup — e.g. when ``load_memory`` registers the
        unified-memory tool or ``prepare_skills`` registers the skill toolset —
        without duplicating or resurfacing MCP entries owned by the runtime.
        """
        tools = await tool_ins.get_tools()
        for server_name, tool_list in tools.items():
            for tool in tool_list:
                key = self._build_index_key(server_name, tool['tool_name'])
                existing = self._tool_index.get(key)
                if existing is not None:
                    if existing[
                            0] is not tool_ins or existing[1] != server_name:
                        logger.warning(
                            'Tool name collision on %r: keeping owner from %r, '
                            'ignoring new from %r', key, existing[1],
                            server_name)
                    continue
                indexed = copy(tool)
                indexed['tool_name'] = key
                self._tool_index[key] = (tool_ins, server_name, indexed)

    async def reindex_tool(self):
        # MCP indexing is owned by the MCP runtime (via sync_mcp_tools) whenever
        # _skip_mcp_reindex is set; re-listing servers here would duplicate that
        # work and could resurface tools for servers the runtime deliberately
        # excluded (disabled/degraded). Extra tools are always (re)indexed.
        if self.servers is not None and not self._skip_mcp_reindex:
            mcps = await self.servers.get_tools()
            for server_name, tool_list in mcps.items():
                self._extend_mcp_tool_index(self.servers, server_name,
                                            tool_list)
        for extra_tool in self.extra_tools:
            await self.index_extra_tool(extra_tool)

    async def get_tools(self):
        # Return tools in deterministic order to improve prompt/prefix cache hit rate
        # across process restarts and across different MCP tool listing orders.
        tools = [value[2] for value in self._tool_index.values()]
        return sorted(tools, key=lambda t: (t.get('tool_name', ''), ))

    async def single_call_tool(self, tool_info: ToolCall):
        if self._concurrent_limiter is None:
            if self._init_lock is None:
                self._init_lock = asyncio.Lock()
            async with self._init_lock:
                if self._concurrent_limiter is None:
                    self._concurrent_limiter = asyncio.Semaphore(
                        MAX_CONCURRENT_TOOLS)

        async with self._concurrent_limiter:
            brief_info = json.dumps(tool_info, ensure_ascii=False)
            if len(brief_info) > 1024:
                brief_info = brief_info[:1024] + '...'
            wait_sec = self.tool_call_timeout
            tool_ins = None
            server_name = ''
            try:
                tool_name = tool_info['tool_name']
                tool_args = tool_info['arguments']
                while isinstance(tool_args, str):
                    try:
                        tool_args = json.loads(tool_args)
                    except Exception:  # noqa
                        return f'The input {tool_args} is not a valid JSON, fix your arguments and try again'
                resolved_name, resolution_note = self._resolve_tool_name(
                    tool_name)
                if resolved_name is None:
                    return {
                        'result': self._unknown_tool_message(tool_name),
                        'is_error': True,
                    }
                tool_name = resolved_name
                tool_info['tool_name'] = tool_name
                index_snapshot = self._tool_index[tool_name]
                tool_ins, server_name, tool_spec = index_snapshot

                # Reconcile the model's JSON with the tool's declared schema
                # before anyone validates it. The schema is right here in the
                # index; leaving a quoted number quoted just moves the failure
                # to the tool, which reports it in terms of its own validator.
                if isinstance(tool_args, dict):
                    coerced = coerce_arguments(tool_args,
                                               (tool_spec
                                                or {}).get('parameters'))
                    if coerced is not tool_args:
                        tool_args = coerced
                        tool_info['arguments'] = tool_args

                # --- MCP availability (before SafetyGuard / PreToolUse) ---
                if (tool_ins is self.servers
                        and self.mcp_callable_check is not None
                        and not self.mcp_callable_check(server_name)):
                    detail = (
                        self.mcp_unavailable_detail(server_name)
                        if self.mcp_unavailable_detail is not None else {
                            'success': False,
                            'error': 'mcp_unavailable',
                            'server_name': server_name,
                            'message':
                            f'MCP server {server_name} is not callable',
                        })
                    return json.dumps(detail, ensure_ascii=False)

                # --- Permission checks ---
                args_dict = dict(tool_args) if isinstance(tool_args,
                                                          dict) else {}
                safety_force_decision = None
                if self._safety_guard is not None:
                    from ms_agent.permission.ask_resolver import resolve_ask
                    safety_decision = self._safety_guard.check(
                        tool_name, args_dict)
                    if safety_decision.action == 'deny':
                        return {
                            'result':
                            f'Blocked by safety policy: {safety_decision.reason}',
                            'is_error': True
                        }
                    if safety_decision.action == 'ask':
                        resolved = resolve_ask(safety_decision,
                                               self._permission_mode,
                                               self._read_policy)
                        if resolved.action == 'deny':
                            return {
                                'result':
                                f'Blocked by safety policy: {resolved.reason}',
                                'is_error': True
                            }
                        if resolved.action == 'ask':
                            if self._permission_enforcer is None:
                                return {
                                    'result':
                                    f'Blocked by safety policy (requires confirmation): {resolved.reason}',
                                    'is_error': True
                                }
                            # ask mode: force the enforcer to confirm with
                            # the user; whitelist/memory must not bypass a safety
                            # ask (REVIEW P1-2) — except for the categories a
                            # user can reasonably settle once for a project,
                            # where an ask that ignores their answer is just an
                            # ask they learn to click through.
                            from ms_agent.permission.ask_resolver import \
                                REMEMBERABLE_ASK_CATEGORIES
                            from ms_agent.permission.enforcer import \
                                PermissionDecision
                            safety_force_decision = PermissionDecision(
                                action='ask',
                                reason=resolved.reason,
                                rememberable=(resolved.category
                                              in REMEMBERABLE_ASK_CATEGORIES))

                # --- PreToolUse hooks ---
                hook_result = None
                pre_attachments: list = []
                if self._hook_runtime is not None and not self._hook_runtime.is_empty:
                    from ms_agent.utils.workspace_context import \
                        resolve_workspace_root
                    project_path = str(resolve_workspace_root(self.config))
                    hook_result, pre_attachments = await self._hook_runtime.run_pre_tool_use(
                        tool_name=tool_name,
                        tool_args=args_dict,
                        project_path=project_path,
                    )
                    if hook_result.updated_args is not None:
                        tool_args = hook_result.updated_args
                        args_dict = dict(hook_result.updated_args)
                        tool_info['arguments'] = tool_args

                from ms_agent.hooks.permission_resolve import \
                    resolve_hook_permission_decision

                perm_out = await resolve_hook_permission_decision(
                    hook_result=hook_result,
                    tool_name=tool_name,
                    tool_args=args_dict,
                    permission_enforcer=self._permission_enforcer,
                    permission_config=self._permission_config,
                    hook_runtime=self._hook_runtime,
                    force_decision=safety_force_decision,
                    # Thread the tool_call id so the handler can correlate its
                    # decision to the exact call (parallel calls in one round).
                    call_id=str(tool_info.get('id') or ''),
                )
                if isinstance(perm_out, str):
                    return perm_out
                if perm_out.action == 'deny':
                    return {
                        'result': f'Tool call denied: {perm_out.reason}',
                        'is_error': True
                    }
                if perm_out.updated_args is not None:
                    tool_args = perm_out.updated_args
                    tool_info['arguments'] = tool_args

                raw_args = dict(tool_args) if isinstance(tool_args,
                                                         dict) else {}
                wait_sec = effective_tool_wait_seconds(
                    raw_args,
                    default_sec=self.tool_call_timeout,
                    max_sec=self.tool_call_timeout_max,
                )
                call_args = tool_args
                if isinstance(tool_ins, AgentTool):
                    call_args = dict(tool_args or {})
                    call_id = tool_info.get('id') or str(uuid.uuid4())
                    call_args['__call_id'] = call_id
                elif isinstance(tool_ins, AskUserTool):
                    # The ask carries its gating call_id so a front-end can
                    # render the question on the SAME card as the tool call it
                    # belongs to (and pair the answer back to it on replay).
                    call_args = dict(tool_args or {})
                    call_args['__call_id'] = tool_info.get('id') or str(
                        uuid.uuid4())
                elif isinstance(tool_ins,
                                LocalCodeExecutionTool) and tool_name.endswith(
                                    f'{self.TOOL_SPLITER}shell_executor'):
                    call_args = dict(tool_args or {})
                    call_args['__call_id'] = tool_info.get('id') or str(
                        uuid.uuid4())
                    # Align subprocess wait with the host wait (after cap) so inner
                    # ``communicate`` does not expire before the outer ``wait_for``.
                    call_args['timeout'] = int(math.ceil(wait_sec))
                if getattr(tool_ins, 'call_timeout',
                           None) == SELF_MANAGED_TIMEOUT:
                    # A tool that waits for a PERSON is not computing, so the
                    # generic budget does not apply to it: at the default it
                    # would kill a question while the user is still reading it
                    # and report a timeout to the model. The tool (through its
                    # handler) owns the deadline. See ToolBase.call_timeout.
                    response = await tool_ins.call_tool(
                        server_name,
                        tool_name=self._registered_tool_suffix(
                            tool_name, self.TOOL_SPLITER),
                        tool_args=call_args)
                else:
                    response = await asyncio.wait_for(
                        tool_ins.call_tool(
                            server_name,
                            tool_name=self._registered_tool_suffix(
                                tool_name, self.TOOL_SPLITER),
                            tool_args=call_args),
                        timeout=wait_sec)

                # Truncate excessively long tool outputs to prevent context
                # window explosion — unless the tool declared its own budget or
                # said it bounds itself (see ToolBase.max_output_chars).
                if isinstance(response, str):
                    response = _truncate_tool_output(response, tool_ins)
                elif (isinstance(response, dict)
                      and 'structuredContent' in response):
                    response = dict(response)
                    response['result'] = _truncate_tool_output(
                        ToolResult.from_raw(response).text, tool_ins)

                if (self.mcp_success_handler is not None
                        and tool_ins is self.servers):
                    await self.mcp_success_handler(server_name)

                if resolution_note:
                    # Carried on the successful result so the correction lands
                    # while the model is looking at what it just did, instead
                    # of costing it a failed round to discover.
                    if isinstance(response, dict):
                        response = dict(response)
                        response['result'] = (
                            f'{resolution_note}\n{response.get("result", "")}')
                    else:
                        response = f'{resolution_note}\n{response}'

                # --- PostToolUse hooks ---
                hook_attachments = list(pre_attachments)
                if self._hook_runtime is not None and not self._hook_runtime.is_empty:
                    response_text = (
                        response if isinstance(response, str) else
                        str(response.get('result', response)) if isinstance(
                            response, dict) else str(response))
                    _, post_attachments = await self._hook_runtime.run_post_tool_use(
                        tool_name=tool_name,
                        tool_args=args_dict,
                        tool_result=response_text,
                        tool_call_id=tool_info.get('id'),
                    )
                    hook_attachments.extend(post_attachments)
                    if hook_attachments:
                        if isinstance(response, dict):
                            response = dict(response)
                            response['hook_attachments'] = hook_attachments
                        else:
                            response = {
                                'result': response,
                                'hook_attachments': hook_attachments,
                            }
                return response
            except asyncio.TimeoutError:
                import traceback
                logger.warning(traceback.format_exc())
                tn = tool_info.get('tool_name', '(unknown)')
                timeout_msg = (
                    f'Tool call timed out after {wait_sec:.0f}s (tool: {tn}). '
                    f'Default limit is {self.tool_call_timeout:.0f}s; '
                    f'set numeric field "timeout" in the tool arguments to wait longer '
                    f'(seconds, maximum {self.tool_call_timeout_max:.0f}s). '
                    f'Original call (truncated): {brief_info}')
                if tool_ins is not None and tool_ins is self.servers:
                    await self._report_mcp_failure(
                        server_name,
                        'call_tool',
                        timeout_msg,
                        tool_name=self._registered_tool_suffix(
                            tool_info.get('tool_name', ''), self.TOOL_SPLITER),
                        exc=asyncio.TimeoutError(timeout_msg),
                    )
                # Keep the structured {result, is_error} shape the tool-result
                # parser (llm/utils.py) and the webui error marking rely on, while
                # folding in upstream #917's recovery guidance as result text.
                return {
                    'result':
                    (f'{timeout_msg}\n'
                     'Recovery: (1) add a "timeout" field with a larger value in '
                     f'seconds (max {self.tool_call_timeout_max:.0f}s), (2) break '
                     'the task into smaller steps, or (3) simplify the command/input.'
                     ),
                    'is_error':
                    True,
                }
            except BaseException as e:
                if _must_propagate(e):
                    raise
                import traceback
                tb_str = traceback.format_exc()
                logger.warning(tb_str)
                exc_type_name = type(e).__name__
                exc_msg = str(e) or '(no error message)'
                tn = tool_info.get('tool_name', '(unknown)')
                tb_lines = tb_str.strip().splitlines()
                tb_tail = '\n'.join(
                    tb_lines[-6:]) if len(tb_lines) > 6 else '\n'.join(
                        tb_lines)
                if tool_ins is not None and tool_ins is self.servers:
                    await self._report_mcp_failure(
                        server_name,
                        'call_tool',
                        str(e),
                        tool_name=self._registered_tool_suffix(
                            tool_info.get('tool_name', ''), self.TOOL_SPLITER),
                        exc=e,
                    )
                # Keep our structured {result, is_error} shape; carry upstream
                # #917's richer diagnostics (type, message, call info, traceback
                # tail, recovery hint) inside the result text the model reads.
                return {
                    'result':
                    (f'Tool "{tn}" raised {exc_type_name}: {exc_msg}\n'
                     f'Call (truncated): {brief_info}\n'
                     f'Traceback (tail):\n{tb_tail}\n'
                     'Recovery: review the error and traceback above, check your '
                     'input parameters, verify prerequisites (files, dependencies, '
                     'running services), and retry with corrected arguments or a '
                     'different approach.'),
                    'is_error':
                    True,
                }

    async def parallel_call_tool(
        self,
        tool_list: List[ToolCall],
        on_result: Optional[Callable[[int, ToolCall, Any, float],
                                     None]] = None,
    ):
        """Run a round's tool calls concurrently, in call order in the result.

        ``on_result(index, tool_call, result, duration_s)`` — when given — fires
        the moment THAT call returns, rather than after the whole batch. The
        distinction matters as soon as one call can block for a long time: under
        interactive permissions a call suspended on a human's approval used to
        hold back every sibling's completion, so calls that were already done
        (or needed no approval at all) still looked like they were running until
        the human answered. It runs on the event loop between tool calls, so
        keep it cheap and non-throwing — an exception propagates out of the
        gather and fails the round.
        """

        async def _call(index: int, tool: ToolCall):
            started = time.monotonic()
            result = await self.single_call_tool(tool)
            if on_result is not None:
                on_result(index, tool, result, time.monotonic() - started)
            return result

        tasks = [_call(i, tool) for i, tool in enumerate(tool_list)]
        result = await asyncio.gather(*tasks)
        return result

    async def __aenter__(self) -> 'ToolManager':

        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        pass
