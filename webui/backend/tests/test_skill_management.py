"""Public API lifecycle against real files and controlled upstream snapshots."""
import asyncio
import json
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, get_ident, local
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.backends.ms_agent import skill_management as management
from app.core.events import EventBus
from app.core.settings import settings
from ms_agent.skill.management import ManagedSource, SkillManagementError, SkillUseLease
from ms_agent.skill.management.models import SourceCollection


class Source:

    def __init__(self, root):
        self.root, self.revision, self.fail = root, 'a' * 40, False

    async def resolve(self, value):
        return ManagedSource(
            'github',
            'fixture/skills',
            'main',
            self.revision,
            url='https://github.com/fixture/skills')

    async def latest(self, source):
        if self.fail:
            raise SkillManagementError('SOURCE_UNAVAILABLE', 'Fixture offline')
        return replace(source, revision=self.revision)

    async def materialize(self, source, destination):
        shutil.copytree(self.root, destination)
        return destination

    async def aclose(self):
        pass


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(settings, 'ms_agent_llm_model', '')
    root = tmp_path / 'upstream' / 'fixture'
    root.mkdir(parents=True)
    (root / 'SKILL.md'
     ).write_text('---\nname: fixture\ndescription: Example\n---\nOriginal')
    provider = Source(root.parent)
    monkeypatch.setattr(
        'ms_agent.skill.management.service.SkillSourceProvider',
        lambda: provider)
    from app.main import create_app
    with TestClient(create_app()) as client:
        yield client, provider


def operation(client, response):
    assert response.status_code == 202, response.text
    row = response.json()['data']
    deadline = time.monotonic() + 10
    while row['status'] in ('queued', 'running'):
        assert time.monotonic() < deadline, row
        time.sleep(.01)
        row = client.get('/api/skills/operations/' + row['id']).json()['data']
    return row


def install_plan(client, scope='global'):
    preview = operation(
        client,
        client.post(
            '/api/skills/sources/inspect',
            json={
                'scope': scope,
                'source': 'https://github.com/fixture/skills'
            }))['result']
    plan = operation(
        client,
        client.post(
            '/api/skills/install-plans',
            json={
                'scope': scope,
                'source_snapshot_id': preview['id'],
                'candidate_ids': [preview['candidates'][0]['id']]
            }))['result']
    return plan


def install(client, scope='global'):
    plan = install_plan(client, scope)
    result = operation(
        client,
        client.post(
            f"/api/skills/plans/{plan['id']}/apply",
            json={'request_id': 'install'}))
    assert result['status'] == 'succeeded', result
    return next(
        s for s in client.get('/api/skills', params={
            'scope': scope
        }).json()['data'] if s['name'] == 'fixture')


def test_runtime_lease_rechecks_changed_sources_before_admission(tmp_path, monkeypatch):
    from ms_agent.config.skills_manager import SkillsConfigManager
    from ms_agent.skill.management import usage

    manager = SkillsConfigManager(str(tmp_path / 'home'))
    project = tmp_path / 'reader'
    before = tmp_path / 'before' / '.ms_agent' / 'skills'
    after = tmp_path / 'after' / '.ms-agent' / 'skills'
    manager.add_source(str(before), scope='project', project_path=str(project))
    load = manager.load_merged
    reads = []
    locked = []
    file_lock = usage.file_lock

    @contextmanager
    def checked_lock(path):
        path = Path(path)
        if path.name == 'skills.json':
            assert any(value.name == 'content-gate' for value in locked)
            assert [value for value in locked if value.name == 'skills.json'] == sorted(
                value for value in locked if value.name == 'skills.json')
        with file_lock(path):
            locked.append(path)
            try:
                yield
            finally:
                locked.pop()

    def reload(path):
        data = load(path)
        reads.append(data)
        if len(reads) == 1:
            manager.remove_source(str(before), scope='project', project_path=str(project))
            manager.add_source(str(after), scope='project', project_path=str(project))
        return data

    monkeypatch.setattr(manager, 'load_merged', reload)
    monkeypatch.setattr(usage, 'file_lock', checked_lock)
    with SkillUseLease(manager=manager, project_path=str(project)) as lease:
        assert len(reads) == 4
        assert after.resolve() in lease.trees and before.resolve() not in lease.trees
        with pytest.raises(SkillManagementError) as exc:
            with usage.skill_mutation(after):
                pass
        assert exc.value.code == 'SKILL_BUSY'
        with usage.skill_mutation(before):
            pass
    with usage.skill_mutation(after):
        pass


@pytest.mark.parametrize('entry', ['chat', 'conversation'])
@pytest.mark.parametrize('source_scope', ['global', 'project'])
@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
@pytest.mark.parametrize('ending', ['complete', 'error', 'cancel'])
def test_running_lease_protects_cross_project_sources(
        api, tmp_path, monkeypatch, entry, source_scope, internal, ending):
    from unittest.mock import AsyncMock
    from app.backends.ms_agent import chat, common, conversations, runtime
    from app.schemas.chat import ChatMessage
    from ms_agent.config.skills_manager import SkillsConfigManager

    client, provider = api
    (provider.root / 'fixture/support.py').write_text('support = True')
    p = client.post('/api/projects', json={
        'name': 'reader', 'local_path': str(tmp_path / 'reader')}).json()['data']
    q = client.post('/api/projects', json={
        'name': 'owner', 'local_path': str(tmp_path / 'owner')}).json()['data']
    q_tree = Path(q['local_path']) / internal / 'skills'
    q_tree.mkdir(parents=True)
    skill = install(client, f"project:{q['id']}")
    support = q_tree / 'fixture/support.py'
    assert support.exists()
    manager = SkillsConfigManager(common.home())
    project = common.resolve_project(p['id'])
    external = tmp_path / 'readonly' / '.agents' / 'skills'
    external.mkdir(parents=True)
    for path in (q_tree if source_scope == 'project' else q_tree / 'fixture', external):
        manager.add_source(str(path), scope=source_scope,
                           project_path=project.path if source_scope == 'project' else None)
    session = common.sm_for(project).create()
    monkeypatch.setattr(chat, '_sync_runtime_skills', lambda *args: None)
    monkeypatch.setattr(conversations.Conversation, '_history', lambda self: [])

    async def setup():
        entered = [asyncio.Event(), asyncio.Event()]
        releases = [asyncio.Event(), asyncio.Event()]
        rt = SimpleNamespace(turn_lock=runtime.RuntimeTurnLock(),
                             sink=runtime.QueueEventSink(), run_task=Mock(done=lambda: False))
        async def acquire(*args):
            await rt.turn_lock.acquire()
            return rt
        monkeypatch.setattr(chat, '_acquire_live_runtime', acquire)
        if entry == 'chat':
            async def enqueue(*args, **kwargs):
                entered[0].set()
                await releases[0].wait()
                if ending == 'error':
                    raise RuntimeError('enqueue failed')
            rt.enqueue = enqueue
            worker = asyncio.create_task(chat._start_turn(
                project, session, ChatMessage(role='user', content='run'), 'run', None))
            conversation = None
        else:
            conversation = conversations.Conversation(project, session)
            conversation.viewers = 1
            monkeypatch.setitem(conversations.conversations, session.id, conversation)
            async def prepare(request):
                return {'prompt': request['message']['content']}
            for index in range(2):
                await conversation.controller.accept(str(index), {
                    'message': {'role': 'user', 'content': str(index)}}, prepare)
            calls = []
            async def run_turn(req, prepared):
                index = len(calls)
                calls.append(index)
                entered[index].set()
                await releases[index].wait()
                if ending == 'error' and index == 1:
                    raise RuntimeError('execution failed')
                conversation.controller.append_message({'role': 'user', 'content': str(index)})
                conversation.controller.append_message({'role': 'assistant', 'content': 'done'})
                yield {'data': json.dumps({'type': 'done', 'content': ''})}
            monkeypatch.setattr(chat, 'run_turn', run_turn)
            worker = asyncio.create_task(conversation._run())
        return SimpleNamespace(entered=entered, releases=releases,
                               runtime=rt, worker=worker, conversation=conversation)

    state = client.portal.call(setup)
    try:
        client.portal.call(state.entered[0].wait)
        assert client.delete('/api/skills/' + skill['id']).status_code == 409
        assert support.read_text() == 'support = True'
        assert not (external.parent / 'skill-state').exists()
        assert not (external.parent / '.locks').exists()
        for layout in ('.ms_agent', '.ms-agent'):
            assert list((Path(project.path) / layout / 'skill-state/readers').glob('*.lease'))
        if entry == 'conversation':
            client.portal.call(state.releases[0].set)
            client.portal.call(state.entered[1].wait)
            assert client.delete('/api/skills/' + skill['id']).status_code == 409
            assert support.exists()
        async def finish():
            if ending == 'cancel':
                state.worker.cancel()
            else:
                state.releases[0 if entry == 'chat' else 1].set()
            result = await asyncio.gather(state.worker, return_exceptions=True)
            if entry == 'chat' and ending == 'complete':
                assert result[0][1] is True
                state.runtime.turn_lock.release()
            elif ending == 'cancel':
                assert isinstance(result[0], asyncio.CancelledError)
            elif entry == 'chat':
                assert isinstance(result[0], RuntimeError)
            else:
                assert state.conversation.controller.active_turn is None
        client.portal.call(finish)
        assert client.delete('/api/skills/' + skill['id']).status_code == 200
        assert not support.exists()
        assert not list((q_tree.parent / 'skill-state/readers').glob('*.lease'))
        for layout in ('.ms_agent', '.ms-agent'):
            assert not list((Path(project.path) / layout / 'skill-state/readers').glob('*.lease'))
    finally:
        async def cleanup():
            for release in state.releases:
                release.set()
            state.worker.cancel()
            await asyncio.gather(state.worker, return_exceptions=True)
            if state.runtime.turn_lock.locked():
                state.runtime.turn_lock.release()
        client.portal.call(cleanup)


def test_api_collection_preview_selection_and_individual_sources(api, monkeypatch):
    client, provider = api
    original_resolve = provider.resolve

    async def resolve(value):
        return SourceCollection('fixture/tools', value, 'Tools',
                                ['fixture/skills', '@fixture/skills'])

    async def resolve_member(identity):
        source = await original_resolve(identity)
        return replace(source, provider='modelscope', registry_id=identity)

    monkeypatch.setattr(provider, 'resolve', resolve)
    monkeypatch.setattr(provider, 'resolve_member', resolve_member, raising=False)
    preview = operation(client, client.post('/api/skills/sources/inspect', json={
        'scope': 'global',
        'source': 'https://modelscope.cn/collections/fixture/tools'
    }))['result']
    assert preview['source']['kind'] == 'collection'
    assert len(preview['candidates']) == 2
    selected = preview['candidates'][1]
    assert selected['source']['registry_id'] == '@fixture/skills'
    plan = operation(client, client.post('/api/skills/install-plans', json={
        'scope': 'global', 'source_snapshot_id': preview['id'],
        'candidate_ids': [selected['id']]
    }))['result']
    result = operation(client, client.post(
        f"/api/skills/plans/{plan['id']}/apply", json={'request_id': 'collection'}))
    assert result['status'] == 'succeeded'
    installed = client.get('/api/skills', params={'scope': 'global'}).json()['data']
    skill = next(s for s in installed if s['name'] == 'fixture')
    assert skill['installation']['source']['registry_id'] == '@fixture/skills'
    assert 'kind' not in skill['installation']['source']


