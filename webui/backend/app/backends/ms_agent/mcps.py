"""MCP adapter — MCPConfigManager (global + per-project) with heuristic mapping
between the WebUI's flat {transport, endpoint} and the SDK's structured server
dict ({command,args} stdio | {url,transport} remote). Ids encode scope+name;
description lives in the sidecar."""
from __future__ import annotations

import asyncio
import base64
import json
import shlex
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone

from app.backends.errors import BadRequest, Conflict, NotFound
from app.backends.ms_agent import sidecar
from app.backends.ms_agent.common import home, pm
from app.schemas.mcp import Mcp, McpCreate, McpHealth, McpUpdate


def _encode_id(scope: str, name: str) -> str:
    return base64.urlsafe_b64encode(f"{scope}\x1f{name}".encode()).decode().rstrip("=")


def _decode_id(mcp_id: str) -> tuple[str, str]:
    try:
        pad = "=" * (-len(mcp_id) % 4)
        scope, name = base64.urlsafe_b64decode(mcp_id + pad).decode().split("\x1f", 1)
        return scope, name
    except Exception:
        raise NotFound("MCP server not found.")


def _mm_for(scope: str):
    """Return (MCPConfigManager, sdk_scope) for a WebUI scope string."""
    from ms_agent.config import MCPConfigManager

    if scope == "global":
        return MCPConfigManager(global_root=home()), "global"
    if scope.startswith("project:"):
        pid = scope.split(":", 1)[1]
        proj = pm().get(pid)
        if proj is None:
            raise BadRequest("Project not found.")
        return MCPConfigManager(global_root=home(), project_root=proj.path), "project"
    raise BadRequest("Invalid MCP location.")


@contextmanager
def _mutation_lock(scope):
    mm, sdk_scope = _mm_for(scope)
    # SDK workspace -> settings -> MCP, then WebUI-only sidecar.
    with mm.transaction_lock(), sidecar.transaction_lock():
        yield mm, sdk_scope


@contextmanager
def _edit_scope(mm, sdk_scope):
    # SDK owns rollback, including descriptions prepared before publication.
    # The companion is locked by _mutation_lock; no second persistence layer.
    with mm.edit_scope(sdk_scope, companion_paths=[sidecar._path()]) as raw:
        yield raw


def _new_entry(server, previous=None):
    server = deepcopy(server)
    server.setdefault("enabled", True)
    server.setdefault("meta", (previous or {}).get("meta") or {
        "added_at": datetime.now(timezone.utc).isoformat(),
    })
    return server


def _endpoint(entry: dict) -> tuple[str, str]:
    """(transport, endpoint) from a structured SDK server dict."""
    if entry.get("command"):
        parts = [entry["command"], *(entry.get("args") or [])]
        return "stdio", shlex.join(str(p) for p in parts)
    transport = entry.get("transport") or "sse"
    if transport not in ("http", "sse", "streamable_http"):
        transport = "sse"
    if transport == "streamable_http":
        transport = "http"
    return transport, entry.get("url", "")


def _server(transport: str, endpoint: str, env: dict | None = None, headers: dict | None = None) -> dict:
    if transport == "stdio":
        parts = shlex.split(endpoint)
        if not parts:
            raise BadRequest("The command cannot be empty.")
        server = {"command": parts[0], "args": parts[1:]}
        if env:
            server["env"] = env
        return server
    server = {"url": endpoint, "transport": transport}
    if headers:
        server["headers"] = headers
    return server


def _to_schema(scope: str, name: str, entry: dict) -> Mcp:
    transport, endpoint = _endpoint(entry)
    mid = _encode_id(scope, name)
    desc = (sidecar.get("mcps", mid, {}) or {}).get("description") or entry.get("description", "")
    created = (entry.get("meta") or {}).get("added_at") or datetime.now(timezone.utc)
    return Mcp(
        id=mid,
        name=name,
        description=desc,
        transport=transport,
        endpoint=endpoint,
        enabled=entry.get("enabled", True),
        scope=scope,
        env=entry.get("env") or {},
        headers=entry.get("headers") or {},
        startup_timeout=entry.get("startup_timeout"),
        created_at=created,
    )


