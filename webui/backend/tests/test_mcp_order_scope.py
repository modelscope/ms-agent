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
from pathlib import Path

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


@pytest.mark.parametrize("change", [
    "add", "remove", "remove_a", "endpoint", "transport", "env", "headers", "enabled",
    "description", "startup_timeout", "order",
])
def test_replace_cas_rejects_external_changes_without_any_writes(cas_scope, change):
    scope = cas_scope
    expected = _baseline(scope)
    a, b = mcps.list_mcps(scope)
    if change == "add":
        mcps.create_mcp(McpCreate(name="cas-c", transport="sse",
                                  endpoint="https://example.com/c", scope=scope))
    elif change in ("remove", "remove_a"):
        mcps.delete_mcp(b.id if change == "remove" else a.id)
    elif change == "order":
        mcps.replace_mcps(scope, list(reversed(expected)))
    else:
        target = b if change in ("headers", "transport", "description") else a
        patches = {
            "endpoint": "python -m changed",
            "transport": "sse",
            "env": {"ONE": "changed", "TWO": "2"},
            "headers": {"ONE": "changed", "TWO": "2"},
            "enabled": False,
            "description": "external description",
            "startup_timeout": 20,
        }
        mcps.update_mcp(target.id, McpUpdate(**{change: patches[change]}))
    before = _config_bytes(scope)
    draft = [expected[0].model_copy(update={"description": "edited A"})]

    with pytest.raises(Conflict) as error:
        mcps.replace_mcps(scope, draft, expected)

    assert error.value.status_code == 409
    assert _config_bytes(scope) == before


def test_editing_a_cannot_remove_externally_added_b(cas_scope):
    scope = cas_scope
    mcps.delete_mcp(mcps.list_mcps(scope)[1].id)
    expected = _baseline(scope)
    assert [m.name for m in expected] == ["cas-a"]
    mcps.create_mcp(McpCreate(name="cas-b", transport="sse",
                              endpoint="https://example.com/external-b", scope=scope))
    before = _config_bytes(scope)
    with pytest.raises(Conflict):
        mcps.replace_mcps(scope, [expected[0].model_copy(update={"description": "edited A"})], expected)
    assert _config_bytes(scope) == before
    assert _names(scope) == ["cas-a", "cas-b"]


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


@pytest.mark.parametrize("broken", ["configuration", "sidecar"])
def test_replace_cas_read_failure_cannot_write(cas_scope, broken):
    from app.backends.ms_agent import sidecar

    scope = cas_scope
    expected = _baseline(scope)
    mm, sdk_scope = mcps._mm_for(scope)
    path = sidecar._path() if broken == "sidecar" else (
        mm.global_settings_path if sdk_scope == "global" else mm.project_mcp_path)
    original = path.read_bytes()
    try:
        path.write_text("not json", encoding="utf-8")
        before = _config_bytes(scope)
        with pytest.raises(ValueError):
            mcps.replace_mcps(scope, [], expected)
        assert _config_bytes(scope) == before
    finally:
        path.write_bytes(original)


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