def test_api_install_update_local_replace_restore_and_delete(api):
    client, source = api
    skill = install(client)
    sid = skill['id']
    assert skill['installation']['source']['revision'] == source.revision
    assert client.get(
        '/api/skills/'
        + sid).json()['data']['installation'] == skill['installation']
    path = management.service().tree(
        management.sdk_scope('global')) / 'fixture'
    (path / 'custom.md').write_text('Local notes')
    (source.root / 'fixture/SKILL.md'
     ).write_text('---\nname: fixture\ndescription: Example\n---\nUpdated')
    source.revision = 'b' * 40
    check = operation(
        client,
        client.post(
            '/api/skills/update-checks',
            json={
                'scope': 'global',
                'force': True
            }))
    assert check['result'][0]['remote_status'] == 'available'
    assert check['result'][0]['local_status'] == 'modified'
    plan = operation(client,
                     client.post(f'/api/skills/{sid}/update-plans'))['result']
    diff = client.get(
        f"/api/skills/plans/{plan['id']}/diff",
        params={
            'item_id': plan['items'][0]['id'],
            'path': 'SKILL.md'
        }).json()['data']
    assert '+Updated' in diff['diff'] and '-Original' in diff['diff']
    response = operation(
        client,
        client.post(
            f"/api/skills/plans/{plan['id']}/apply",
            json={'request_id': 'safe'}))
    assert response['result'][0]['error']['code'] == 'LOCAL_MODIFIED'
    assert (path / 'custom.md').exists()
    with SkillUseLease(
        [management.service().tree(management.sdk_scope('global'))]):
        response = operation(
            client,
            client.post(
                f"/api/skills/plans/{plan['id']}/apply",
                json={
                    'request_id': 'busy',
                    'local_changes_policy': 'replace'
                }))
        assert response['result'][0]['error']['code'] == 'SKILL_BUSY'
        assert client.delete('/api/skills/' + sid).status_code == 409
    response = operation(
        client,
        client.post(
            f"/api/skills/plans/{plan['id']}/apply",
            json={
                'request_id': 'replace',
                'local_changes_policy': 'replace'
            }))
    assert response['status'] == 'succeeded'
    assert not (path / 'custom.md').exists()
    restore = operation(
        client, client.post(f'/api/skills/{sid}/restore-plans'))['result']
    assert operation(
        client,
        client.post(
            f"/api/skills/plans/{restore['id']}/apply",
            json={'request_id': 'restore'}))['status'] == 'succeeded'
    assert (path / 'custom.md').read_text() == 'Local notes'
    source.fail = True
    check = operation(
        client,
        client.post(
            '/api/skills/update-checks',
            json={
                'scope': 'global',
                'force': True
            }))
    assert check['status'] == 'failed'
    assert client.get(
        '/api/skills', params={
            'scope': 'global'
        }).status_code == 200
    assert client.delete('/api/skills/' + sid).status_code == 200
    assert not management.service().installations(
        management.sdk_scope('global'))


def test_project_scope_and_legacy_link_api(api):
    client, source = api
    project = client.get('/api/projects').json()['data'][0]
    scope = 'project:' + project['id']
    skill = install(client, scope)
    assert skill['scope'] == scope
    assert not any(
        s['name'] == 'fixture'
        for s in client.get('/api/skills', params={
            'scope': 'global'
        }).json()['data'])
    assert client.patch(
        '/api/skills/' + skill['id'], json={
            'enabled': False
        }).json()['data']['enabled'] is False
    # A pre-existing managed directory is associated without replacing files.
    target = management.service().tree(
        management.sdk_scope('global')) / 'fixture'
    shutil.copytree(source.root / 'fixture', target)
    management._changed('global')
    legacy = next(
        s for s in client.get('/api/skills', params={
            'scope': 'global'
        }).json()['data'] if s['name'] == 'fixture')
    assert legacy['capabilities']['can_link']
    preview = operation(
        client,
        client.post(
            '/api/skills/sources/inspect',
            json={
                'scope': 'global',
                'source': 'https://github.com/fixture/skills'
            }))['result']
    plan = operation(
        client,
        client.post(
            f"/api/skills/{legacy['id']}/link-plans",
            json={
                'source_snapshot_id': preview['id'],
                'candidate_id': preview['candidates'][0]['id']
            }))['result']
    assert plan['items'][0]['changes'] == []
    assert operation(
        client,
        client.post(
            f"/api/skills/plans/{plan['id']}/apply",
            json={'request_id': 'link'}))['status'] == 'succeeded'
    assert client.get(
        '/api/skills/'
        + legacy['id']).json()['data']['capabilities']['can_update']


def test_download_does_not_block_lists_and_can_be_cancelled(api, monkeypatch):
    client, source = api

    async def slow(source, destination):
        await asyncio.sleep(30)

    monkeypatch.setattr(source, 'materialize', slow)
    row = client.post(
        '/api/skills/sources/inspect',
        json={
            'scope': 'global',
            'source': 'https://github.com/fixture/skills'
        }).json()['data']
    start = time.monotonic()
    assert client.get(
        '/api/skills', params={
            'scope': 'global'
        }).status_code == 200
    assert client.get('/api/health').status_code == 200
    assert time.monotonic() - start < 1
    cancelled = client.delete('/api/skills/operations/'
                              + row['id']).json()['data']
    assert cancelled['status'] == 'cancelled'


@pytest.fixture
def notices(monkeypatch):
    events = []
    monkeypatch.setattr(management.event_bus, 'publish', events.append)
    return events


@pytest.mark.parametrize('scope_kind', [
    'api-global', 'api-project', 'sdk-global', 'sdk-project', 'sdk-unknown',
])
def test_changed_announces_dependent_scopes(tmp_path, monkeypatch, notices, scope_kind):
    from app.backends.ms_agent.skill_change_tracker import skill_change_tracker
    from app.backends.ms_agent.skill_index import skill_index
    from ms_agent.skill.management import SkillScope

    alias = tmp_path / 'alias'
    alias.symlink_to(tmp_path, target_is_directory=True)
    projects = [
        SimpleNamespace(id='one', path=str(tmp_path)),
        SimpleNamespace(id='alias', path=str(alias)),
        SimpleNamespace(id='other', path=str(tmp_path / 'other')),
    ]
    from app.backends.ms_agent import skills

    manager = SimpleNamespace(
        list=lambda: projects,
        get=lambda pid: next((p for p in projects if p.id == pid), None),
    )
    monkeypatch.setattr(management, 'pm', lambda: manager)
    monkeypatch.setattr(management, 'home', lambda: str(tmp_path / 'home'))
    monkeypatch.setattr(skills, 'pm', lambda: manager)
    dirty, invalidate = Mock(), Mock()
    monkeypatch.setattr(skill_change_tracker, 'mark_dirty', dirty)
    monkeypatch.setattr(skill_index, 'invalidate', invalidate)
    scope, expected = {
        'api-global': ('global', ['global']),
        'api-project': ('project:one', ['project:one', 'project:alias']),
        'sdk-global': (SkillScope(), ['global']),
        'sdk-project': (SkillScope(str(tmp_path)), ['project:one', 'project:alias']),
        'sdk-unknown': (SkillScope(str(tmp_path / 'missing')), []),
    }[scope_kind]

    management._changed(scope)

    hints = {} if expected == ['global'] else {'scopes': expected}
    assert notices == [{'path': '/api/skills', 'method': 'PATCH', **hints}]
    affected = (['global', *[f'project:{p.id}' for p in projects]]
                if expected == ['global'] else expected)
    assert [call.args[0] for call in dirty.call_args_list] == affected
    assert [call.args[0] for call in invalidate.call_args_list] == affected


@pytest.mark.parametrize('scope', ['global', 'project:one'])
@pytest.mark.parametrize('kind', ['checking', 'resolving', 'preparing', 'applying'])
def test_completed_only_checks_announce_api_scope(tmp_path, monkeypatch, notices, scope, kind):
    from app.backends.ms_agent.skill_change_tracker import skill_change_tracker
    from app.backends.ms_agent.skill_index import skill_index
    from app.backends.ms_agent import skills

    alias = tmp_path / 'alias'
    alias.symlink_to(tmp_path, target_is_directory=True)
    projects = [SimpleNamespace(id='one', path=str(tmp_path)),
                SimpleNamespace(id='alias', path=str(alias)),
                SimpleNamespace(id='other', path=str(tmp_path / 'other'))]
    manager = SimpleNamespace(list=lambda: projects,
                              get=lambda pid: next((p for p in projects if p.id == pid), None))
    monkeypatch.setattr(management, 'pm', lambda: manager)
    monkeypatch.setattr(management, 'home', lambda: str(tmp_path / 'home'))
    monkeypatch.setattr(skills, 'pm', lambda: manager)
    dirty, invalidate = Mock(), Mock()
    monkeypatch.setattr(skill_change_tracker, 'mark_dirty', dirty)
    monkeypatch.setattr(skill_index, 'invalidate', invalidate)
    management._completed(scope, kind)
    expected = ['global'] if scope == 'global' else ['project:one', 'project:alias']
    hints = {} if scope == 'global' else {'scopes': expected}
    assert notices == ([{'path': '/api/skills', 'method': 'PATCH', **hints}]
                       if kind == 'checking' else [])
    dirty.assert_not_called()
    invalidate.assert_not_called()