def _is_tombstone(entry: dict) -> bool:
    """True for a project entry that only MASKS a server instead of defining one.

    `MCPConfigManager.remove(scope='project')` writes
    `{enabled: false, _removed: true}`; normalization then strips `_removed` and
    leaves an entry with no endpoint at all. Such a row is not a server — listing
    it is what made a removed project MCP look merely disabled.
    """
    if entry.get("_removed"):
        return True
    return not entry.get("url") and not entry.get("command")


def _live(mm, name: str, sdk_scope: str) -> dict | None:
    """The server `name` defines in `sdk_scope`, or None — masks read as absent.

    Every id-addressed operation has to agree with :func:`list_mcps` about what
    exists, and a mask is precisely a row that exists in the file while NOT
    defining a server. Using the raw `mm.get` instead made the two disagree, so
    a name the user could no longer see was also a name they could no longer
    use: re-adding it returned "already exists", `GET` returned a phantom entry
    with an empty endpoint, and `PATCH` wrote `{enabled: true, _removed: true,
    url: ""}` — an enabled row for a server that was never defined.
    """
    entry = mm.get(name, sdk_scope)
    if entry is None or _is_tombstone(entry):
        return None
    return entry


def list_mcps(scope: str | None = None) -> list[Mcp]:
    out: list[Mcp] = []
    if scope:
        mm, sdk_scope = _mm_for(scope)
        for name, entry in (mm.list(sdk_scope) or {}).items():
            if _is_tombstone(entry):
                continue
            out.append(_to_schema(scope, name, entry))
    else:
        from ms_agent.config import MCPConfigManager

        gm = MCPConfigManager(global_root=home())
        for name, entry in (gm.list("global") or {}).items():
            out.append(_to_schema("global", name, entry))
        for proj in pm().list():
            pmm = MCPConfigManager(global_root=home(), project_root=proj.path)
            for name, entry in (pmm.list("project") or {}).items():
                if _is_tombstone(entry):
                    continue
                out.append(_to_schema(f"project:{proj.id}", name, entry))
    # NO re-sorting: the order IS the order of mcp.json, which is what the user
    # controls by editing/reordering that file. Sorting by created_at made the
    # list depend on a timestamp the SDK rewrites on edit, so toggling a server
    # moved its card; it also meant a manual reorder in the JSON had no effect.
    return out


def _enabled_entries() -> list[tuple[str, str, str, dict]]:
    """(id, name, scope, server_entry) for every ENABLED MCP across scopes."""
    from ms_agent.config import MCPConfigManager

    out: list[tuple[str, str, str, dict]] = []
    gm = MCPConfigManager(global_root=home())
    for name, entry in (gm.list("global") or {}).items():
        if entry.get("enabled", True):
            out.append((_encode_id("global", name), name, "global", entry))
    for proj in pm().list():
        pmm = MCPConfigManager(global_root=home(), project_root=proj.path)
        for name, entry in (pmm.list("project") or {}).items():
            if entry.get("enabled", True):
                out.append(
                    (_encode_id(f"project:{proj.id}", name), name, f"project:{proj.id}", entry)
                )
    return out


def _health_row(mid, name, scope, result):
    return McpHealth(id=mid, name=name, scope=scope,
                     healthy=result.healthy, error=result.error,
                     level=result.level, checked_at=result.checked_at,
                     expires_at=result.expires_at)


async def health() -> list[McpHealth]:
    from app.backends.ms_agent import mcp_health

    entries = await asyncio.to_thread(_enabled_entries)
    results = await asyncio.gather(*(
        mcp_health.check_server_cached(name, entry, scope=scope)
        for _, name, scope, entry in entries))
    return [_health_row(mid, name, scope, result)
            for (mid, name, scope, _), result in zip(entries, results)]


def _entry_for_probe(mcp_id):
    scope, name = _decode_id(mcp_id)
    mm, sdk_scope = _mm_for(scope)
    entry = _live(mm, name, sdk_scope)
    if entry is None:
        raise NotFound("MCP server not found.")
    if not entry.get('enabled', True):
        raise BadRequest("Enable this MCP before testing or reconnecting it.")
    return scope, name, entry