def test_replace_route_forwards_cas_and_returns_409_without_invalidating(cas_scope, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.mcps import router
    from app.backends.ms_agent import mcp_health
    from app.core.envelope import register_exception_handlers

    scope = cas_scope
    expected = _baseline(scope)
    mcps.create_mcp(McpCreate(name="external", transport="sse",
                              endpoint="https://example.com/external", scope=scope))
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
        assert [m["name"] for m in success.json()["data"]] == ["cas-a", "cas-b", "external"]
        assert invalidations == [True]


@pytest.mark.parametrize('operation', ['replace', 'rename', 'transport', 'toggle', 'create', 'delete'])
@pytest.mark.parametrize('failure', ['scope-before', 'scope-after', 'settings-before',
                                     'settings-after', 'sidecar-first', 'sidecar-later',
                                     'sidecar-after', 'backup', 'replace', 'fsync'])
def test_snapshot_write_failures_preserve_configuration_and_descriptions(
        cas_scope, monkeypatch, operation, failure):
    from types import SimpleNamespace
    import ms_agent.config.mcp_manager as sdk
    from app.backends.ms_agent import sidecar
    from app.backends.ms_agent.runtime import registry

    scope = cas_scope
    expected = _baseline(scope)
    first = mcps.list_mcps(scope)[0]
    mm, sdk_scope = mcps._mm_for(scope)
    if sdk_scope == 'project' and failure.startswith('settings'):
        pytest.skip('Project snapshots do not write global settings')
    if sdk_scope == 'project' and failure == 'fsync':
        pytest.skip('Project JSON writer has no fsync stage')
    if operation != 'replace' and failure == 'sidecar-later':
        pytest.skip('Single-row mutation only writes metadata once')
    inherited = None
    if operation == 'delete' and sdk_scope == 'project':
        inherited = mcps.replace_mcps('global', [McpCreate(
            name=first.name, transport='sse', endpoint='https://example.com/global',
            description='global description', scope='global')])[0]
    before = _config_bytes(scope)
    scope_path = mm.global_mcp_path if sdk_scope == 'global' else mm.project_mcp_path
    real_write = sdk.MCPConfigManager._write_json
    real_save = sidecar._save
    calls = 0
    runtime = SimpleNamespace(needs_rebuild=False, agent=None)
    events = []
    real_toggle, real_stale = registry.toggle_mcp, registry.mark_all_stale
    monkeypatch.setattr(registry, '_runtimes', {'live-session': runtime})
    monkeypatch.setattr(registry, '_loop', None)

    def assert_deleted():
        assert first.name not in mm._load_scope_raw(sdk_scope)
        assert sidecar.get('mcps', first.id) is None
        if inherited is not None:
            assert mcps.get_mcp(inherited.id) == inherited
            assert mm.get(first.name, 'merged')['url'] == inherited.endpoint
            assert mm.global_settings_path.read_bytes() == before[mm.global_settings_path]
            assert mm.global_mcp_path.read_bytes() == before[mm.global_mcp_path]

    def observed_toggle(name, enabled):
        if operation == 'delete':
            assert_deleted()
        else:
            updated = mcps.get_mcp(first.id)
            assert not updated.enabled and updated.description == 'replacement description'
        events.append(('toggle', name, enabled))
        real_toggle(name, enabled)

    def observed_stale():
        assert_deleted()
        events.append(('stale',))
        return real_stale()

    monkeypatch.setattr(registry, 'toggle_mcp', observed_toggle)
    monkeypatch.setattr(registry, 'mark_all_stale', observed_stale)

    def failing_write(self, path, data):
        target = mm.global_settings_path if failure.startswith('settings') else scope_path
        if path == target and failure.endswith('before'):
            raise OSError(errno.ENOSPC, 'injected full disk')
        real_write(self, path, data)
        if path == target and failure.endswith('after'):
            raise OSError(errno.ENOSPC, 'injected full disk after publication')

    def failing_sidecar(data):
        nonlocal calls
        calls += 1
        if failure != 'sidecar-after' and calls >= (1 if failure == 'sidecar-first' else 2):
            raise OSError(errno.ENOSPC, 'injected sidecar full disk')
        real_save(data)
        if failure == 'sidecar-after':
            raise OSError(errno.ENOSPC, 'injected sidecar full disk after publication')

    real_replace = sdk.os.replace

    def failing_replace(source, target, *args, **kwargs):
        nonlocal calls
        if Path(target) == scope_path and calls == 0:
            calls += 1
            raise OSError(errno.ENOSPC, 'injected commit replace failure')
        return real_replace(source, target, *args, **kwargs)

    with monkeypatch.context() as injection:
        if failure.startswith(('scope-', 'settings-')):
            injection.setattr(sdk.MCPConfigManager, '_write_json', failing_write)
        elif failure.startswith('sidecar-'):
            injection.setattr(sidecar, '_save', failing_sidecar)
        elif failure == 'backup':
            injection.setattr(sdk.tempfile, 'mkstemp', lambda **_kw:
                              (_ for _ in ()).throw(OSError(errno.ENOSPC, 'backup full disk')))
        elif failure == 'replace':
            injection.setattr(sdk.os, 'replace', failing_replace)
        elif failure == 'fsync':
            injection.setattr(sdk.os, 'fsync', lambda _fd:
                              (_ for _ in ()).throw(OSError(errno.ENOSPC, 'fsync full disk')))
        with pytest.raises(OSError):
            if operation == 'replace':
                desired = [body.model_copy(update={'description': 'replacement ' + body.name})
                           for body in reversed(expected)]
                mcps.replace_mcps(scope, desired, expected)
            elif operation == 'create':
                mcps.create_mcp(McpCreate(
                    name='cas-c', transport='sse', endpoint='https://example.com/c',
                    description='created description', scope=scope))
            elif operation == 'delete':
                mcps.delete_mcp(first.id)
            else:
                patch = {'name': 'renamed'} if operation == 'rename' else (
                    {'enabled': False} if operation == 'toggle' else {
                        'transport': 'http', 'endpoint': 'https://example.com/replacement'})
                mcps.update_mcp(first.id, McpUpdate(description='replacement description', **patch))
        assert _config_bytes(scope) == before
        assert events == []
        assert not runtime.needs_rebuild
        assert not list(mm.global_root.rglob('*.rollback-*'))
        if mm.project_root:
            assert not list(mm.project_root.rglob('*.rollback-*'))

    if operation == 'create':
        created = mcps.create_mcp(McpCreate(
            name='cas-c', transport='sse', endpoint='https://example.com/c',
            description='created description', scope=scope))
        assert created.description == 'created description'
        assert _names(scope) == ['cas-a', 'cas-b', 'cas-c']
        assert mcps.get_mcp(first.id).created_at == first.created_at
        assert events == []
        assert not runtime.needs_rebuild
    elif operation == 'delete':
        survivor = mcps.list_mcps(scope)[1]
        mcps.delete_mcp(first.id)
        assert_deleted()
        assert _names(scope) == ['cas-b']
        assert mcps.get_mcp(survivor.id).created_at == survivor.created_at
        assert events == [('toggle', first.name, False)] + (
            [('stale',)] if sdk_scope == 'project' else [])
        assert runtime.needs_rebuild
    elif operation == 'toggle':
        updated = mcps.update_mcp(first.id, McpUpdate(
            enabled=False, description='replacement description'))
        assert not updated.enabled and updated.description == 'replacement description'
        assert _names(scope) == ['cas-a', 'cas-b']
        assert events == [('toggle', first.name, False)] and runtime.needs_rebuild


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


def test_replace_cas_conflict_never_enters_commit(cas_scope, monkeypatch):
    from ms_agent.config.mcp_manager import MCPConfigManager
    from app.backends.ms_agent import sidecar

    scope = cas_scope
    expected = _baseline(scope)
    mm, sdk_scope = mcps._mm_for(scope)
    mm.update('cas-a', {'enabled': False}, scope=sdk_scope)
    before = _config_bytes(scope)

    def forbidden(*_args, **_kwargs):
        raise AssertionError('CAS conflict must not enter any persistence path')

    with monkeypatch.context() as patch:
        for method in ('edit_scope', '_write_json', '_save_scope_raw'):
            patch.setattr(MCPConfigManager, method, forbidden)
        for method in ('merge', 'drop', '_save'):
            patch.setattr(sidecar, method, forbidden)
        with pytest.raises(Conflict):
            mcps.replace_mcps(scope, [], expected)
    assert _config_bytes(scope) == before


def test_replace_snapshot_commits_scope_only_once(cas_scope, monkeypatch):
    from ms_agent.config.mcp_manager import MCPConfigManager

    scope = cas_scope
    expected = _baseline(scope)
    saves = []
    real_save = MCPConfigManager._save_scope_raw

    def observed_save(self, sdk_scope, raw):
        saves.append(list(raw))
        real_save(self, sdk_scope, raw)

    def forbidden(*_args, **_kwargs):
        raise AssertionError('Snapshot replacement must not use per-row CRUD')

    monkeypatch.setattr(MCPConfigManager, '_save_scope_raw', observed_save)
    for name in ('add', 'remove'):
        monkeypatch.setattr(MCPConfigManager, name, forbidden)
    saved = mcps.replace_mcps(scope, list(reversed(expected)), expected)
    assert saves == [['cas-b', 'cas-a']]
    assert [item.name for item in saved] == ['cas-b', 'cas-a']
    assert [item.description for item in saved] == ['original B', 'original A']


@pytest.mark.parametrize('operation', ['create', 'delete'])
def test_single_row_snapshot_commits_scope_once(cas_scope, monkeypatch, operation):
    from ms_agent.config.mcp_manager import MCPConfigManager
    from app.backends.ms_agent import sidecar

    scope = cas_scope
    first = mcps.list_mcps(scope)[0]
    mm, sdk_scope = mcps._mm_for(scope)
    before = mm._load_scope_raw(sdk_scope)
    saves = []
    real_save = MCPConfigManager._save_scope_raw
    new_id = mcps._encode_id(scope, 'cas-c')

    def observed_save(self, scope_to_save, raw):
        saves.append(list(raw))
        if operation == 'create':
            assert sidecar.get('mcps', new_id)['description'] == 'created description'
            assert raw['cas-a'] == before['cas-a']
        else:
            assert sidecar.get('mcps', first.id) is None
            assert 'cas-a' not in raw
        assert raw['cas-b'] == before['cas-b']
        real_save(self, scope_to_save, raw)

    def forbidden(*_args, **_kwargs):
        raise AssertionError('Single-row mutation must not publish per-row CRUD')

    with monkeypatch.context() as patch:
        patch.setattr(MCPConfigManager, '_save_scope_raw', observed_save)
        for method in ('add', 'remove'):
            patch.setattr(MCPConfigManager, method, forbidden)
        if operation == 'create':
            created = mcps.create_mcp(McpCreate(
                name='cas-c', transport='sse', endpoint='https://example.com/c',
                description='created description', scope=scope))
            assert created.description == 'created description'
        else:
            mcps.delete_mcp(first.id)
    assert saves == [['cas-a', 'cas-b', 'cas-c'] if operation == 'create' else ['cas-b']]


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

    def observed_transaction(self):
        attempted.set()
        return real_transaction(self)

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
    from contextlib import ExitStack

    from app.backends.ms_agent import sidecar
    from app.backends.ms_agent.runtime import registry
    from ms_agent.utils.file_lock import file_lock

    scope = cas_scope
    first = mcps.list_mcps(scope)[0]
    mm, sdk_scope = mcps._mm_for(scope)
    loop = asyncio.get_running_loop()
    events = []

    async def observe(event):
        # Mirror a loop-owned metadata reader without waiting the normal 10s
        # on a regression. Every SDK and sidecar lock must already be free.
        with ExitStack() as locks:
            if mm.project_root is not None:
                locks.enter_context(file_lock(mm.project_root, timeout=0.1, directory=True))
            for path in (mm.global_settings_path, mm.global_mcp_path,
                         *([mm.project_mcp_path] if mm.project_root else []), sidecar._path()):
                locks.enter_context(file_lock(path, timeout=0.1))
            if operation == 'delete':
                assert first.name not in mm._load_scope_raw(sdk_scope)
                assert sidecar.get('mcps', first.id) is None
            else:
                updated = mcps.get_mcp(first.id)
                assert not updated.enabled and updated.description == 'committed description'
            events.append(event)

    def toggle(name, enabled):
        assert (name, enabled) == (first.name, False)
        asyncio.run_coroutine_threadsafe(observe('toggle'), loop).result(timeout=2)

    def retire():
        asyncio.run_coroutine_threadsafe(observe('retire'), loop).result(timeout=2)

    monkeypatch.setattr(registry, 'toggle_mcp', toggle)
    monkeypatch.setattr(registry, 'mark_all_stale', retire)
    if operation == 'update':
        result = await asyncio.to_thread(mcps.update_mcp, first.id, McpUpdate(
            enabled=False, description='committed description'))
        assert result == mcps.get_mcp(first.id)
    else:
        await asyncio.to_thread(mcps.delete_mcp, first.id)
    assert events == ['toggle'] + (
        ['retire'] if operation == 'delete' and sdk_scope == 'project' else [])