@pytest.mark.parametrize('project_scope', [False, True])
def test_skill_crud_keeps_generic_broadcast_and_dependent_hints(api, notices, monkeypatch,
                                                              project_scope):
    from app.backends.ms_agent import skills

    client, source = api
    project = client.get('/api/projects').json()['data'][0]
    scope = 'project:' + project['id'] if project_scope else 'global'
    hints = {'scopes': [scope]} if project_scope else {}
    changed = {'path': '/api/skills', 'method': 'PATCH', **hints}
    created = client.post('/api/skills', json={
        'name': 'notice-content', 'content': 'Example', 'scope': scope,
    })
    assert created.status_code == 201, created.text
    assert notices == [changed, {'path': '/api/skills', 'method': 'POST', **hints}]
    path = '/api/skills/' + created.json()['data']['id']
    notices.clear()
    assert client.patch(path, json={'enabled': False, 'scope': 'ignored'}).status_code == 200
    assert notices == [{'path': path, 'method': 'PATCH', **hints}]
    notices.clear()
    get_skill = Mock(wraps=skills.get_skill)
    monkeypatch.setattr(skills, 'get_skill', get_skill)
    assert client.delete(path).status_code == 200
    # The existing mutation gate reads before deletion. The envelope must not
    # read again afterwards or guess a scope from the opaque sidecar id.
    assert get_skill.call_count == 1
    assert notices == [changed, {'path': path, 'method': 'DELETE'}]
    notices.clear()
    imported = client.post('/api/skills/import-path', json={
        'path': str(source.root), 'scope': scope,
    })
    assert imported.status_code == 201, imported.text
    assert notices == [changed, {
        'path': '/api/skills/import-path', 'method': 'POST', **hints,
    }]
    path = '/api/skills/' + imported.json()['data'][0]['id']
    notices.clear()
    get_skill.reset_mock()
    assert client.delete(path).status_code == 200
    assert get_skill.call_count == 1
    assert notices == [changed, {'path': path, 'method': 'DELETE', **hints}]


def _bundle_content(name):
    return json.dumps({
        'format': 'webui.skill.bundle.v1',
        'files': [
            {'path': 'uploaded/SKILL.md',
             'content': f'---\nname: {json.dumps(name)}\ndescription: Imported\n---\nNew'},
            {'path': 'uploaded/new.txt', 'content': 'New support'},
        ],
    })


def _bundle_tree_bytes(tree):
    return {path.relative_to(tree).as_posix(): path.read_bytes()
            for path in tree.rglob('*') if path.is_file()}


@pytest.mark.parametrize('directory,declared_name,incoming_name', [
    ('foo', 'bar', 'foo'),
    ('foo-bar', 'foo bar', 'foo/bar'),
    ('FOO', 'bar', 'foo'),
    ('foo bar', 'bar', 'foo-bar'),
    ('foo', None, 'foo'),
    ('foo', '', 'foo'),
])
@pytest.mark.parametrize('overwrite', [False, True])
def test_bundle_requires_overwrite_for_actual_directory_collision(
        api, directory, declared_name, incoming_name, overwrite):
    from app.backends.ms_agent import skills

    client, _ = api
    tree = management.service().tree(management.sdk_scope('global'))
    target = tree / directory
    target.mkdir(parents=True)
    if declared_name is not None:
        content = (f'---\nname: {json.dumps(declared_name)}\n'
                   'description: Original\n---\nOld' if declared_name else '# User instructions')
        (target / 'SKILL.md').write_text(content)
    (target / 'support.txt').write_bytes(b'Original\x00\xff\r\n')
    before = _bundle_tree_bytes(tree)
    response = client.post('/api/skills', json={
        'name': incoming_name, 'kind': 'bundle',
        'content': _bundle_content(incoming_name), 'overwrite': overwrite, 'scope': 'global',
    })
    if not overwrite:
        assert response.status_code == 409, response.text
        assert _bundle_tree_bytes(tree) == before
    else:
        assert response.status_code == 201, response.text
        assert response.json()['data']['name'] == incoming_name
        assert skills._dec_src(response.json()['data']['id']) == ('global', directory)
        assert not (target / 'support.txt').exists()
        assert (target / 'new.txt').read_text() == 'New support'
    assert set(tree.iterdir()) == {target}


def test_bundle_collision_does_not_clean_existing_staging(api):
    client, _ = api
    tree = management.service().tree(management.sdk_scope('global'))
    for name in ('foo', '.foo.incoming', '.foo.backup'):
        path = tree / name
        path.mkdir(parents=True)
        (path / 'support.txt').write_bytes(b'Keep\x00\xff\r\n')
    before = _bundle_tree_bytes(tree)
    response = client.post('/api/skills', json={
        'name': 'foo', 'kind': 'bundle', 'content': _bundle_content('foo'), 'scope': 'global',
        'overwrite': False,
    })
    assert response.status_code == 409, response.text
    assert _bundle_tree_bytes(tree) == before
    assert {path.name for path in tree.iterdir()} == {'foo', '.foo.incoming', '.foo.backup'}


@pytest.mark.parametrize('phase', ['incoming', 'installed'])
@pytest.mark.parametrize('failure', ['empty', 'exception'])
def test_bundle_load_failure_restores_original_directory(api, monkeypatch, phase, failure):
    from app.backends.errors import BadRequest
    from app.backends.ms_agent import skills
    from app.schemas.skill import SkillCreate
    from ms_agent.skill.loader import SkillLoader

    _client, _ = api
    tree = management.service().tree(management.sdk_scope('global'))
    target = tree / 'foo'
    target.mkdir(parents=True)
    (target / 'SKILL.md').write_text('---\nname: bar\ndescription: Original\n---\nOld')
    (target / 'support.txt').write_bytes(b'Original\x00\xff\r\n')
    before = _bundle_tree_bytes(tree)
    load = SkillLoader.load_skills
    failed_path = tree / '.foo.incoming' if phase == 'incoming' else target

    def fail_load(self, path):
        if Path(path) == failed_path:
            if failure == 'empty':
                return {}
            raise RuntimeError('Fixture load failed')
        return load(self, path)

    monkeypatch.setattr(SkillLoader, 'load_skills', fail_load)
    with pytest.raises(BadRequest if failure == 'empty' else RuntimeError):
        skills.create_skill(SkillCreate(
            name='foo', kind='bundle', content=_bundle_content('foo'),
            scope='global', overwrite=True))
    assert _bundle_tree_bytes(tree) == before
    assert set(tree.iterdir()) == {target}


@pytest.mark.parametrize('origin', ['nested', 'legacy-path', 'standard', 'external'])
@pytest.mark.parametrize('overwrite', [False, True])
def test_bundle_keeps_same_name_source_collision_semantics(api, tmp_path, monkeypatch,
                                                        origin, overwrite):
    from app.backends.ms_agent import skills
    from ms_agent.config.skills_manager import SkillsConfigManager

    client, _ = api
    tree = management.service().tree(management.sdk_scope('global'))
    source = tree / 'nested/original' if origin == 'nested' else tmp_path / origin / 'original'
    source.mkdir(parents=True)
    (source / 'SKILL.md').write_text('---\nname: foo\ndescription: Original\n---\nOld')
    (source / 'support.txt').write_bytes(b'Original\x00\xff\r\n')
    original = _bundle_tree_bytes(source)
    if origin == 'legacy-path':
        sibling = source.parent / 'sibling'
        sibling.mkdir()
        (sibling / 'SKILL.md').write_text('---\nname: sibling\ndescription: Sibling\n---\nOld')
        (sibling / 'support.txt').write_bytes(b'Sibling\x00\xff')
        SkillsConfigManager(global_dir=management.home()).add_source(str(source.parent))
    elif origin == 'standard':
        monkeypatch.setattr('ms_agent.config.skills_manager.global_standard_skills_tree',
                            lambda: source.parent)
        monkeypatch.setattr('ms_agent.skill.catalog.global_standard_skills_tree',
                            lambda: source.parent)
    elif origin == 'external':
        monkeypatch.setattr(skills, '_discovered_for_scope', lambda *_: [
            ('original', SimpleNamespace(name='foo', skill_path=str(source)), True),
        ])
    response = client.post('/api/skills', json={
        'name': 'foo', 'kind': 'bundle', 'content': _bundle_content('foo'), 'scope': 'global',
        'overwrite': overwrite,
    })
    if not overwrite or origin == 'external':
        assert response.status_code == (400 if overwrite else 409), response.text
        assert _bundle_tree_bytes(source) == original
        assert not (tree / 'foo').exists()
    else:
        assert response.status_code == 201, response.text
        destination = source if origin == 'nested' else tree / (
            'original' if origin == 'legacy-path' else 'foo')
        assert (destination / 'new.txt').read_text() == 'New support'
        assert not (destination / 'support.txt').exists()
        if origin != 'nested':
            assert _bundle_tree_bytes(source) == original
        if origin == 'legacy-path':
            assert (tree / 'sibling/support.txt').read_bytes() == b'Sibling\x00\xff'
    assert not list(tree.rglob('.*.incoming'))
    assert not list(tree.rglob('.*.backup'))


@pytest.mark.parametrize('project_disabled', [False, True])
def test_global_bundle_changes_refresh_projects_with_same_runtime_id(api, notices,
                                                                   project_disabled):
    from app.backends.ms_agent.skills import _dec_src

    client, _ = api
    first = client.get('/api/projects').json()['data'][0]
    response = client.post('/api/projects', json={'name': 'other', 'memory_enabled': False})
    assert response.status_code == 201, response.text
    other = response.json()['data']
    project_scopes = ['project:' + p['id'] for p in (first, other)]
    scopes = ['global', *project_scopes]
    content = json.dumps({
        'format': 'webui.skill.bundle.v1',
        'files': [{
            'path': 'shared/SKILL.md',
            'content': '---\nname: shared\ndescription: Shared fixture\n---\nBody',
        }],
    })
    paths = {}
    for scope in scopes:
        notices.clear()
        response = client.post('/api/skills', json={
            'name': 'shared', 'kind': 'bundle', 'content': content, 'scope': scope,
        })
        assert response.status_code == 201, response.text
        row = response.json()['data']
        assert row['origin'] == 'managed'
        assert _dec_src(row['id']) == (scope, 'shared')
        paths[scope] = '/api/skills/' + row['id']
        hints = {} if scope == 'global' else {'scopes': [scope]}
        assert notices == [
            {'path': '/api/skills', 'method': 'PATCH', **hints},
            {'path': '/api/skills', 'method': 'POST', **hints},
        ]

    def assert_enabled(expected):
        for scope, enabled in zip(scopes, expected):
            response = client.get(paths[scope])
            assert response.status_code == 200, response.text
            assert response.json()['data']['enabled'] is enabled
            rows = client.get('/api/skills', params={'scope': scope}).json()['data']
            row = next(s for s in rows if s['name'] == 'shared')
            assert row['enabled'] is enabled

    # Same-ID project Skills must remain isolated from other project toggles.
    assert_enabled([True, True, True])
    project_scope = project_scopes[0]
    project_path = paths[project_scope]
    for enabled in (False, True, not project_disabled):
        notices.clear()
        response = client.patch(project_path, json={'enabled': enabled})
        assert response.status_code == 200, response.text
        assert notices == [{
            'path': project_path, 'method': 'PATCH', 'scopes': [project_scope],
        }]
        assert_enabled([True, enabled, True])

    global_path = paths['global']
    for enabled in (False, True, False):
        notices.clear()
        response = client.patch(global_path, json={'enabled': enabled})
        assert response.status_code == 200, response.text
        assert notices == [{'path': global_path, 'method': 'PATCH'}]
        assert_enabled([enabled, enabled and not project_disabled, enabled])

    # Deleting a global disable must preserve any project-local disable.
    notices.clear()
    response = client.delete(global_path)
    assert response.status_code == 200, response.text
    assert notices == [
        {'path': '/api/skills', 'method': 'PATCH'},
        {'path': global_path, 'method': 'DELETE'},
    ]
    assert client.get(global_path).status_code == 404
    for scope, enabled in zip(project_scopes, [not project_disabled, True]):
        response = client.get(paths[scope])
        assert response.status_code == 200, response.text
        assert response.json()['data']['enabled'] is enabled
        rows = client.get('/api/skills', params={'scope': scope}).json()['data']
        assert next(s for s in rows if s['name'] == 'shared')['enabled'] is enabled


