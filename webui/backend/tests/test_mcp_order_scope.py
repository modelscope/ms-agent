"""MCP list ordering and project-scope removal.

Two behaviours users depend on and that regressed once already:

* The order shown is the order of ``mcp.json``. Editing a server (toggling it
  most of all) must not move its card; only reordering that file may.
* "Remove" on a project-owned server deletes it. The SDK's project-scope
  ``remove`` only writes a mask (``{enabled: false, _removed: true}``), which
  made removal look like a mere disable — the card stayed, switched off.
"""
import errno
import json

import pytest

from app.backends.errors import BadRequest, Conflict
from app.backends.ms_agent import mcps
from app.backends.ms_agent import projects as P
from app.schemas.mcp import McpCreate, McpUpdate
from app.schemas.project import ProjectCreate


@pytest.fixture
def two_global_mcps():
    first = mcps.create_mcp(
        McpCreate(name="order-first", transport="sse",
                  endpoint="https://example.com/a/sse", scope="global")
    )
    second = mcps.create_mcp(
        McpCreate(name="order-second", transport="sse",
                  endpoint="https://example.com/b/sse", scope="global")
    )
    yield first, second
    for m in (first, second):
        try:
            mcps.delete_mcp(m.id)
        except Exception:
            pass


@pytest.fixture
def project():
    proj = P.create_project(ProjectCreate(name="mcp-scope-test"))
    yield proj
    P.delete_project(proj.id)


def _names(scope="global"):
    return [m.name for m in mcps.list_mcps(scope)]


def test_offline_mount_does_not_hide_mcps_or_get_recreated(tmp_path, two_global_mcps):
    folder = tmp_path / 'external'
    folder.mkdir()
    mounted = P.create_project(ProjectCreate(name='external', local_path=str(folder)))
    folder.rename(tmp_path / 'moved')
    try:
        names = {m.name for m in two_global_mcps}
        assert names <= set(_names(None))
        assert names <= {entry[1] for entry in mcps._enabled_entries()}
    finally:
        P.delete_project(mounted.id)
    assert not folder.exists()


def test_toggling_keeps_list_order_and_added_at(two_global_mcps):
    first, second = two_global_mcps
    before = _names()
    assert before.index("order-first") < before.index("order-second")
    added_at = {m.name: m.created_at for m in mcps.list_mcps("global")}

    # Toggle the FIRST one: the case that used to send it to the end, because the
    # update was a remove+add (re-appending the key and restamping added_at)
    # while the list was sorted by that timestamp.
    mcps.update_mcp(first.id, McpUpdate(enabled=False))
    assert _names() == before
    mcps.update_mcp(first.id, McpUpdate(enabled=True))
    mcps.update_mcp(second.id, McpUpdate(enabled=False))
    mcps.update_mcp(second.id, McpUpdate(enabled=True))
    assert _names() == before

    after = {m.name: m.created_at for m in mcps.list_mcps("global")}
    assert after == added_at


def test_editing_endpoint_keeps_position(two_global_mcps):
    first, _ = two_global_mcps
    before = _names()
    updated = mcps.update_mcp(
        first.id, McpUpdate(endpoint="https://example.com/moved/sse")
    )
    assert updated.endpoint == "https://example.com/moved/sse"
    assert _names() == before


def test_removing_project_mcp_deletes_it(project):
    scope = f"project:{project.id}"
    created = mcps.create_mcp(
        McpCreate(name="proj-tool", transport="sse",
                  endpoint="https://example.com/p/sse", scope=scope)
    )
    assert _names(scope) == ["proj-tool"]

    mcps.delete_mcp(created.id)

    # Gone from the listing AND from disk — not left behind as a disabled row.
    assert _names(scope) == []
    path = mcps._mm_for(scope)[0].project_mcp_path
    on_disk = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})
    assert "proj-tool" not in on_disk


def test_mask_rows_are_not_listed(project):
    """A row that defines no server (the SDK's removal mask) is not a card."""
    scope = f"project:{project.id}"
    mm, sdk_scope = mcps._mm_for(scope)
    mm.add("masked", {"enabled": False, "_removed": True}, scope=sdk_scope)

    assert "masked" not in _names(scope)


def _replace(scope, *specs):
    return mcps.replace_mcps(
        scope,
        [
            McpCreate(name=n, transport="sse",
                      endpoint=f"https://example.com/{n}/sse", scope=scope)
            for n in specs
        ],
    )