async def health_one(mcp_id: str) -> McpHealth:
    from app.backends.ms_agent import mcp_health

    scope, name, entry = await asyncio.to_thread(_entry_for_probe, mcp_id)
    result = await mcp_health.check_server_cached(
        name, entry, timeout=45.0, deep=True, scope=scope, refresh=True)
    return _health_row(mcp_id, name, scope, result)


async def reconnect(mcp_id: str):
    from app.backends.ms_agent import mcp_health
    from app.backends.ms_agent.runtime import registry
    from app.schemas.mcp import McpReconnect

    scope, name, entry = await asyncio.to_thread(_entry_for_probe, mcp_id)
    mcp_health.invalidate_server(name, entry, scope)
    return McpReconnect(scheduled=await registry.reconnect_mcp(scope, name))


def create_mcp(body: McpCreate) -> Mcp:
    with _mutation_lock(body.scope) as (mm, sdk_scope):
        if _live(mm, body.name, sdk_scope) is not None:
            raise Conflict("An MCP server with this name already exists here.")
        server = _server(body.transport, body.endpoint, body.env, body.headers)
        server["enabled"] = body.enabled
        if body.startup_timeout is not None:
            server["startup_timeout"] = body.startup_timeout
        with _edit_scope(mm, sdk_scope) as raw:
            raw[body.name] = _new_entry(server)
            mid = _encode_id(body.scope, body.name)
            if body.description:
                sidecar.merge("mcps", mid, {"description": body.description})
        entry = mm.get(body.name, sdk_scope) or server
    return _to_schema(body.scope, body.name, entry)


def get_mcp(mcp_id: str) -> Mcp:
    scope, name = _decode_id(mcp_id)
    mm, sdk_scope = _mm_for(scope)
    entry = _live(mm, name, sdk_scope)
    if entry is None:
        raise NotFound("MCP server not found.")
    return _to_schema(scope, name, entry)


def update_mcp(mcp_id: str, body: McpUpdate) -> Mcp:
    scope, name = _decode_id(mcp_id)
    with _mutation_lock(scope):
        result = _update_mcp_locked(mcp_id, body)
    # Runtime work can wait on the event loop, which may need these locks.
    # Publish configuration and metadata successfully before any live effects.
    if body.enabled is not None:
        from app.backends.ms_agent.runtime import registry

        registry.toggle_mcp(name, body.enabled)
    return result


def _update_mcp_locked(mcp_id: str, body: McpUpdate) -> Mcp:
    scope, name = _decode_id(mcp_id)
    mm, sdk_scope = _mm_for(scope)
    cur = _live(mm, name, sdk_scope)
    if cur is None:
        raise NotFound("MCP server not found.")

    cur_transport, cur_endpoint = _endpoint(cur)
    new_name = body.name or name
    if new_name != name and _live(mm, new_name, sdk_scope) is not None:
        raise Conflict("An MCP server with this name already exists here.")
    transport = body.transport or cur_transport
    endpoint = body.endpoint if body.endpoint is not None else cur_endpoint
    env = body.env if body.env is not None else cur.get("env")
    headers = body.headers if body.headers is not None else cur.get("headers")
    enabled = body.enabled if body.enabled is not None else cur.get("enabled", True)

    with _edit_scope(mm, sdk_scope) as raw:
        in_place = new_name == name and transport == cur_transport
        if in_place:
            server = deepcopy(raw[name])
            server.update(_server(transport, endpoint, env, headers))
            if body.env is not None:
                server["env"] = env or {}
            if body.headers is not None:
                server["headers"] = headers or {}
        else:
            # Replace transport keys together, never delete the old row first.
            server = _new_entry(_server(transport, endpoint, env, headers), cur)
        server["enabled"] = enabled
        budget = body.startup_timeout if "startup_timeout" in body.model_fields_set else cur.get("startup_timeout")
        if budget is not None or "startup_timeout" in body.model_fields_set:
            server["startup_timeout"] = budget
        if not in_place:
            # Preserve the SDK's project mask and existing insertion semantics,
            # but build them in memory rather than publishing remove + add.
            if sdk_scope == "project":
                raw[name] = {"enabled": False, "_removed": True}
            else:
                del raw[name]
        raw[new_name] = server
        new_id = _encode_id(scope, new_name)
        description = body.description if body.description is not None else (
            sidecar.get("mcps", mcp_id, {}) or {}).get("description")
        if description is not None:
            sidecar.merge("mcps", new_id, {"description": description})
        if new_name != name:
            sidecar.drop("mcps", mcp_id)
    entry = mm.get(new_name, sdk_scope) or server
    return _to_schema(scope, new_name, entry)