@pytest.mark.parametrize('project_scope', [False, True])
def test_async_install_announces_dependent_scopes(api, notices, project_scope):
    client, _ = api
    project = client.get('/api/projects').json()['data'][0]
    scope = 'project:' + project['id'] if project_scope else 'global'
    row = install(client, scope)
    assert row['scope'] == scope
    hints = {'scopes': [scope]} if project_scope else {}
    assert notices == [{'path': '/api/skills', 'method': 'PATCH', **hints}]


@pytest.mark.parametrize('project_scope', [False, True])
def test_mcp_writes_announce_response_body_or_decoded_id_scope(api, notices, monkeypatch,
                                                            project_scope):
    from app.backends.ms_agent import mcps

    client, _ = api
    project = client.get('/api/projects').json()['data'][0]
    scope = 'project:' + project['id'] if project_scope else 'global'
    created = client.post('/api/mcps', json={
        'name': 'notice/工具:one', 'transport': 'sse',
        'endpoint': 'https://example.com/sse', 'scope': scope,
    })
    assert created.status_code == 201, created.text
    assert notices == [{'path': '/api/mcps', 'method': 'POST', 'scopes': [scope]}]
    path = '/api/mcps/' + created.json()['data']['id']
    notices.clear()
    assert client.patch(path, json={'enabled': False, 'scope': 'ignored'}).status_code == 200
    assert notices == [{'path': path, 'method': 'PATCH', 'scopes': [scope]}]

    async def reconnect(mcp_id):
        return {'scheduled': 1}

    monkeypatch.setattr(mcps, 'reconnect', reconnect)
    notices.clear()
    assert client.post(path + '/reconnect').status_code == 200
    assert notices == [{'path': path + '/reconnect', 'method': 'POST', 'scopes': [scope]}]
    notices.clear()
    get_mcp = Mock(wraps=mcps.get_mcp)
    monkeypatch.setattr(mcps, 'get_mcp', get_mcp)
    assert client.delete(path).status_code == 200
    get_mcp.assert_not_called()
    assert notices == [{'path': path, 'method': 'DELETE', 'scopes': [scope]}]
    for servers in ([{
        'name': 'replacement', 'transport': 'sse',
        'endpoint': 'https://example.com/replaced', 'scope': scope,
    }], []):
        notices.clear()
        replaced = client.put('/api/mcps', json={'scope': scope, 'servers': servers})
        assert replaced.status_code == 200, replaced.text
        assert notices == [{'path': '/api/mcps', 'method': 'PUT', 'scopes': [scope]}]


@pytest.mark.parametrize('method,path,status', [
    ('POST', '/api/skills/sources/inspect', 202),
    ('POST', '/api/skills/plans/plan-id/apply', 202),
    ('GET', '/api/skills/operations/operation-id', 200),
    ('DELETE', '/api/skills/operations/operation-id', 200),
    ('PATCH', '/api/skills/skill-id', 409),
    ('POST', '/api/mcps', 401),
    ('POST', '/api/mcps', 503),
    ('GET', '/api/skills', 200),
    ('POST', '/api/presence', 200),
    ('POST', '/api/chat/inputs', 200),
    ('POST', '/api/recovery/default-project', 200),
    ('POST', '/api/events', 200),
])
@pytest.mark.asyncio
async def test_envelope_keeps_broadcast_exclusions(notices, method, path, status):
    from fastapi import Request
    from app.core.envelope import _broadcast_change

    request = Request({'type': 'http', 'method': method, 'path': path, 'headers': []})
    await _broadcast_change(request, status, {'scope': 'global'})
    assert notices == []


@pytest.mark.asyncio
async def test_nonresource_broadcast_payload_is_unchanged(notices):
    from fastapi import Request
    from app.core.envelope import _broadcast_change

    path = '/api/projects/project-id'
    request = Request({'type': 'http', 'method': 'PATCH', 'path': path, 'headers': []})
    await _broadcast_change(request, 200, {'scope': 'global'})
    assert notices == [{'path': path, 'method': 'PATCH'}]


@pytest.mark.parametrize('query,scope', [
    (b'', 'global'),
    (b'scope=project%3Aproject-id', 'project:project-id'),
])
@pytest.mark.asyncio
async def test_instruction_broadcast_preserves_scope(notices, query, scope):
    from fastapi import Request
    from app.core.envelope import _broadcast_change

    path = '/api/instructions'
    request = Request({
        'type': 'http', 'method': 'PUT', 'path': path,
        'headers': [], 'query_string': query,
    })
    await _broadcast_change(request, 200, {'content': 'updated'})
    assert notices == [{'path': path, 'method': 'PUT', 'scopes': [scope]}]


@pytest.mark.parametrize('max_queue,b_event_count', [
    (128, 128),  # Project A is lost when 128 project B notices arrive.
    (128, 385),  # Repeated overflow must not evict the resync marker.
    (128, 513),
    (2, 9),
    (1, 1),  # Only the resync marker fits, not the latest scoped notice.
    (1, 5),
])
@pytest.mark.asyncio
async def test_event_bus_overflow_resyncs_paused_scope_subscriber(max_queue,
                                                                 b_event_count):
    bus = EventBus() if max_queue == 128 else EventBus(max_queue=max_queue)
    subscriber = bus.subscribe()
    waiting = asyncio.create_task(anext(subscriber))
    await asyncio.sleep(0)  # Start subscription before publishing, then pause it.
    try:
        ready = {'path': '/api/projects', 'method': 'PATCH'}
        bus.publish(ready)
        assert await asyncio.wait_for(waiting, 1) == ready
        assert bus.subscriber_count == 1
        bus.publish({
            'path': '/api/skills', 'method': 'PATCH', 'scopes': ['project:A'],
        })
        for index in range(b_event_count):
            latest = {
                'path': f'/api/skills/skill-{index}', 'method': 'PATCH',
                'scopes': ['project:B'],
            }
            bus.publish(latest)

        assert await asyncio.wait_for(anext(subscriber), 1) == {
            'path': '/api/events/resync', 'method': 'RESYNC',
        }
        if max_queue > 1:
            for _ in range(max_queue - 1):
                event = await asyncio.wait_for(anext(subscriber), 1)
                assert event['scopes'] == ['project:B']
                if event == latest:
                    break
            else:
                pytest.fail('Latest scoped notice was not retained within capacity')

        # Resuming does not require a reconnect; normal delivery continues.
        bus.publish(ready)
        assert await asyncio.wait_for(anext(subscriber), 1) == ready
    finally:
        if not waiting.done():
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        await subscriber.aclose()
    assert bus.subscriber_count == 0


@pytest.mark.parametrize('max_queue', [1, 128])
@pytest.mark.asyncio
async def test_event_bus_keeps_scoped_notices_in_order_without_overflow(max_queue):
    bus = EventBus(max_queue=max_queue)
    subscriber = bus.subscribe()
    waiting = asyncio.create_task(anext(subscriber))
    await asyncio.sleep(0)
    try:
        events = [
            {'path': '/api/skills', 'method': 'PATCH', 'scopes': [f'project:{index}']}
            for index in range(max_queue)
        ]
        for event in events:
            bus.publish(event)
        assert await asyncio.wait_for(waiting, 1) == events[0]
        for event in events[1:]:
            assert await asyncio.wait_for(anext(subscriber), 1) == event
    finally:
        if not waiting.done():
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        await subscriber.aclose()
    assert bus.subscriber_count == 0


@pytest.mark.parametrize('max_queue', [1, 2, 128])
@pytest.mark.asyncio
async def test_event_bus_threaded_overflow_runs_on_subscriber_loop(monkeypatch, max_queue):
    bus = EventBus(max_queue=max_queue)
    subscriber = bus.subscribe()
    waiting = asyncio.create_task(anext(subscriber))
    await asyncio.sleep(0)
    owner_thread = get_ident()
    queue = next(iter(bus._subscribers))
    queue_threads = []
    for name in ('put_nowait', 'get_nowait'):
        original = getattr(queue, name)

        def checked(*args, original=original):
            queue_threads.append(get_ident())
            return original(*args)

        monkeypatch.setattr(queue, name, checked)
    try:
        ready = {'path': '/api/projects', 'method': 'PATCH'}
        bus.publish(ready)
        assert await asyncio.wait_for(waiting, 1) == ready
        barrier = Barrier(4)

        def publish_many(worker):
            barrier.wait(timeout=5)
            for index in range(max_queue * 3):
                bus.publish({
                    'path': f'/api/skills/{worker}-{index}', 'method': 'PATCH',
                    'scopes': [f'project:{worker}'],
                })

        await asyncio.wait_for(asyncio.gather(*(
            asyncio.to_thread(publish_many, worker) for worker in range(4)
        )), 10)
        # Flush every cross-thread delivery before inspecting the paused queue.
        flushed = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(flushed.set_result, None)
        await flushed
        assert set(queue_threads) == {owner_thread}
        assert queue.qsize() <= max_queue
        assert await asyncio.wait_for(anext(subscriber), 1) == {
            'path': '/api/events/resync', 'method': 'RESYNC',
        }
        while not queue.empty():
            assert (await anext(subscriber))['method'] == 'PATCH'
        await asyncio.to_thread(bus.publish, ready)
        assert await asyncio.wait_for(anext(subscriber), 1) == ready
    finally:
        if not waiting.done():
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        await subscriber.aclose()
    assert bus.subscriber_count == 0


@pytest.mark.asyncio
async def test_event_bus_threaded_publish_wakes_waiter_in_debug_mode():
    bus = EventBus(max_queue=1)
    subscriber = bus.subscribe()
    loop = asyncio.get_running_loop()
    was_debug = loop.get_debug()
    loop.set_debug(True)
    waiting = asyncio.create_task(anext(subscriber))
    await asyncio.sleep(0)
    try:
        event = {'path': '/api/skills', 'method': 'PATCH'}
        await asyncio.to_thread(bus.publish, event)
        assert await asyncio.wait_for(waiting, 1) == event
    finally:
        if not waiting.done():
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        await subscriber.aclose()
        loop.set_debug(was_debug)
    assert bus.subscriber_count == 0