def test_replace_renames_instead_of_duplicating(project):
    """The raw-JSON editor's document is the desired state: a renamed key renames
    that server rather than adding a second one beside it."""
    scope = f"project:{project.id}"
    _replace(scope, "keep-me", "rename-me")
    assert _names(scope) == ["keep-me", "rename-me"]

    _replace(scope, "keep-me", "renamed")

    assert _names(scope) == ["keep-me", "renamed"]


def test_replace_follows_document_order(project):
    scope = f"project:{project.id}"
    _replace(scope, "a", "b", "c")
    assert _names(scope) == ["a", "b", "c"]

    _replace(scope, "c", "a", "b")
    assert _names(scope) == ["c", "a", "b"]


def test_replace_rejects_bad_payload_without_touching_anything(project):
    """Validation happens before the first write — the old client deleted every
    server first, so one rejected entry emptied the whole scope."""
    scope = f"project:{project.id}"
    _replace(scope, "survivor-1", "survivor-2")
    before = _names(scope)

    with pytest.raises(BadRequest):
        mcps.replace_mcps(
            scope,
            [
                McpCreate(name="survivor-1", transport="sse",
                          endpoint="https://example.com/1/sse", scope=scope),
                McpCreate(name="broken", transport="stdio",
                          endpoint="   ", scope=scope),
            ],
        )

    assert _names(scope) == before


def test_replace_keeps_added_at_of_surviving_servers(project):
    scope = f"project:{project.id}"
    _replace(scope, "old-timer")
    added_at = {m.name: m.created_at for m in mcps.list_mcps(scope)}

    _replace(scope, "old-timer", "newcomer")

    after = {m.name: m.created_at for m in mcps.list_mcps(scope)}
    assert after["old-timer"] == added_at["old-timer"]


def _baseline(scope):
    return [McpCreate.model_validate(m.model_dump()) for m in mcps.list_mcps(scope)]


def _config_bytes(scope):
    from app.backends.ms_agent import sidecar

    mm, _ = mcps._mm_for(scope)
    paths = [mm.global_settings_path, mm.global_mcp_path, sidecar._path()]
    if mm.project_root is not None:
        paths.append(mm.project_mcp_path)
    return {path: path.read_bytes() if path.exists() else None for path in paths}


@pytest.fixture(params=["global", "project"])
def cas_scope(request, project):
    scope = "global" if request.param == "global" else f"project:{project.id}"
    mcps.replace_mcps(scope, [
        McpCreate(name="cas-a", transport="stdio", endpoint="python -m fixture",
                  description="original A", env={"ONE": "1", "TWO": "2"},
                  startup_timeout=10, scope=scope),
        McpCreate(name="cas-b", transport="http", endpoint="https://example.com/b",
                  description="original B", headers={"ONE": "1", "TWO": "2"},
                  scope=scope),
    ])
    yield scope


def test_replace_cas_ignores_metadata_and_object_key_order(cas_scope):
    scope = cas_scope
    expected = _baseline(scope)
    mm, sdk_scope = mcps._mm_for(scope)
    mm.update("cas-a", {"env": {"TWO": "2", "ONE": "1"},
                        "meta": {"added_at": "2020-01-01T00:00:00Z"}}, scope=sdk_scope)
    mm.update("cas-b", {"headers": {"TWO": "2", "ONE": "1"}}, scope=sdk_scope)
    expected[0].endpoint = "'python' -m fixture"
    expected[1].transport = "streamable_http"
    desired = list(reversed(expected))
    desired[1] = desired[1].model_copy(update={"description": ""})

    saved = mcps.replace_mcps(scope, desired, expected)

    assert [m.name for m in saved] == ["cas-b", "cas-a"]
    assert saved[1].description == ""
    assert saved[1].created_at.isoformat() == "2020-01-01T00:00:00+00:00"
    assert saved[0].headers == {"ONE": "1", "TWO": "2"}


def test_replace_cas_checks_empty_baseline_but_allows_explicit_unconditional_replace(project):
    scope = f"project:{project.id}"
    _replace(scope, "external")
    before = _config_bytes(scope)
    with pytest.raises(Conflict):
        mcps.replace_mcps(scope, [], [])
    assert _config_bytes(scope) == before
    assert mcps.replace_mcps(scope, []) == []
    assert mcps.replace_mcps(scope, [], []) == []