def _replace_baseline(body: McpCreate | Mcp) -> dict:
    fields = McpCreate.model_fields
    normalized = {key: getattr(body, key) for key in fields}
    if body.transport == "streamable_http":
        normalized["transport"] = "http"
    if body.transport == "stdio":
        normalized["endpoint"] = shlex.join(shlex.split(body.endpoint))
    return normalized


def replace_mcps(
    scope: str, bodies: list[McpCreate],
    expected_servers: list[McpCreate] | None = None,
) -> list[Mcp]:
    """Make `scope` contain exactly `bodies`, in this order.

    For the raw-JSON editor the document IS the desired state, so this is one
    atomic operation instead of the client deleting every server and re-creating
    them one by one — which lost data whenever a later create was rejected (the
    deletes had already landed), and could not survive two overlapping requests.

    Everything is validated BEFORE the first write, `meta` is carried over for
    names that already existed (so `added_at` keeps meaning "added at"), and the
    write order is the caller's order, which is what makes reordering the JSON
    reorder the list.
    """
    with _mutation_lock(scope) as (mm, sdk_scope):
        current = mm.list(sdk_scope) or {}
        if expected_servers is not None:
            latest = [
                _replace_baseline(_to_schema(scope, name, entry))
                for name, entry in current.items() if not _is_tombstone(entry)
            ]
            if latest != [_replace_baseline(body) for body in expected_servers]:
                raise Conflict("MCP configuration changed elsewhere. Review the latest configuration before saving.")

        seen: set[str] = set()
        built: list[tuple[str, dict, str | None]] = []
        for body in bodies:
            if body.name in seen:
                raise Conflict(f"Duplicate MCP server name: {body.name}")
            seen.add(body.name)
            server = _server(body.transport, body.endpoint, body.env, body.headers)
            server["enabled"] = body.enabled
            if body.startup_timeout is not None:
                server["startup_timeout"] = body.startup_timeout
            meta = (current.get(body.name) or {}).get("meta")
            if meta:
                server["meta"] = meta
            built.append((body.name, server, body.description))

        with _edit_scope(mm, sdk_scope) as raw:
            desired = {name: _new_entry(server, raw.get(name))
                       for name, server, _ in built}
            raw.clear()
            raw.update(desired)
            for name, _, description in built:
                sidecar.merge("mcps", _encode_id(scope, name), {"description": description})
            for name in current:
                if name not in seen:
                    sidecar.drop("mcps", _encode_id(scope, name))

        return list_mcps(scope)


def delete_mcp(mcp_id: str) -> None:
    scope, name = _decode_id(mcp_id)
    with _mutation_lock(scope):
        _delete_mcp_locked(mcp_id)
    from app.backends.ms_agent.runtime import registry

    registry.toggle_mcp(name, False)  # disconnect from any live session
    if scope.startswith("project:"):
        # An inherited global server may now be visible to the next idle turn.
        registry.mark_all_stale()


def _delete_mcp_locked(mcp_id: str) -> None:
    scope, name = _decode_id(mcp_id)
    mm, sdk_scope = _mm_for(scope)
    if _live(mm, name, sdk_scope) is None:
        raise NotFound("MCP server not found.")
    with _edit_scope(mm, sdk_scope) as raw:
        del raw[name]
        sidecar.drop("mcps", mcp_id)