@pytest.mark.asyncio
async def test_event_stream_registers_before_ready_and_closes_without_change(monkeypatch):
    from app.api import events as events_api

    bus = EventBus(max_queue=1)
    monkeypatch.setattr(events_api, 'event_bus', bus)
    response = await events_api.events()
    assert bus.subscriber_count == 0  # An unconsumed response owns no subscription.
    await response.body_iterator.aclose()
    assert bus.subscriber_count == 0
    response = await events_api.events()
    try:
        assert await anext(response.body_iterator) == {'event': 'ready', 'data': '{}'}
        assert bus.subscriber_count == 1
        event = {'path': '/api/skills', 'method': 'PATCH', 'scopes': ['project:A']}
        await asyncio.to_thread(bus.publish, event)
        assert await asyncio.wait_for(anext(response.body_iterator), 1) == {
            'event': 'change', 'data': json.dumps(event),
        }
    finally:
        await response.body_iterator.aclose()
    assert bus.subscriber_count == 0
    # Closing while paused at ready must not depend on consuming a change.
    response = await events_api.events()
    assert await anext(response.body_iterator) == {'event': 'ready', 'data': '{}'}
    await response.body_iterator.aclose()
    await response.body_iterator.aclose()
    assert bus.subscriber_count == 0


@pytest.mark.parametrize('stage,exit_kind', [
    ('headers', 'disconnect'), ('headers', 'cancel'), ('headers', 'send-error'),
    ('ready', 'disconnect'), ('ready', 'cancel'), ('ready', 'send-error'),
    ('ready', 'timeout'), ('change', 'disconnect'), ('change', 'cancel'),
    ('change', 'send-error'), ('waiting', 'disconnect'), ('waiting', 'cancel'),
])
@pytest.mark.asyncio
async def test_event_stream_releases_subscription_on_transport_exit(monkeypatch, stage,
                                                                   exit_kind):
    from app.api import events as events_api
    from sse_starlette.sse import SendTimeoutError

    bus = EventBus()
    monkeypatch.setattr(events_api, 'event_bus', bus)
    response = await events_api.events()
    if exit_kind == 'timeout':
        response.send_timeout = .01
    entered, disconnected, blocked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    event = {'path': '/api/skills', 'method': 'PATCH'}

    async def send(message):
        is_header = message['type'] == 'http.response.start'
        body = message.get('body', b'')
        is_ready = b'event: ready\n' in body
        is_change = b'event: change\n' in body
        if is_ready:
            assert bus.subscriber_count == 1
            if stage == 'change':
                # Publish while the generator is paused at ready, as an external
                # caller can do before the browser starts consuming changes.
                await asyncio.to_thread(bus.publish, event)
        if is_change:
            assert body == f'event: change\ndata: {json.dumps(event)}\n\n'.encode()
        if ((stage == 'headers' and is_header)
                or (stage in ('ready', 'waiting') and is_ready)
                or (stage == 'change' and is_change)):
            assert bus.subscriber_count == (0 if stage == 'headers' else 1)
            entered.set()
            if exit_kind == 'send-error':
                raise OSError('Fixture connection closed')
            if stage != 'waiting':
                await blocked.wait()

    async def receive():
        await disconnected.wait()
        return {'type': 'http.disconnect'}

    task = asyncio.create_task(response({'type': 'http'}, receive, send))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if exit_kind == 'cancel':
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        elif exit_kind in ('send-error', 'timeout'):
            error = OSError if exit_kind == 'send-error' else SendTimeoutError
            with pytest.raises(error):
                await asyncio.wait_for(task, 1)
        else:
            disconnected.set()
            await asyncio.wait_for(task, 1)
        assert bus.subscriber_count == 0
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await response.body_iterator.aclose()


@pytest.mark.asyncio
async def test_skill_thread_pool_import_delete_preserves_resync(api, monkeypatch):
    from app.core import events as core_events

    client, source = api
    bus = EventBus(max_queue=1)
    monkeypatch.setattr(management, 'event_bus', bus)
    monkeypatch.setattr(core_events, 'event_bus', bus)
    with bus.subscription() as queue:
        imported = await asyncio.to_thread(client.post, '/api/skills/import-path', json={
            'path': str(source.root), 'scope': 'global',
        })
        assert imported.status_code == 201, imported.text
        assert await asyncio.wait_for(queue.get(), 1) == {
            'path': '/api/events/resync', 'method': 'RESYNC',
        }
        path = '/api/skills/' + imported.json()['data'][0]['id']
        assert (await asyncio.to_thread(client.get, path)).status_code == 200
        deleted = await asyncio.to_thread(client.delete, path)
        assert deleted.status_code == 200, deleted.text
        assert await asyncio.wait_for(queue.get(), 1) == {
            'path': '/api/events/resync', 'method': 'RESYNC',
        }
        assert (await asyncio.to_thread(client.get, path)).status_code == 404
    assert bus.subscriber_count == 0


@pytest.mark.asyncio
async def test_event_bus_drops_scheduled_delivery_after_unregistration():
    bus = EventBus(max_queue=1)
    with bus.subscription() as queue:
        # Block this loop only until publish returns, so its callback is pending
        # when the subscription exits (no sleeps or timing-dependent races).
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(bus.publish, {'method': 'PATCH'}).result(timeout=1)
    assert bus.subscriber_count == 0
    flushed = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(flushed.set_result, None)
    await flushed
    assert queue.empty()


@pytest.mark.parametrize('vanished_after_validation', [False, True])
def test_missing_project_never_becomes_global_scope(tmp_path, monkeypatch,
                                                  vanished_after_validation):
    from app.backends.errors import BadRequest
    from app.backends.ms_agent import skills

    project = SimpleNamespace(id='gone', path=str(tmp_path))
    get = Mock(side_effect=[project, None] if vanished_after_validation else [None])
    monkeypatch.setattr(skills, 'pm', lambda: SimpleNamespace(get=get))
    scope_type = Mock(wraps=management.SkillScope)
    monkeypatch.setattr(management, 'SkillScope', scope_type)
    with pytest.raises(BadRequest, match='Project not found'):
        management.sdk_scope('project:gone')
    scope_type.assert_not_called()


@pytest.mark.parametrize('action', ['import', 'delete'])
@pytest.mark.parametrize('scope_kind', ['global', 'project'])
def test_committed_legacy_mutation_survives_corrupt_install_metadata(
        api, notices, monkeypatch, action, scope_kind):
    from app.backends.ms_agent import skills

    warning = Mock()
    monkeypatch.setattr(management.logger, 'warning', warning)
    monkeypatch.setattr(skills.logger, 'warning', warning)
    client, source = api
    project = client.get('/api/projects').json()['data'][0]
    scope = 'global' if scope_kind == 'global' else 'project:' + project['id']
    sdk = management.sdk_scope(scope)
    tree = management.service().tree(sdk)
    if action == 'delete':
        imported = client.post('/api/skills/import-path', json={
            'path': str(source.root), 'scope': scope,
        })
        assert imported.status_code == 201, imported.text
        sid = imported.json()['data'][0]['id']
    tree.parent.mkdir(parents=True, exist_ok=True)
    metadata = tree.parent / 'skill-installs.json'
    metadata.write_text('{corrupt')
    notices.clear()
    if action == 'import':
        response = client.post('/api/skills/import-path', json={
            'path': str(source.root), 'scope': scope,
        })
        assert response.status_code == 201, response.text
        assert (tree / 'fixture/SKILL.md').exists()
    else:
        response = client.delete('/api/skills/' + sid)
        assert response.status_code == 200, response.text
        assert not (tree / 'fixture').exists()
    hints = {} if scope == 'global' else {'scopes': [scope]}
    assert notices[0] == {'path': '/api/skills', 'method': 'PATCH', **hints}
    assert metadata.read_text() == '{corrupt'
    assert any('committed but installation metadata' in call.args[0]
               for call in warning.call_args_list)


@pytest.mark.parametrize('path_content', [False, True])
def test_final_legacy_notification_releases_gate_and_keeps_resolved_scope(
        api, monkeypatch, path_content):
    from ms_agent.skill.management.usage import skill_mutation

    client, source = api
    project = client.get('/api/projects').json()['data'][0]
    scope = 'project:' + project['id']
    sdk = management.sdk_scope(scope)
    tree = management.service().tree(sdk)
    seen = []

    def changed(value):
        assert value == sdk
        # A separate thread must be able to acquire the gate at notification.
        def acquire():
            with skill_mutation(tree):
                return True
        with ThreadPoolExecutor(max_workers=1) as executor:
            assert executor.submit(acquire).result(timeout=2)
        seen.append(value)

    monkeypatch.setattr(management, '_changed', changed)
    response = client.post('/api/skills', json={
        'name': 'released', 'content': str(source.root) if path_content else 'Body',
        'scope': scope,
    })
    assert response.status_code == 201, response.text
    assert seen == [sdk]


@pytest.mark.asyncio
async def test_event_bus_cancelled_waiter_unregisters():
    bus = EventBus()
    subscriber = bus.subscribe()
    waiting = asyncio.create_task(anext(subscriber))
    await asyncio.sleep(0)
    assert bus.subscriber_count == 1
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert bus.subscriber_count == 0
    await subscriber.aclose()


def test_skill_scope_read_retries_configuration_with_input_ancestors(tmp_path, monkeypatch):
    from ms_agent.config.skills_manager import SkillsConfigManager
    from ms_agent.skill.management import usage

    home_dir = tmp_path / 'm-home'
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    manager = SkillsConfigManager(str(home_dir))
    input_tree = tmp_path / 'a-input/.ms_agent/skills'
    configured_tree = tmp_path / 'z-config/.ms-agent/skills'
    ordinary_tree = tmp_path / 'ordinary/skills'
    for tree in (input_tree, configured_tree, ordinary_tree):
        tree.mkdir(parents=True)
    calls = []
    original_read = usage.skill_read

    @contextmanager
    def changed_configuration(trees):
        calls.append(set(trees))
        with original_read(trees):
            if len(calls) == 1:
                manager.add_source(str(configured_tree))
            yield

    monkeypatch.setattr(usage, 'skill_read', changed_configuration)
    # A one-shot iterable must survive the retry; ordinary sources stay ungated.
    with usage.skill_scope_read(manager, input_paths=iter([
            input_tree / 'nested/fixture', ordinary_tree])) as current:
        assert str(configured_tree) in current['sources']
    expected = {home_dir / 'skills', input_tree}
    assert calls == [expected, expected | {configured_tree}]
    assert not (ordinary_tree.parent / 'skill-state').exists()
    assert not (ordinary_tree.parent / '.locks').exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['operations', 'services'])