def test_replace_cas_competing_saves_allow_only_one(cas_scope):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    scope = cas_scope
    expected = _baseline(scope)
    ready = Barrier(2)

    def save(description):
        ready.wait(timeout=5)
        try:
            desired = [expected[0].model_copy(update={"description": description}), expected[1]]
            return mcps.replace_mcps(scope, desired, expected)
        except Conflict as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, ["first writer", "second writer"]))
    successes = [result for result in results if isinstance(result, list)]
    conflicts = [result for result in results if isinstance(result, Conflict)]
    assert len(successes) == len(conflicts) == 1
    assert conflicts[0].status_code == 409
    assert mcps.list_mcps(scope)[0].description == successes[0][0].description
    assert _names(scope) == ["cas-a", "cas-b"]


@pytest.mark.parametrize('change', ['add', 'reorder', 'env'])
def test_replace_route_forwards_cas_and_returns_409_without_invalidating(cas_scope, monkeypatch, change):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.mcps import router
    from app.backends.ms_agent import mcp_health
    from app.core.envelope import register_exception_handlers

    scope = cas_scope
    expected = _baseline(scope)
    if change == 'add':
        mcps.create_mcp(McpCreate(name="external", transport="sse",
                                  endpoint="https://example.com/external", scope=scope))
    elif change == 'reorder':
        mcps.replace_mcps(scope, list(reversed(expected)))
    else:
        mcps.update_mcp(mcps.list_mcps(scope)[0].id, McpUpdate(env={"ONE": "edited"}))
    invalidations = []
    monkeypatch.setattr(mcp_health, "invalidate_cache", lambda: invalidations.append(True))
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    before = _config_bytes(scope)
    with TestClient(application) as client:
        response = client.put("/api/mcps", json={
            "scope": scope,
            "servers": [expected[0].model_dump()],
            "expected_servers": [m.model_dump() for m in expected],
        })
        assert response.status_code == response.json()["code"] == 409
        assert response.json()["data"] is None
        assert _config_bytes(scope) == before
        assert invalidations == []
        fresh = client.get("/api/mcps", params={"scope": scope}).json()["data"]
        success = client.put("/api/mcps", json={
            "scope": scope, "servers": fresh, "expected_servers": fresh,
        })
        assert success.status_code == 200
        assert [m["name"] for m in success.json()["data"]] == [m["name"] for m in fresh]
        assert invalidations == [True]


@pytest.mark.parametrize("operation", ["replace", "update", "delete", "create"])
def test_sidecar_failure_rolls_back_configuration(cas_scope, monkeypatch, operation):
    from app.backends.ms_agent import sidecar

    scope = cas_scope
    first = mcps.list_mcps(scope)[0]
    baseline = _baseline(scope)
    before = _config_bytes(scope)
    save = sidecar._save

    def fail_after_save(data):
        save(data)
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as patch:
        patch.setattr(sidecar, "_save", fail_after_save)
        with pytest.raises(OSError, match="disk full"):
            if operation == "delete":
                mcps.delete_mcp(first.id)
            elif operation == "update":
                mcps.update_mcp(first.id, McpUpdate(description="changed", enabled=False))
            elif operation == "create":
                mcps.create_mcp(McpCreate(name="new", transport="stdio", endpoint="python",
                                         description="added", scope=scope))
            else:
                desired = [m.model_copy(update={"description": "changed"}) for m in baseline]
                mcps.replace_mcps(scope, desired, baseline)
    assert _config_bytes(scope) == before
    assert _baseline(scope) == baseline


def test_single_update_snapshot_preserves_metadata_masks_and_rename_description(cas_scope):
    scope = cas_scope
    first, second = mcps.list_mcps(scope)
    renamed = mcps.update_mcp(first.id, McpUpdate(name='renamed'))
    assert _names(scope) == [second.name, 'renamed']
    assert renamed.created_at == first.created_at
    assert renamed.description == first.description
    changed = mcps.update_mcp(renamed.id, McpUpdate(
        transport='http', endpoint='https://example.com/new', description='new description'))
    mm, sdk_scope = mcps._mm_for(scope)
    raw = mm._load_scope_raw(sdk_scope)
    assert list(raw) == ([first.name, second.name, 'renamed'] if sdk_scope == 'project'
                         else [second.name, 'renamed'])
    if sdk_scope == 'project':
        assert raw[first.name] == {'enabled': False, '_removed': True}
    assert 'command' not in raw['renamed'] and 'args' not in raw['renamed']
    assert changed.created_at == first.created_at
    assert changed.description == 'new description'


