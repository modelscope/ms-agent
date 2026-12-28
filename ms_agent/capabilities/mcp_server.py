from __future__ import annotations

# Copyright (c) ModelScope Contributors. All rights reserved.
import argparse
import json
import logging
import os
import sys
from dotenv import find_dotenv, load_dotenv

from ms_agent.capabilities import create_registry

logger = logging.getLogger(__name__)


_stdout_protected = False


def _protect_stdout() -> None:
    """Redirect the Python-level ``sys.stdout`` to stderr, once.

    FastMCP's stdio transport captures ``sys.stdout.buffer`` when the server
    starts (see ``mcp.server.stdio.stdio_server``) and writes every JSONRPC
    frame to that captured wrapper.  Re-binding the ``sys.stdout`` *object*
    afterwards therefore does not affect the protocol channel, but it does
    reroute stray ``print()`` / ``sys.stdout.write()`` from library code (LLM
    streaming, third-party tools, ...) to stderr so they can never corrupt the
    JSONRPC stream.

    This is intentionally a one-way, idempotent switch.  It is applied lazily
    on the first tool invocation -- strictly *after* the transport has captured
    the original stdout -- and never restored.  Because nothing ever hands the
    real stdout back, there is no window in which a concurrent background task
    can restore it while other code is printing, which eliminates the
    interleaving hazard of per-call save/restore pairs.
    """
    global _stdout_protected
    if not _stdout_protected:
        sys.stdout = sys.stderr
        _stdout_protected = True


def _is_exposed_over_mcp(cap) -> bool:
    """Whether *cap* is registered as an individual MCP tool.

    Parent component descriptors -- those that declare ``sub_capabilities`` but
    are not themselves a ``project`` and have no ``parent`` -- are *not* exposed
    directly; their children are registered individually instead.  This is why
    the registry can hold N descriptors while the MCP server advertises N-1
    tools.
    """
    if cap.granularity == 'project' and cap.sub_capabilities:
        return True
    if cap.sub_capabilities and not cap.parent:
        return False
    return True


def _load_env(env_file: str | None = None) -> None:
    """Load environment variables from ``.env`` files.

    *Existing* environment variables are **not** overwritten (``override=False``),
    so values set via the MCP client's ``env`` block or ``export`` always win.

    When no explicit ``env_file`` is given, **two** sources are loaded (both
    with ``override=False``, so the first one to set a key wins):

    1. ``find_dotenv(usecwd=True)`` — walk up from the current working directory.
    2. ``.env`` in the ms-agent package root (three levels up from this file).

    Loading both is necessary because the host agent (Hermes, OpenClaw, etc.)
    may set the CWD to its own project directory, where a *different* ``.env``
    exists that does not contain ms-agent-specific keys like
    ``MODELSCOPE_API_KEY``.
    """
    loaded_any = False

    if env_file:
        if not os.path.isfile(env_file):
            logger.warning('--env-file %s does not exist, skipping', env_file)
        else:
            load_dotenv(env_file, override=False)
            logger.debug('Loaded env from %s', env_file)
            loaded_any = True
    else:
        cwd_dotenv = find_dotenv(usecwd=True)
        if cwd_dotenv:
            load_dotenv(cwd_dotenv, override=False)
            logger.debug('Loaded env from %s', cwd_dotenv)
            loaded_any = True

    package_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    pkg_dotenv = os.path.join(package_root, '.env')
    if os.path.isfile(pkg_dotenv):
        load_dotenv(pkg_dotenv, override=False)
        logger.debug('Loaded env from package root %s', pkg_dotenv)
        loaded_any = True

    if not loaded_any:
        logger.debug('No .env file found')


def _print_check() -> None:
    """Quick health check: print available capabilities and exit.

    Reports both the number of *registered* descriptors and the number
    *exposed* over MCP.  These differ (currently 31 vs 30) because parent
    component descriptors such as ``lsp_code_server`` are registered but not
    advertised as their own MCP tool -- see :func:`_is_exposed_over_mcp`.
    """
    registry = create_registry()
    caps = registry.list_all()
    exposed = [c for c in caps if _is_exposed_over_mcp(c)]
    info = {
        'status':
        'ok',
        'registered_total':
        len(caps),
        'mcp_exposed_total':
        len(exposed),
        'capabilities': [{
            'name': c.name,
            'granularity': c.granularity,
            'summary': c.summary,
            'mcp_exposed': _is_exposed_over_mcp(c),
        } for c in caps],
    }
    print(json.dumps(info, indent=2))