@pytest.mark.parametrize('cancellations', [1, 3])
async def test_shutdown_joins_operations_and_providers_after_cancellation(
        tmp_path, monkeypatch, stage, cancellations):
    from ms_agent.skill.management import SkillManagementService
    from ms_agent.skill.management.operations import SkillOperations

    entered, release = asyncio.Event(), asyncio.Event()
    finished, closed = [], []

    async def work():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await release.wait()
            finished.append('operation')

    async def close_provider():
        if stage == 'services':
            entered.set()
            await release.wait()
        else:
            assert finished == ['operation']
        closed.append(True)

    service = SkillManagementService(
        str(tmp_path / 'home'), provider=SimpleNamespace(aclose=close_provider))
    registry = SkillOperations(tmp_path / 'operations')
    monkeypatch.setattr(management, '_operations', {'home': registry})
    monkeypatch.setattr(management, '_services', {'home': service})
    if stage == 'operations':
        row = registry.submit('checking', 'global', work)
        await asyncio.wait_for(entered.wait(), 5)
    shutdown = asyncio.create_task(management.shutdown())
    try:
        if stage == 'services':
            await asyncio.wait_for(entered.wait(), 5)
        else:
            for _ in range(3):
                await asyncio.sleep(0)
        for _ in range(cancellations):
            shutdown.cancel()
            await asyncio.sleep(0)
        assert not shutdown.done() and not closed
        assert management._services and management._operations
    finally:
        release.set()
        result, = await asyncio.gather(shutdown, return_exceptions=True)
        await registry.aclose()
        await service.aclose()
    assert isinstance(result, asyncio.CancelledError), result
    assert closed == [True]
    assert management._services == {} and management._operations == {}
    if stage == 'operations':
        assert registry.get(row['id'])['status'] == 'cancelled'
        assert not registry.tasks and finished == ['operation']


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['operations', 'services'])
@pytest.mark.parametrize('error_type', [PermissionError, asyncio.CancelledError])
async def test_shutdown_closes_every_manager_before_propagating_a_failure(
        tmp_path, monkeypatch, stage, error_type):
    from ms_agent.skill.management import SkillManagementService
    from ms_agent.skill.management.operations import SkillOperations

    closed = []
    error = error_type('owned cleanup failed')

    async def failing():
        closed.append('failed')
        raise error

    async def healthy():
        closed.append('healthy')

    async def provider():
        closed.append('provider')

    service = SkillManagementService(
        str(tmp_path / 'home'), provider=SimpleNamespace(aclose=provider))
    registry = SkillOperations(tmp_path / 'operations')
    failing_manager = SimpleNamespace(aclose=failing)
    healthy_manager = SimpleNamespace(aclose=healthy)
    monkeypatch.setattr(management, '_operations', {
        'first': failing_manager, 'second': healthy_manager,
    } if stage == 'operations' else {'home': registry})
    monkeypatch.setattr(management, '_services', {
        **({'first': failing_manager, 'second': healthy_manager}
           if stage == 'services' else {}), 'home': service,
    })
    try:
        with pytest.raises(error_type) as caught:
            await management.shutdown()
        if error_type is PermissionError:
            assert str(caught.value) == 'owned cleanup failed'
        assert set(closed) == {'failed', 'healthy', 'provider'}
        assert management._services == {} and management._operations == {}
    finally:
        await registry.aclose()
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['operations', 'services'])
async def test_shutdown_keeps_cleanup_errors_when_another_manager_is_cancelled(
        monkeypatch, stage):
    closed = []

    async def cancelled():
        closed.append('cancelled')
        raise asyncio.CancelledError

    async def failed():
        closed.append('failed')
        raise PermissionError('Cannot close provider')

    async def healthy():
        closed.append('healthy')

    managers = {
        'first': SimpleNamespace(aclose=cancelled),
        'second': SimpleNamespace(aclose=failed),
        'third': SimpleNamespace(aclose=healthy),
    }
    monkeypatch.setattr(management, '_operations',
                        managers if stage == 'operations' else {})
    monkeypatch.setattr(management, '_services',
                        managers if stage == 'services' else {})
    with pytest.raises(PermissionError, match='Cannot close provider'):
        await management.shutdown()
    assert closed == ['cancelled', 'failed', 'healthy']
    assert management._services == {} and management._operations == {}


@pytest.mark.parametrize('project_scope', [False, True])
@pytest.mark.parametrize('layout', ['.ms_agent', '.ms-agent'])
@pytest.mark.parametrize('path_content', [False, True])
def test_legacy_path_import_gates_input_before_config_and_index(
        api, tmp_path, monkeypatch, project_scope, layout, path_content):
    import ms_agent.config.skills_manager as config_module
    from ms_agent.skill.management import usage

    client, source = api
    project = client.get('/api/projects').json()['data'][0]
    scope = 'project:' + project['id'] if project_scope else 'global'
    sdk = management.sdk_scope(scope)
    manager = config_module.SkillsConfigManager(global_dir=management.home())
    input_tree = tmp_path / 'a-input' / layout / 'skills'
    shutil.copytree(source.root, input_tree)
    configured_tree = tmp_path / 'z-config/.ms_agent/skills'
    configured_tree.mkdir(parents=True)
    manager.add_source(str(configured_tree),
                       scope='project' if project_scope else 'global',
                       project_path=sdk.project_path)
    candidate = input_tree / 'fixture'
    if layout == '.ms-agent':
        alias = tmp_path / 'input-alias'
        alias.symlink_to(candidate, target_is_directory=True)
        candidate = alias
    expected_trees = usage.scope_skill_trees(manager, [], sdk.project_path)
    expected_gates = {usage._gate(tree.resolve()) for tree in
                      expected_trees | {input_tree, configured_tree}}
    held = local()
    admissions = []
    original_lock = usage.file_lock

    @contextmanager
    def ordered_lock(resource, *args, **kwargs):
        path = Path(resource).resolve()
        if not hasattr(held, 'paths'):
            held.paths, held.gates = {}, []
        if path.name == 'content-gate' and path not in held.paths:
            assert not any(p.name == 'skills.json' for p in held.paths), (
                'A new managed gate was acquired after a configuration lock')
            held.gates.append(path)
        if path.name == 'skills.json' and not any(
                p.name == 'skills.json' for p in held.paths):
            assert held.gates == sorted(held.gates)
            assert expected_gates <= set(held.gates)
            admissions.append(tuple(held.gates))
        with original_lock(resource, *args, **kwargs):
            held.paths[path] = held.paths.get(path, 0) + 1
            try:
                yield
            finally:
                held.paths[path] -= 1
                if not held.paths[path]:
                    del held.paths[path]
                if not held.paths:
                    held.gates.clear()

    monkeypatch.setattr(usage, 'file_lock', ordered_lock)
    monkeypatch.setattr(config_module, 'file_lock', ordered_lock)
    # No source registration points at the input: it must be admitted explicitly.
    value = '  ' + str(candidate) + '  '
    response = client.post('/api/skills' if path_content else '/api/skills/import-path',
                           json=({'name': 'fixture', 'content': value, 'scope': scope}
                                 if path_content else {'path': value, 'scope': scope}))
    assert response.status_code == 201, response.text
    assert admissions and admissions[0] == tuple(sorted(expected_gates))
    tree = management.service().tree(sdk)
    assert (tree / 'fixture/SKILL.md').read_text() == (
        input_tree / 'fixture/SKILL.md').read_text()
    row = response.json()['data'] if path_content else response.json()['data'][0]
    assert row['scope'] == scope and row['origin'] == 'managed'


@pytest.mark.parametrize('path_content', [False, True])
def test_legacy_path_import_cannot_recreate_deleted_project(
        api, monkeypatch, path_content):
    from app.backends.ms_agent.common import pm

    client, source = api
    project = client.post('/api/projects', json={
        'name': 'legacy-import-delete',
    }).json()['data']
    scope = 'project:' + project['id']
    project_path = Path(project['local_path'])
    entered, release = Event(), Event()
    resolve_scope = management.sdk_scope

    def paused(value):
        sdk = resolve_scope(value)
        if value == scope:
            entered.set()
            assert release.wait(5)
        return sdk

    monkeypatch.setattr(management, 'sdk_scope', paused)
    endpoint = '/api/skills' if path_content else '/api/skills/import-path'
    body = ({'name': 'fixture', 'content': str(source.root), 'scope': scope}
            if path_content else {'path': str(source.root), 'scope': scope})
    with ThreadPoolExecutor(max_workers=1) as pool:
        importing = pool.submit(client.post, endpoint, json=body)
        try:
            assert entered.wait(5)
            deleted = client.delete('/api/projects/' + project['id'])
            assert deleted.status_code == 200, deleted.text
            assert pm().get(project['id']) is None
            assert not project_path.exists()
        finally:
            release.set()
        response = importing.result(5)
    assert not project_path.exists(), 'Import gates resurrected the deleted project'
    assert response.status_code == 409, response.text
    assert 'The project no longer exists.' in response.text
    assert (source.root / 'fixture/SKILL.md').exists()


@pytest.mark.parametrize('path_content', [False, True])
def test_legacy_path_import_holds_project_lifecycle_through_copy(
        api, monkeypatch, path_content):
    from app.backends.ms_agent import skills
    from ms_agent.utils.file_lock import file_lock

    client, source = api
    project = client.post('/api/projects', json={
        'name': 'legacy-import-admission',
    }).json()['data']
    scope = 'project:' + project['id']
    copy_tree = skills._copy_skill_tree
    copied = []

    def acquire():
        try:
            with file_lock(Path(management.home()) / 'project-skill-lifecycle',
                           timeout=0):
                return True
        except TimeoutError:
            return False

    with ThreadPoolExecutor(max_workers=1) as pool:
        def checked_copy(*args, **kwargs):
            assert not pool.submit(acquire).result(5)
            copied.append(args[0])
            return copy_tree(*args, **kwargs)

        monkeypatch.setattr(skills, '_copy_skill_tree', checked_copy)
        response = client.post(
            '/api/skills' if path_content else '/api/skills/import-path',
            json=({'name': 'fixture', 'content': str(source.root), 'scope': scope}
                  if path_content else {'path': str(source.root), 'scope': scope}))
        assert response.status_code == 201, response.text
        assert copied == [source.root / 'fixture']
        assert pool.submit(acquire).result(5)
    assert (Path(project['local_path']) / '.ms_agent/skills/fixture/SKILL.md'
            ).read_text() == (source.root / 'fixture/SKILL.md').read_text()