@pytest.mark.parametrize('mask', [
    {'enabled': False, '_removed': True}, {'enabled': False},
])
def test_create_over_mask_clears_it_and_keeps_position(cas_scope, mask):
    scope = cas_scope
    first, second = mcps.list_mcps(scope)
    mm, sdk_scope = mcps._mm_for(scope)
    with mm.edit_scope(sdk_scope) as raw:
        original = dict(raw)
        raw.clear()
        raw.update({'cas-a': original['cas-a'], 'masked': dict(
            mask, meta={'added_at': '2000-01-01T00:00:00Z'}), 'cas-b': original['cas-b']})
    created = mcps.create_mcp(McpCreate(
        name='masked', transport='stdio', endpoint='python -m fixture',
        description='recreated', env={'ONE': '1'}, startup_timeout=15, scope=scope))
    raw = mm._load_scope_raw(sdk_scope)
    assert list(raw) == _names(scope) == ['cas-a', 'masked', 'cas-b']
    assert raw['masked']['enabled'] is True
    assert '_removed' not in raw['masked']
    assert created.created_at.year != 2000
    assert created.created_at == mcps.get_mcp(created.id).created_at
    assert created.description == 'recreated'
    assert created.env == {'ONE': '1'}
    assert created.startup_timeout == 15
    assert mcps.get_mcp(first.id).created_at == first.created_at
    assert mcps.get_mcp(second.id).created_at == second.created_at


def test_workspace_mcp_edit_serializes_with_replace_and_conflicts(project, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from ms_agent.config.mcp_manager import MCPConfigManager
    from app.backends.ms_agent import workspace
    from app.schemas.workspace import WorkspaceFileUpdate

    scope = f'project:{project.id}'
    _replace(scope, 'original')
    expected = _baseline(scope)
    preview = workspace.get_file(project.id, '.ms_agent/mcp.json')
    staged, proceed, attempted = (Event() for _ in range(3))
    real_atomic = workspace._atomic_write
    real_transaction = MCPConfigManager.transaction_lock

    def paused_atomic(*args, **kwargs):
        staged.set()
        assert proceed.wait(5)
        return real_atomic(*args, **kwargs)

    def observed_transaction(self, *args):
        attempted.set()
        return real_transaction(self, *args)

    monkeypatch.setattr(workspace, '_atomic_write', paused_atomic)
    monkeypatch.setattr(MCPConfigManager, 'transaction_lock', observed_transaction)
    content = json.dumps({'mcpServers': {'user-edited': {'command': 'edited'}}})
    with ThreadPoolExecutor(max_workers=2) as pool:
        edited = pool.submit(workspace.update_file, project.id, '.ms_agent/mcp.json',
                             WorkspaceFileUpdate(content=content, expected_version=preview.version))
        assert staged.wait(5)
        replaced = pool.submit(mcps.replace_mcps, scope, [], expected)
        try:
            assert attempted.wait(5)
            assert not replaced.done()
        finally:
            proceed.set()
        edited.result(timeout=5)
        with pytest.raises(Conflict):
            replaced.result(timeout=5)
    assert _names(scope) == ['user-edited']
    assert workspace.get_file(project.id, '.ms_agent/mcp.json').content == content


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['update', 'delete'])
async def test_runtime_mutations_wait_for_loop_only_after_storage_locks_release(
        cas_scope, monkeypatch, operation):
    import asyncio

    from app.backends.ms_agent.runtime import registry

    scope = cas_scope
    first = mcps.list_mcps(scope)[0]
    loop = asyncio.get_running_loop()
    observations = []

    async def read_committed():
        observations.append({m.name: m.enabled for m in mcps.list_mcps(scope)})

    def toggle(name, enabled):
        asyncio.run_coroutine_threadsafe(read_committed(), loop).result(timeout=2)

    monkeypatch.setattr(registry, 'toggle_mcp', toggle)
    if operation == 'update':
        result = await asyncio.to_thread(mcps.update_mcp, first.id, McpUpdate(
            enabled=False, description='committed description'))
        assert result == mcps.get_mcp(first.id)
    else:
        await asyncio.to_thread(mcps.delete_mcp, first.id)
    assert observations
    for snapshot in observations:
        if operation == 'update':
            assert snapshot[first.name] is False
        else:
            assert first.name not in snapshot