def main() -> None:
    """MCP Server adapter for the ms-agent Capability Gateway.

    Exposes registered capabilities over the Model Context Protocol so that any
    MCP-compatible client (nanobot, CoPaw, Cursor, Claude Desktop, ...) can
    discover and invoke ms-agent tools.

    Environment & API Keys
    ----------------------
    On startup the server loads environment variables from a ``.env`` file so that
    API keys (``OPENAI_API_KEY``, ``EXA_API_KEY``, ``SERPAPI_API_KEY``, etc.) are
    available to all capabilities and their subprocesses.  The lookup order is:

    1. Variables already set in the process environment (e.g. via the MCP
    client's ``env`` config block) — **highest priority**.
    2. An explicit ``--env-file /path/to/.env`` argument.
    3. Auto-discovered ``.env`` by walking up from the current directory.

    Usage
    -----
    Start as a stdio MCP server (the most common transport for local tools)::

        python -m ms_agent.capabilities.mcp_server

    With a specific env file::

        python -m ms_agent.capabilities.mcp_server --env-file /path/to/project/.env

    Or with a custom workspace directory::

        MS_AGENT_OUTPUT_DIR=/path/to/workspace python -m ms_agent.capabilities.mcp_server

    Configure in nanobot ``config.json``::

        {
            "tools": {
                "mcpServers": {
                    "ms-agent": {
                        "command": "python3",
                        "args": ["-m", "ms_agent.capabilities.mcp_server"],
                        "env": {"PYTHONPATH": "/path/to/ms-agent"}
                    }
                }
            }
        }

    Configure in OpenClaw ``openclaw.json``::

        {
            "mcp": {
                "servers": {
                    "ms-agent": {
                        "command": "/absolute/path/to/python",
                        "args": ["-m", "ms_agent.capabilities.mcp_server"],
                        "env": {"PYTHONPATH": "/path/to/ms-agent"}
                    }
                }
            }
        }

    Configure in Hermes Agent ``config.yaml``::

        mcp_servers:
          ms-agent:
            command: "python3"
            args: ["-m", "ms_agent.capabilities.mcp_server"]
            env:
              PYTHONPATH: "/path/to/ms-agent"

    Configure in CoPaw / Cursor / Claude Desktop MCP settings::

        {
            "transport": "stdio",
            "command": "python3",
            "args": ["-m", "ms_agent.capabilities.mcp_server"]
        }
    """

    parser = argparse.ArgumentParser(
        description='ms-agent MCP Capability Server', )
    parser.add_argument(
        '--check',
        action='store_true',
        help='Print available capabilities as JSON and exit',
    )
    parser.add_argument(
        '--transport',
        choices=['stdio', 'streamable-http'],
        default='stdio',
        help='MCP transport to use (default: stdio)',
    )
    parser.add_argument(
        '--port',
        type=int,
        default=8765,
        help='Port for streamable-http transport (default: 8765)',
    )
    parser.add_argument(
        '--env-file',
        default=None,
        help='Path to .env file (auto-discovered if omitted)',
    )
    args = parser.parse_args()

    _load_env(args.env_file)

    if args.check:
        _print_check()
        return

    try:
        import mcp.server
    except ModuleNotFoundError as exc:
        if exc.name != 'mcp':
            raise
        print(
            'ERROR: The "mcp" package is required.  Install it with:\n'
            "  pip install 'mcp>=1.12.4,<3'\n",
            file=sys.stderr,
        )
        sys.exit(1)

    registry = create_registry()
    workspace = os.environ.get('MS_AGENT_OUTPUT_DIR', os.getcwd())

    name = 'ms-agent-capabilities'
    instructions = ('ms-agent Capability Gateway. Provides deep research, '
                    'LSP code validation, and advanced file-editing tools.')
    # MCP 2 moved HTTP settings from FastMCP's constructor to run().
    run_options = {}
    if hasattr(mcp.server, 'MCPServer'):
        server = mcp.server.MCPServer(name, instructions=instructions)
        if args.transport == 'streamable-http':
            run_options['port'] = args.port
    else:
        from mcp.server.fastmcp import FastMCP
        server = FastMCP(name, instructions=instructions, port=args.port)

    for cap in registry.list_all():
        # Parent component descriptors are skipped; their children are
        # registered individually.  See :func:`_is_exposed_over_mcp`.
        if _is_exposed_over_mcp(cap):
            _register_cap(
                server, registry, cap, workspace,
                protect_stdout=args.transport == 'stdio')

    server.run(transport=args.transport, **run_options)


def _build_handler(registry, cap, workspace: str, *, protect_stdout=False):
    """Build a handler function with a proper signature for FastMCP.

    FastMCP uses ``inspect.signature()`` to discover parameters, so we
    dynamically create a function whose parameter list matches the
    capability's JSON Schema.
    """
    import inspect
    import typing

    properties = cap.input_schema.get('properties', {})
    required_params = set(cap.input_schema.get('required', []))

    type_map = {
        'string': str,
        'integer': int,
        'number': float,
        'boolean': bool,
    }

    params = []
    annotations = {}
    for pname, pschema in properties.items():
        py_type = type_map.get(pschema.get('type', 'string'), str)
        if pname in required_params:
            params.append(
                inspect.Parameter(
                    pname, inspect.Parameter.KEYWORD_ONLY, annotation=py_type))
        else:
            opt_type = typing.Optional[py_type]
            default = pschema.get('default')
            params.append(
                inspect.Parameter(
                    pname,
                    inspect.Parameter.KEYWORD_ONLY,
                    default=default,
                    annotation=opt_type))
        annotations[pname] = params[-1].annotation

    cap_name = cap.name

    async def handler(**kw):
        # Lazily switch stdout to stderr on first use (after the transport has
        # captured the real stdout).  One-way and idempotent -- no restore, so
        # concurrent background tasks can never hand the real stdout back mid
        # print.  See :func:`_protect_stdout`.
        if protect_stdout:
            _protect_stdout()
        result = await registry.invoke(cap_name, kw, workspace=workspace)
        return json.dumps(result, ensure_ascii=False)

    handler.__name__ = cap_name
    handler.__qualname__ = cap_name
    handler.__signature__ = inspect.Signature(params)
    handler.__annotations__ = annotations
    return handler


def _register_cap(server, registry, cap, workspace: str, *,
                  protect_stdout=False) -> None:
    """Register a single capability as an MCP tool on *server*."""
    desc = cap.summary
    if cap.estimated_duration in ('minutes', 'hours'):
        desc += f' [estimated duration: {cap.estimated_duration}]'

    handler = _build_handler(
        registry, cap, workspace, protect_stdout=protect_stdout)
    handler.__doc__ = desc
    server.tool(name=cap.name, description=desc)(handler)


if __name__ == '__main__':
    main()