@pytest.mark.parametrize('path_content', [False, True])
@pytest.mark.parametrize('cleanup_error', [False, True])
def test_committed_legacy_import_survives_notification_failure(
        api, monkeypatch, path_content, cleanup_error):
    client, source = api
    sdk = management.sdk_scope('global')
    changed = Mock(side_effect=RuntimeError('Fixture notification failed'))
    warning = Mock()
    monkeypatch.setattr(management, '_changed', changed)
    monkeypatch.setattr(management.logger, 'warning', warning)
    if cleanup_error:
        monkeypatch.setattr(management.service(), 'invalidate_local',
                            Mock(side_effect=RuntimeError('Fixture metadata failed')))
    response = client.post('/api/skills' if path_content else '/api/skills/import-path',
                           json=({'name': 'fixture', 'content': str(source.root),
                                  'scope': 'global'} if path_content else {
                                      'path': str(source.root), 'scope': 'global'}))
    assert response.status_code == 201, response.text
    changed.assert_called_once_with(sdk)
    assert any('committed but change notification' in call.args[0]
               and call.kwargs.get('exc_info') is True
               for call in warning.call_args_list)
    assert (management.service().tree(sdk) / 'fixture/SKILL.md').exists()
    row = response.json()['data'] if path_content else response.json()['data'][0]
    assert client.get('/api/skills/' + row['id']).status_code == 200


@pytest.mark.parametrize('path_content', [False, True])
@pytest.mark.parametrize('sdk_error', [False, True])
def test_failed_legacy_import_still_propagates_without_notification(
        api, monkeypatch, path_content, sdk_error):
    from fastapi import HTTPException
    from app.backends.ms_agent import skills
    from app.schemas.skill import SkillCreate, SkillPathImport

    _client, source = api
    error = (SkillManagementError('SOURCE_UNAVAILABLE', 'Fixture copy failed')
             if sdk_error else RuntimeError('Fixture copy failed'))
    changed, cleanup = Mock(), Mock()
    monkeypatch.setattr(management, '_changed', changed)
    monkeypatch.setattr(management.service(), 'invalidate_local', cleanup)
    monkeypatch.setattr(skills, '_copy_skill_tree', Mock(side_effect=error))
    with pytest.raises(HTTPException if sdk_error else RuntimeError) as raised:
        if path_content:
            skills.create_skill(SkillCreate(name='fixture', content=str(source.root),
                                            scope='global'))
        else:
            skills.import_skills_from_path(SkillPathImport(path=str(source.root),
                                                          scope='global'))
    if sdk_error:
        assert raised.value.status_code == 409
        assert 'Fixture copy failed' in raised.value.detail
    else:
        assert raised.value is error
    changed.assert_not_called()
    cleanup.assert_not_called()
    tree = management.service().tree(management.sdk_scope('global'))
    assert not (tree / 'fixture').exists()
    assert not list(tree.glob('.*.incoming-*'))


@pytest.mark.parametrize('project_scope', [False, True])
@pytest.mark.parametrize('failure', ['permission', 'io', 'incomplete'])
def test_failed_skill_delete_preserves_records_and_backup(
        api, monkeypatch, notices, project_scope, failure):
    from app.backends.ms_agent import skills

    client, provider = api
    project = client.get('/api/projects').json()['data'][0]
    scope = 'project:' + project['id'] if project_scope else 'global'
    sdk = management.sdk_scope(scope)
    skill = install(client, scope)
    (provider.root / 'fixture/SKILL.md').write_text(
        '---\nname: fixture\ndescription: Example\n---\nUpdated')
    provider.revision = 'b' * 40
    plan = operation(client, client.post(
        f"/api/skills/{skill['id']}/update-plans"))['result']
    assert operation(client, client.post(
        f"/api/skills/plans/{plan['id']}/apply",
        json={'request_id': 'backup'}))['status'] == 'succeeded'
    service = management.service()
    tree = service.tree(sdk)
    target = tree / 'fixture'
    row = next(iter(service.installations(sdk).values()))
    backup = tree.parent / 'skill-state/backups' / row['backup']['id']
    content, recovery = _bundle_tree_bytes(target), _bundle_tree_bytes(backup)
    records = service._records_path(sdk).read_bytes()
    remove = shutil.rmtree
    error = PermissionError('Fixture permission denied') if failure == 'permission' else OSError('Fixture I/O failure')

    def fail(path, *args, **kwargs):
        if Path(path) == target:
            if failure != 'incomplete':
                raise error
            return
        return remove(path, *args, **kwargs)

    monkeypatch.setattr(shutil, 'rmtree', fail)
    notices.clear()
    with pytest.raises(OSError) as raised:
        skills.delete_skill(skill['id'])
    if failure != 'incomplete':
        assert raised.value is error
    assert _bundle_tree_bytes(target) == content
    assert _bundle_tree_bytes(backup) == recovery
    assert service._records_path(sdk).read_bytes() == records
    assert notices == []


@pytest.mark.parametrize('alias_survives', [False, True])
def test_queued_apply_revalidates_current_project_storage(api, alias_survives):
    from app.backends.ms_agent.common import pm

    client, _ = api
    project = client.post('/api/projects', json={'name': 'queued'}).json()['data']
    scope = 'project:' + project['id']
    path = Path(project['local_path'])
    if alias_survives:
        pm().create('alias', path=str(path), init_workspace=False)
    plan = install_plan(client, scope)
    manager = management.operations()

    async def occupy():
        for _ in range(4):
            await manager.semaphore.acquire()

    client.portal.call(occupy)
    try:
        submitted = client.post(f"/api/skills/plans/{plan['id']}/apply",
                                json={'request_id': 'queued'})
        assert submitted.json()['data']['status'] == 'queued'
        assert client.delete('/api/projects/' + project['id']).status_code == 200
        assert not path.exists()
    finally:
        for _ in range(4):
            client.portal.call(manager.semaphore.release)
    result = operation(client, submitted)
    if alias_survives:
        assert result['status'] == 'succeeded', result
        assert (path / '.ms_agent/skills/fixture/SKILL.md').exists()
    else:
        assert result['status'] == 'failed', result
        assert result['error']['code'] == 'PROJECT_NOT_FOUND'
        assert not path.exists()


def test_running_apply_checks_again_immediately_before_commit(api, monkeypatch):
    client, _ = api
    project = client.post('/api/projects', json={'name': 'running'}).json()['data']
    plan = install_plan(client, 'project:' + project['id'])
    service = management.service()
    commit = service._commit
    entered, release = Event(), Event()

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return commit(*args, **kwargs)

    monkeypatch.setattr(service, '_commit', paused)
    submitted = client.post(f"/api/skills/plans/{plan['id']}/apply",
                            json={'request_id': 'running'})
    try:
        assert entered.wait(5)
        assert client.delete('/api/projects/' + project['id']).status_code == 200
    finally:
        release.set()
    result = operation(client, submitted)
    assert result['result'][0]['error']['code'] == 'PROJECT_NOT_FOUND', result
    assert not Path(project['local_path']).exists()


def test_project_delete_waits_for_admitted_content_commit(api, monkeypatch):
    from ms_agent.project.manager import ProjectManager

    client, _ = api
    project = client.post('/api/projects', json={'name': 'committing'}).json()['data']
    plan = install_plan(client, 'project:' + project['id'])
    rename, deleting = Path.rename, ProjectManager.deleting
    entered, release, deleting_started = Event(), Event(), Event()

    def paused(path, target):
        if path.name == 'incoming':
            entered.set()
            assert release.wait(5)
        return rename(path, target)

    @contextmanager
    def observed(self, pid):
        deleting_started.set()
        with deleting(self, pid) as project:
            yield project

    monkeypatch.setattr(Path, 'rename', paused)
    monkeypatch.setattr(ProjectManager, 'deleting', observed)
    submitted = client.post(f"/api/skills/plans/{plan['id']}/apply",
                            json={'request_id': 'committing'})
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert entered.wait(5)
            deleted = pool.submit(client.delete, '/api/projects/' + project['id'])
            assert deleting_started.wait(5)
            assert not deleted.done()
        finally:
            release.set()
        assert deleted.result(5).status_code == 200
    assert operation(client, submitted)['status'] == 'succeeded'
    assert not Path(project['local_path']).exists()


@pytest.mark.parametrize('layout', ['.ms_agent', '.ms-agent'])
@pytest.mark.parametrize('reader_kind', ['owner', 'alias', 'configured'])
def test_project_delete_respects_physical_skill_readers(
        api, tmp_path, monkeypatch, layout, reader_kind):
    from app.backends.ms_agent.common import pm
    from app.backends.ms_agent import sidecar
    from app.backends.ms_agent.skill_index import skill_index
    from ms_agent.config.skills_manager import SkillsConfigManager

    client, _ = api
    owner = pm().create('owner', init_workspace=False)
    tree = Path(owner.path) / layout / 'skills'
    tree.mkdir(parents=True)
    skill = install(client, 'project:' + owner.id)
    reader_path = owner.path
    if reader_kind == 'alias':
        alias = tmp_path / 'alias'
        alias.symlink_to(owner.path, target_is_directory=True)
        reader_path = pm().create('alias', path=str(alias), init_workspace=False).path
    elif reader_kind == 'configured':
        reader_path = pm().create('reader', init_workspace=False).path
        SkillsConfigManager(management.home()).add_source(
            str(tree / 'fixture'), scope='project', project_path=reader_path)
    sidecar.merge('projects', owner.id, {'description': 'Keep'})
    sidecar.merge('memory', owner.id, {'keep': True})
    released = Mock(wraps=skill_index.release)
    monkeypatch.setattr(skill_index, 'release', released)
    config = SkillsConfigManager(management.home())
    with SkillUseLease(manager=config, project_path=reader_path):
        response = client.delete('/api/projects/' + owner.id)
        assert response.status_code == 409, response.text
        assert pm().get(owner.id) is not None
        assert (tree / 'fixture/SKILL.md').exists()
        assert sidecar.get('projects', owner.id)['description'] == 'Keep'
        assert sidecar.get('memory', owner.id)['keep'] is True
        released.assert_not_called()
    assert client.delete('/api/projects/' + owner.id).status_code == 200
    assert not Path(owner.path).exists()
    assert sidecar.get('projects', owner.id) is None
    assert sidecar.get('memory', owner.id) is None
    assert [call.args[0] for call in released.call_args_list] == [
        'project:' + owner.id, 'runtime:' + owner.id]


