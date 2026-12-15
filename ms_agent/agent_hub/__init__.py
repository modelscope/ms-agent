# Copyright (c) ModelScope Contributors. All rights reserved.
"""Agent workspace management for ms-agent -- delegated to poly-core.

The agent-hub business logic (framework specs, merge/convert, local/remote
sync, watch daemon, backups) is developed in poly_weaver and vendored as the
``poly-core`` package (``poly_core.agenthub``). This module is a thin facade
that re-exports its public API so existing imports keep working; it holds no
business logic. The remote transport remains modelscope-hub
(:class:`modelscope_hub.agent.AgentApi`), reused by poly-core via its lazy
gate.

Public API
----------
- :class:`AgentApi` -- HTTP client for agent repository operations.
- :class:`WorkspaceSpec` -- Abstract base for framework workspace definitions.
- :data:`FRAMEWORK_REGISTRY` -- Mapping of framework names to WorkspaceSpec classes.
- :func:`register_framework` -- Register a new framework at runtime.
- :func:`get_defaults` -- Load default templates for a framework.
- ``cmd_*`` -- CLI command implementations used by :mod:`ms_agent.cli.agent`.
"""
from poly_core.agenthub import (
    ALL_AGENT_NAME, AgentApi, DEFAULT_AGENT_NAME, FRAMEWORK_REGISTRY,
    FullMergeResult, GLOBAL_AGENT_NAME, HeartbeatMerger, MergeAction,
    MergeResult, SectionMerger, WorkspaceSpec, api_error_message,
    available_frameworks, build_spec, cmd_backups, cmd_convert, cmd_download,
    cmd_list, cmd_recover, cmd_restore, cmd_status, cmd_stop, cmd_upload,
    cmd_watch, convert_resources, convert_workspace, get_defaults,
    merge_resources, register_framework, repo_name, resolve_local_name,
    resolve_remote)

__all__ = [
    'AgentApi',
    'WorkspaceSpec',
    'FRAMEWORK_REGISTRY',
    'register_framework',
    'get_defaults',
    'DEFAULT_AGENT_NAME',
    'ALL_AGENT_NAME',
    'GLOBAL_AGENT_NAME',
    'FullMergeResult',
    'MergeAction',
    'MergeResult',
    'SectionMerger',
    'HeartbeatMerger',
    'merge_resources',
    'api_error_message',
    'available_frameworks',
    'build_spec',
    'cmd_backups',
    'cmd_convert',
    'cmd_download',
    'cmd_list',
    'cmd_recover',
    'cmd_restore',
    'cmd_status',
    'cmd_stop',
    'cmd_upload',
    'cmd_watch',
    'convert_resources',
    'convert_workspace',
    'repo_name',
    'resolve_local_name',
    'resolve_remote',
]