@pytest.mark.parametrize('source_scope', ['global', 'project'])
@pytest.mark.parametrize('layout', ['.ms_agent', '.ms-agent'])
def test_notifications_include_configured_source_consumers_and_aliases(
        api, tmp_path, monkeypatch, notices, source_scope, layout):
    from app.backends.ms_agent.common import pm
    from app.backends.ms_agent.skill_change_tracker import skill_change_tracker
    from app.backends.ms_agent.skill_index import skill_index
    from ms_agent.config.skills_manager import SkillsConfigManager

    client, _ = api
    owner = pm().create('owner', init_workspace=False)
    tree = Path(owner.path) / layout / 'skills'
    tree.mkdir(parents=True)
    alias_path = tmp_path / 'owner-alias'
    alias_path.symlink_to(owner.path, target_is_directory=True)
    alias = pm().create('alias', path=str(alias_path), init_workspace=False)
    reader = pm().create('reader', init_workspace=False)
    SkillsConfigManager(management.home()).add_source(
        str(alias_path / layout / 'skills/fixture'), scope=source_scope,
        project_path=reader.path if source_scope == 'project' else None)
    sdk = management.SkillScope(owner.path)
    affected = management._notification_scopes(sdk)
    assert {'project:' + owner.id, 'project:' + alias.id} <= set(affected)
    assert ('global' if source_scope == 'global' else 'project:' + reader.id) in affected
    dirty, invalidate = Mock(), Mock()
    monkeypatch.setattr(skill_change_tracker, 'mark_dirty', dirty)
    monkeypatch.setattr(skill_index, 'invalidate', invalidate)
    notices.clear()
    management._changed(sdk)
    hints = {} if source_scope == 'global' else {'scopes': affected}
    assert notices == [{'path': '/api/skills', 'method': 'PATCH', **hints}]
    expected = management._all_notification_scopes() if source_scope == 'global' else affected
    assert [call.args[0] for call in dirty.call_args_list] == expected
    assert [call.args[0] for call in invalidate.call_args_list] == expected
    dirty.reset_mock()
    invalidate.reset_mock()
    notices.clear()
    management._completed('project:' + owner.id, 'checking')
    assert notices == [{'path': '/api/skills', 'method': 'PATCH', **hints}]
    dirty.assert_not_called()
    invalidate.assert_not_called()


@pytest.mark.parametrize('reader', ['read', 'list', 'raw'])
@pytest.mark.parametrize('replacement', ['bundle', 'management'])
@pytest.mark.parametrize('fail_replace', [False, True])
def test_skill_file_reads_wait_through_two_rename_commit_gap(
        api, monkeypatch, reader, replacement, fail_replace):
    from app.backends.ms_agent import skills
    from app.schemas.skill import SkillCreate
    from ms_agent.skill.management import usage

    client, provider = api
    skill = install(client)
    target = management.service().tree(management.SkillScope()) / 'fixture'
    old = (target / 'SKILL.md').read_text()
    new = '---\nname: fixture\ndescription: Example\n---\nUpdated body'
    if replacement == 'management':
        (provider.root / 'fixture/SKILL.md').write_text(new)
        provider.revision = 'b' * 40
        plan = operation(client, client.post(
            f"/api/skills/{skill['id']}/update-plans"))['result']
    gap, release, attempting = Event(), Event(), Event()
    rename, lock = Path.rename, usage.file_lock
    writer_thread = []

    def paused(path, destination):
        if path == target:
            result = rename(path, destination)
            gap.set()
            assert release.wait(5)
            return result
        if fail_replace and Path(destination) == target and path.name in ('incoming', '.fixture.incoming'):
            raise OSError('Fixture replacement failed')
        return rename(path, destination)

    @contextmanager
    def observed(resource, *args, **kwargs):
        if (Path(resource).name == 'content-gate' and gap.is_set()
                and get_ident() != writer_thread[0]):
            attempting.set()
        with lock(resource, *args, **kwargs):
            yield

    def write():
        writer_thread.append(get_ident())
        if replacement == 'management':
            return asyncio.run(management.service().apply_plan(
                plan['id'], request_id='gap'))
        return skills.create_skill(SkillCreate(
            name='fixture', kind='bundle', scope='global', overwrite=True,
            content=json.dumps({'format': 'webui.skill.bundle.v1', 'files': [
                {'path': 'fixture/SKILL.md', 'content': new}]})))

    def read():
        if reader == 'read':
            return skills.read_skill_file(skill['id'], 'SKILL.md').content
        if reader == 'list':
            return [row.path for row in skills.list_skill_files(skill['id'])]
        return client.get('/api/skills/' + skill['id'] + '/raw/SKILL.md')

    monkeypatch.setattr(Path, 'rename', paused)
    monkeypatch.setattr(usage, 'file_lock', observed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        written = pool.submit(write)
        try:
            assert gap.wait(5)
            assert not target.exists()
            reading = pool.submit(read)
            assert attempting.wait(5)
            assert not reading.done()
        finally:
            release.set()
        if fail_replace and replacement == 'bundle':
            with pytest.raises(OSError, match='Fixture replacement failed'):
                written.result(5)
        else:
            result = written.result(5)
            if replacement == 'management':
                assert result[0].status == ('failed' if fail_replace else 'succeeded')
        result = reading.result(5)
    expected = old if fail_replace else new
    assert (target / 'SKILL.md').read_text() == expected
    if reader == 'raw':
        assert result.status_code == 200, result.text
        assert result.text == expected
    elif reader == 'read':
        assert result == expected and result != 'Example'
    else:
        assert 'SKILL.md' in result


def test_missing_discovered_directory_never_falls_back_to_description(api, monkeypatch):
    from app.backends.errors import NotFound
    from app.backends.ms_agent import skills
    from app.backends.ms_agent.skill_index import skill_index

    client, _ = api
    skill = install(client)
    snapshot = skill_index.snapshot('global')
    target = management.service().tree(management.SkillScope()) / 'fixture'
    shutil.rmtree(target)
    monkeypatch.setattr(skill_index, 'snapshot', lambda *args: snapshot)
    for read in (lambda: skills.read_skill_file(skill['id'], 'SKILL.md'),
                 lambda: skills.list_skill_files(skill['id']),
                 lambda: skills.raw_skill_file(skill['id'], 'SKILL.md')):
        with pytest.raises(NotFound):
            read()


@pytest.mark.skipif(os.name != 'posix' or os.geteuid() == 0,
                    reason='Requires POSIX directory permissions without root bypass')
def test_real_permission_denied_delete_keeps_recovery_files(api):
    from app.backends.ms_agent import skills
    from ms_agent.utils.atomic_file import atomic_write_json

    client, _ = api
    skill = install(client)
    service = management.service()
    sdk = management.SkillScope()
    tree = service.tree(sdk)
    target = tree / 'fixture'
    records = service._read_records(sdk)
    row = next(iter(records['installations'].values()))
    backup_id = 'f' * 32
    backup = tree.parent / 'skill-state/backups' / backup_id
    shutil.copytree(target, backup / 'content')
    row['backup'] = {'id': backup_id, 'record': dict(row)}
    atomic_write_json(service._records_path(sdk), records)
    before = service._records_path(sdk).read_bytes()
    content, recovery = _bundle_tree_bytes(target), _bundle_tree_bytes(backup)
    mode = target.stat().st_mode
    target.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            skills.delete_skill(skill['id'])
        assert _bundle_tree_bytes(target) == content
        assert _bundle_tree_bytes(backup) == recovery
        assert service._records_path(sdk).read_bytes() == before
    finally:
        target.chmod(mode)


@pytest.mark.parametrize('metadata_only', [False, True])
def test_incomplete_notification_dependencies_broadcast_without_hints(
        api, monkeypatch, notices, metadata_only):
    from app.backends.ms_agent.common import pm
    from app.backends.ms_agent.skill_change_tracker import skill_change_tracker
    from app.backends.ms_agent.skill_index import skill_index
    from ms_agent.config.skills_manager import SkillsConfigManager

    _client, _ = api
    owner = pm().create('owner', init_workspace=False)
    pm().create('reader', init_workspace=False)
    dirty, invalidate = Mock(), Mock()
    monkeypatch.setattr(SkillsConfigManager, 'load_project',
                        Mock(side_effect=OSError('Fixture configuration unreadable')))
    monkeypatch.setattr(skill_change_tracker, 'mark_dirty', dirty)
    monkeypatch.setattr(skill_index, 'invalidate', invalidate)
    notices.clear()
    scope = management.SkillScope(owner.path)
    if metadata_only:
        management._completed(scope, 'checking')
        dirty.assert_not_called()
        invalidate.assert_not_called()
    else:
        management._changed(scope)
        expected = management._all_notification_scopes()
        assert [call.args[0] for call in dirty.call_args_list] == expected
        assert [call.args[0] for call in invalidate.call_args_list] == expected
    assert notices == [{'path': '/api/skills', 'method': 'PATCH'}]


@pytest.mark.parametrize('reader', ['read', 'list', 'raw'])
def test_skill_file_gate_survives_snapshot_return(api, monkeypatch, reader):
    from app.backends.ms_agent import skills
    from app.backends.ms_agent.skill_index import skill_index
    from ms_agent.skill.management import usage

    client, _ = api
    skill = install(client)
    tree = management.service().tree(management.SkillScope())
    marker = tree / 'fixture/SKILL.md'
    expected = marker.read_text()
    snapshot = skill_index.snapshot
    resolved, release = Event(), Event()

    def paused(*args, **kwargs):
        result = snapshot(*args, **kwargs)
        # The SDK snapshot's own content gate has now exited. The adapter's
        # encompassing gate must still protect directory resolution/file access.
        resolved.set()
        assert release.wait(5)
        return result

    def read():
        if reader == 'read':
            return skills.read_skill_file(skill['id'], 'SKILL.md').content
        if reader == 'list':
            return [row.path for row in skills.list_skill_files(skill['id'])]
        return skills.raw_skill_file(skill['id'], 'SKILL.md')[0]

    monkeypatch.setattr(skill_index, 'snapshot', paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(read)
        try:
            assert resolved.wait(5)
            with pytest.raises(TimeoutError):
                with usage.file_lock(usage._gate(tree), timeout=0):
                    pytest.fail('Replacement was admitted after snapshot but before file access')
        finally:
            release.set()
        result = reading.result(5)
    if reader == 'read':
        assert result == expected
    elif reader == 'list':
        assert 'SKILL.md' in result
    else:
        with result:
            assert result.read().decode('utf-8') == expected


def test_metadata_notification_after_project_deletion_is_broad(api, monkeypatch, notices):
    from app.backends.ms_agent.common import pm
    from app.backends.ms_agent.skill_change_tracker import skill_change_tracker
    from app.backends.ms_agent.skill_index import skill_index

    _client, _ = api
    owner = pm().create('gone', init_workspace=False)
    pm().delete(owner.id)
    dirty, invalidate = Mock(), Mock()
    monkeypatch.setattr(skill_change_tracker, 'mark_dirty', dirty)
    monkeypatch.setattr(skill_index, 'invalidate', invalidate)
    notices.clear()
    management._completed('project:' + owner.id, 'checking')
    assert notices == [{'path': '/api/skills', 'method': 'PATCH'}]
    dirty.assert_not_called()
    invalidate.assert_not_called()


def test_project_storage_failure_does_not_suppress_broad_notification(
        tmp_path, monkeypatch, notices):
    unavailable = Mock(side_effect=OSError('Fixture project storage unavailable'))
    monkeypatch.setattr(management, 'pm', lambda: SimpleNamespace(list=unavailable))
    with pytest.raises(OSError, match='project storage unavailable'):
        management._changed(management.SkillScope(str(tmp_path)))
    assert notices == [{'path': '/api/skills', 'method': 'PATCH'}]
