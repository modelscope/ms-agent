"""Public API lifecycle against real files and controlled upstream snapshots."""
import asyncio
import json
import shutil
import time
from dataclasses import replace
from pathlib import Path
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
    monkeypatch.setattr('ms_agent.config.skills_manager.global_standard_skills_tree',
                        lambda: tmp_path / 'standard')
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


@pytest.mark.parametrize('project_scope', [False, True])
def test_api_local_edit_restore_consumes_recovery(api, project_scope):
    client, source = api
    scope = ('project:' + client.get('/api/projects').json()['data'][0]['id']
             if project_scope else 'global')
    skill = install(client, scope)
    sid = skill['id']
    path = management.service().tree(management.sdk_scope(scope)) / 'fixture/SKILL.md'
    original = path.read_bytes()
    path.write_bytes(original + b'\nLocal changes')
    operation(client, client.post('/api/skills/update-checks', json={
        'scope': scope, 'force': True
    }))
    modified = client.get('/api/skills/' + sid).json()['data']
    assert modified['update']['local_status'] == 'modified'
    assert modified['update']['remote_status'] == 'current'
    assert modified['capabilities']['can_restore']
    assert not modified['installation']['backup_at']
    plan = operation(client, client.post(f'/api/skills/{sid}/restore-plans'))['result']
    assert operation(client, client.post(f"/api/skills/plans/{plan['id']}/apply", json={
        'request_id': 'local-restore', 'local_changes_policy': 'replace'
    }))['status'] == 'succeeded'
    assert path.read_bytes() == original
    restored = client.get('/api/skills/' + sid).json()['data']
    assert restored['update']['local_status'] == 'clean'
    assert not restored['capabilities']['can_restore']
    assert not restored['installation']['backup_at']
    again = operation(client, client.post(f'/api/skills/{sid}/restore-plans'))
    assert again['status'] == 'failed'
    assert again['error']['code'] == 'BACKUP_MISSING'


def test_api_install_update_local_replace_restore_and_delete(api, monkeypatch):
    def scan(*args, **kwargs):
        pytest.fail('Skill management must not run safety scans')

    monkeypatch.setattr('ms_agent.skill.safety.SkillSafetyScanner.scan_skill', scan)
    client, source = api
    source_path = source.root / 'fixture/SKILL.md'
    source_path.write_text(source_path.read_text() + '\nmodel.eval()')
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
     ).write_text('---\nname: fixture\ndescription: Example\n---\nUpdated\nmodel.cuda().eval()')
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
            json={'request_id': 'safe', 'acknowledge_risk': True}))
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


@pytest.mark.parametrize('local_name,local_text', [
    ('fixture', 'Original'),
    ('fixture', 'Local edits'),
    ('different', 'Original'),
])
def test_project_scope_and_legacy_link_api(api, local_name, local_text):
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
    # Link an untracked local import through the public operation endpoints.
    target = management.service().tree(
        management.sdk_scope('global')) / 'fixture'
    shutil.copytree(source.root / 'fixture', target)
    local_content = (
        f'---\nname: {local_name}\ndescription: Example\n---\n{local_text}')
    (target / 'SKILL.md').write_text(local_content)
    management._changed('global')
    legacy = next(
        s for s in client.get('/api/skills', params={
            'scope': 'global'
        }).json()['data'] if s['name'] == local_name)
    assert legacy['capabilities']['can_link']
    preview = operation(
        client,
        client.post(
            '/api/skills/sources/inspect',
            json={
                'scope': 'global',
                'source': 'https://github.com/fixture/skills'
            }))['result']
    prepared = operation(
        client,
        client.post(
            f"/api/skills/{legacy['id']}/link-plans",
            json={
                'source_snapshot_id': preview['id'],
                'candidate_id': preview['candidates'][0]['id']
            }))
    if local_name != 'fixture':
        assert prepared['status'] == 'failed'
        assert prepared['error']['code'] == 'NAME_MISMATCH'
        assert prepared['result'] is None
        assert (target / 'SKILL.md').read_text() == local_content
        assert not management.service().installations(
            management.sdk_scope('global'))
        return
    plan = prepared['result']
    assert bool(plan['items'][0]['changes']) == (local_text != 'Original')
    applied = operation(
        client,
        client.post(
            f"/api/skills/plans/{plan['id']}/apply",
            json={'request_id': 'link'}))
    if local_text != 'Original':
        assert applied['result'][0]['error']['code'] == 'BASELINE_UNKNOWN'
        assert (target / 'SKILL.md').read_text() == local_content
        applied = operation(client, client.post(
            f"/api/skills/plans/{plan['id']}/apply",
            json={'request_id': 'replace-link',
                  'local_changes_policy': 'replace'}))
    assert applied['status'] == 'succeeded'
    assert (target / 'SKILL.md').read_bytes() == (
        source.root / 'fixture/SKILL.md').read_bytes()
    assert client.get(
        '/api/skills/'
        + legacy['id']).json()['data']['capabilities']['can_update']


@pytest.mark.parametrize('project_scope', [False, True])
def test_api_replaces_existing_skill_source(api, monkeypatch, project_scope):
    client, provider = api
    scope = ('project:' + client.get('/api/projects').json()['data'][0]['id']
             if project_scope else 'global')
    skill = install(client, scope)
    assert skill['capabilities']['can_link']
    assert skill['update']['remote_status'] == 'unchecked'
    assert not skill['capabilities']['can_restore']
    original_resolve = provider.resolve

    async def resolve(value):
        return replace(await original_resolve(value), repository='other/skills',
                       url='https://github.com/other/skills')

    monkeypatch.setattr(provider, 'resolve', resolve)
    source_path = provider.root / 'fixture/SKILL.md'
    source_path.write_text(source_path.read_text().replace('Original', 'Replacement'))
    preview = operation(client, client.post('/api/skills/sources/inspect', json={
        'scope': scope, 'source': 'https://github.com/other/skills'
    }))['result']
    plan = operation(client, client.post(f"/api/skills/{skill['id']}/link-plans", json={
        'source_snapshot_id': preview['id'], 'candidate_id': preview['candidates'][0]['id']
    }))['result']
    assert plan['items'][0]['installation_id'] == skill['installation']['id']
    diff = client.get(f"/api/skills/plans/{plan['id']}/diff", params={
        'item_id': plan['items'][0]['id'], 'path': 'SKILL.md'
    }).json()['data']['diff']
    assert '+Replacement' in diff and '-Original' in diff
    assert operation(client, client.post(f"/api/skills/plans/{plan['id']}/apply", json={
        'request_id': 'relink'
    }))['status'] == 'succeeded'
    linked = client.get('/api/skills/' + skill['id']).json()['data']
    assert linked['installation']['id'] == skill['installation']['id']
    assert linked['installation']['source']['repository'] == 'other/skills'
    assert linked['capabilities']['can_link'] and linked['capabilities']['can_restore']
    restore = operation(client, client.post(f"/api/skills/{skill['id']}/restore-plans"))['result']
    assert operation(client, client.post(f"/api/skills/plans/{restore['id']}/apply", json={
        'request_id': 'restore'
    }))['status'] == 'succeeded'
    restored = client.get('/api/skills/' + skill['id']).json()['data']
    assert restored['installation']['source']['repository'] == 'fixture/skills'
    assert not restored['capabilities']['can_restore']
    assert not restored['installation']['backup_at']
    again = operation(client, client.post(f"/api/skills/{skill['id']}/restore-plans"))
    assert again['error']['code'] == 'BACKUP_MISSING'


def _link_plan(client, skill):
    preview = operation(client, client.post('/api/skills/sources/inspect', json={
        'scope': skill['scope'], 'source': 'https://github.com/fixture/skills'
    }))
    assert preview['status'] == 'succeeded', preview
    snapshot = preview['result']
    prepared = operation(client, client.post(f"/api/skills/{skill['id']}/link-plans", json={
        'source_snapshot_id': snapshot['id'], 'candidate_id': snapshot['candidates'][0]['id']
    }))
    assert prepared['status'] == 'succeeded', prepared
    return prepared['result']


def _local_link_skill(api, tmp_path, origin, local_text='Local edits', enabled=True):
    from ms_agent.config.skills_manager import SkillsConfigManager

    client, provider = api
    root = tmp_path / ('standard' if origin == 'standard' else 'legacy')
    shutil.copytree(provider.root / 'fixture', root / 'fixture')
    path = root / 'fixture/SKILL.md'
    path.write_text(path.read_text().replace('Original', local_text))
    sibling = root / 'sibling'
    sibling.mkdir()
    (sibling / 'SKILL.md').write_text('---\nname: sibling\ndescription: Kept\n---\nSibling')
    config = SkillsConfigManager(management.home())
    if origin != 'standard':
        config.add_source(str(root))
    config.set_skill_enabled('fixture', enabled)
    management._changed('global')
    skill = next(s for s in client.get('/api/skills', params={'scope': 'global'}).json()['data']
                 if s['name'] == 'fixture')
    assert skill['origin'] == origin
    return skill, root, config


def _content_link_skill(client, enabled):
    from app.schemas.skill import SkillCreate

    # The sidecar name, not frontmatter embedded in its body, is the identity.
    content = '---\nname: not-fixture\ndescription: Local\n---\nContent instructions'
    response = client.post('/api/skills', json={
        'name': 'fixture', 'kind': SkillCreate.model_fields['kind'].default,
        'content': content, 'scope': 'global', 'enabled': enabled,
    })
    assert response.status_code == 201, response.text
    return response.json()['data'], content


@pytest.mark.parametrize('origin', ['standard', 'legacy-path'])
@pytest.mark.parametrize('local_text,enabled', [('Original', False), ('Local edits', True)])
def test_api_links_unmanaged_directory_without_mutating_original(
        api, tmp_path, origin, local_text, enabled):
    client, provider = api
    skill, root, config = _local_link_skill(api, tmp_path, origin, local_text, enabled)
    detail = client.get('/api/skills/' + skill['id']).json()['data']
    for row in (skill, detail):
        assert row['capabilities']['can_link']
        assert not row['capabilities'].get('can_check', False)
        assert not row['capabilities'].get('can_update', False)
    tree = management.service().tree(management.sdk_scope('global'))
    target = tree / 'fixture'
    config_path = Path(management.home()) / 'skills.json'
    original, managed = _bundle_tree_bytes(root), _bundle_tree_bytes(tree)
    config_before = config_path.read_bytes()
    sources = config.list_explicit_sources()
    plan = _link_plan(client, detail)
    assert _bundle_tree_bytes(root) == original
    assert _bundle_tree_bytes(tree) == managed and not target.exists()
    assert config_path.read_bytes() == config_before
    assert not management.service().installations(management.sdk_scope('global'))
    assert bool(plan['items'][0]['changes']) == (local_text != 'Original')
    if local_text != 'Original':
        diff = client.get(f"/api/skills/plans/{plan['id']}/diff", params={
            'item_id': plan['items'][0]['id'], 'path': 'SKILL.md'
        }).json()['data']['diff']
        assert '-Local edits' in diff and '+Original' in diff
    applied = operation(client, client.post(f"/api/skills/plans/{plan['id']}/apply", json={
        'request_id': 'link-directory', 'local_changes_policy': 'replace'
    }))
    assert applied['status'] == 'succeeded', applied
    # Even a zero-diff link must install a real managed copy, not only metadata.
    assert _bundle_tree_bytes(target) == _bundle_tree_bytes(provider.root / 'fixture')
    assert _bundle_tree_bytes(root) == original
    linked = client.get('/api/skills/' + skill['id']).json()['data']
    assert linked['origin'] == 'managed' and linked['installation']
    assert linked['enabled'] is enabled
    assert linked['capabilities']['can_check'] and linked['capabilities']['can_update']
    current_sources = config.list_explicit_sources()
    assert all(source in current_sources for source in sources)
    if origin == 'legacy-path':
        assert current_sources == [*sources, str(target)]
    rows = client.get('/api/skills', params={'scope': 'global'}).json()['data']
    assert len([s for s in rows if s['name'] == 'fixture']) == 1
    assert next(s for s in rows if s['name'] == 'sibling')['origin'] == origin
    assert not (tree / 'sibling').exists()
    assert client.delete('/api/skills/' + skill['id']).is_success
    fallback = client.get('/api/skills/' + skill['id']).json()['data']
    assert fallback['origin'] == origin and fallback['enabled'] is enabled
    assert _bundle_tree_bytes(root) == original


@pytest.mark.parametrize('enabled,failure', [(True, 'abort'), (False, 'cancel')])
def test_api_links_content_only_after_confirmation(api, enabled, failure):
    from app.backends.ms_agent import sidecar

    client, provider = api
    skill, content = _content_link_skill(client, enabled)
    listed = next(s for s in client.get('/api/skills', params={'scope': 'global'}).json()['data']
                  if s['id'] == skill['id'])
    detail = client.get('/api/skills/' + skill['id']).json()['data']
    for row in (listed, detail):
        assert row['origin'] == 'content' and row['capabilities']['can_link']
        assert not row['capabilities'].get('can_check', False)
        assert not row['capabilities'].get('can_update', False)
    tree = management.service().tree(management.sdk_scope('global'))
    config_path = Path(management.home()) / 'skills.json'
    managed, config_before = _bundle_tree_bytes(tree), config_path.read_bytes()
    records = sidecar.section('skills')
    plan = _link_plan(client, detail)
    assert sidecar.section('skills') == records
    assert _bundle_tree_bytes(tree) == managed and not (tree / 'fixture').exists()
    assert config_path.read_bytes() == config_before
    diff = client.get(f"/api/skills/plans/{plan['id']}/diff", params={
        'item_id': plan['items'][0]['id'], 'path': 'SKILL.md'
    }).json()['data']['diff']
    assert '-Content instructions' in diff and '-name: not-fixture' in diff and '+Original' in diff
    if failure == 'abort':
        failed = operation(client, client.post(f"/api/skills/plans/{plan['id']}/apply", json={
            'request_id': 'unconfirmed-content'
        }))
        assert failed['status'] == 'failed', failed
        assert failed['result'][0]['error']['code'] == 'BASELINE_UNKNOWN'
    else:
        manager = management.operations()

        async def occupy():
            for _ in range(4):
                await manager.semaphore.acquire()

        client.portal.call(occupy)
        try:
            queued = client.post(f"/api/skills/plans/{plan['id']}/apply", json={
                'request_id': 'cancel-content', 'local_changes_policy': 'replace'
            }).json()['data']
            assert queued['status'] == 'queued'
            cancelled = client.delete('/api/skills/operations/' + queued['id']).json()['data']
            assert cancelled['status'] == 'cancelled'
        finally:
            for _ in range(4):
                client.portal.call(manager.semaphore.release)
    assert sidecar.section('skills') == records
    assert client.get('/api/skills/' + skill['id']).json()['data']['content'] == content
    assert _bundle_tree_bytes(tree) == managed
    assert config_path.read_bytes() == config_before
    assert not management.service().installations(management.sdk_scope('global'))
    applied = operation(client, client.post(f"/api/skills/plans/{plan['id']}/apply", json={
        'request_id': 'confirm-content', 'local_changes_policy': 'replace'
    }))
    assert applied['status'] == 'succeeded', applied
    assert skill['id'] not in sidecar.section('skills')
    rows = [s for s in client.get('/api/skills', params={'scope': 'global'}).json()['data']
            if s['name'] == 'fixture']
    assert len(rows) == 1
    linked = client.get('/api/skills/' + rows[0]['id']).json()['data']
    assert linked['origin'] == 'managed' and linked['installation']
    assert linked['enabled'] is enabled
    assert linked['capabilities']['can_check'] and linked['capabilities']['can_update']
    assert _bundle_tree_bytes(tree / 'fixture') == _bundle_tree_bytes(provider.root / 'fixture')
    restore = operation(client, client.post(f"/api/skills/{linked['id']}/restore-plans"))['result']
    assert operation(client, client.post(f"/api/skills/plans/{restore['id']}/apply", json={
        'request_id': 'restore-content'
    }))['status'] == 'succeeded'
    restored = client.get('/api/skills/' + linked['id']).json()['data']
    assert restored['name'] == 'fixture'
    assert (tree / 'fixture/SKILL.md').read_text() == content
    _link_plan(client, restored)


@pytest.mark.parametrize('edit_original', [False, True])
def test_content_link_recovers_interrupted_metadata_cleanup(api, monkeypatch, edit_original):
    from app.backends.ms_agent import sidecar

    client, _ = api
    skill, _ = _content_link_skill(client, False)
    plan = _link_plan(client, skill)
    drop = sidecar.drop

    def interrupted(*args):
        monkeypatch.setattr(sidecar, 'drop', drop)
        raise OSError('Interrupted metadata cleanup')

    monkeypatch.setattr(sidecar, 'drop', interrupted)
    applied = operation(client, client.post(f"/api/skills/plans/{plan['id']}/apply", json={
        'request_id': 'interrupted-link', 'local_changes_policy': 'replace'
    }))
    assert applied['status'] == 'failed'
    assert sidecar.get('skills', skill['id']) is not None
    scope = management.sdk_scope('global')
    target = management.service().tree(scope) / 'fixture/SKILL.md'
    if edit_original:
        sidecar.merge('skills', skill['id'], {'content': 'Edited original'})
    else:
        target.write_text('Edited after commit')
    management.service().recover(scope)
    assert target.is_file() and management.service().installations(scope)
    if edit_original:
        assert sidecar.get('skills', skill['id'])['content'] == 'Edited original'
        return
    assert target.read_text() == 'Edited after commit'
    assert sidecar.get('skills', skill['id']) is None
    result = operation(client, client.post(f"/api/skills/plans/{plan['id']}/apply", json={
        'request_id': 'retry-link', 'local_changes_policy': 'replace'
    }))
    assert result['status'] == 'succeeded'
    rows = [s for s in client.get('/api/skills', params={'scope': 'global'}).json()['data']
            if s['name'] == 'fixture']
    assert len(rows) == 1 and rows[0]['installation'] and not rows[0]['enabled']


@pytest.mark.parametrize('origin,mutation', [
    ('standard', 'file'), ('legacy-path', 'file'), ('legacy-path', 'source'),
    ('content', 'edit'), ('content', 'delete'),
])
def test_api_rejects_stale_unmanaged_link_without_losing_user_data(api, tmp_path, origin, mutation):
    from app.backends.ms_agent import sidecar

    client, _ = api
    if origin == 'content':
        skill, _ = _content_link_skill(client, False)
    else:
        skill, root, config = _local_link_skill(api, tmp_path, origin)
    plan = _link_plan(client, skill)
    if mutation == 'file':
        path = root / 'fixture/SKILL.md'
        path.write_text(path.read_text() + '\nUser edit after preview')
    elif mutation == 'source':
        switched = tmp_path / 'switched'
        shutil.copytree(root / 'fixture', switched / 'fixture')
        config.add_source(str(switched))
        management._changed('global')
    elif mutation == 'edit':
        assert client.patch('/api/skills/' + skill['id'], json={
            'content': 'Changed after preview'
        }).status_code == 200
    else:
        assert client.delete('/api/skills/' + skill['id']).status_code == 200
    config_path = Path(management.home()) / 'skills.json'
    config_before, records = config_path.read_bytes(), sidecar.section('skills')
    originals = _bundle_tree_bytes(root) if origin != 'content' else None
    tree = management.service().tree(management.sdk_scope('global'))
    managed = _bundle_tree_bytes(tree)
    failed = operation(client, client.post(f"/api/skills/plans/{plan['id']}/apply", json={
        'request_id': 'stale-link', 'local_changes_policy': 'replace'
    }))
    assert failed['status'] == 'failed', failed
    assert failed['result'][0]['error']['code'] == 'PLAN_STALE', failed
    assert _bundle_tree_bytes(tree) == managed and not (tree / 'fixture').exists()
    assert not management.service().installations(management.sdk_scope('global'))
    assert config_path.read_bytes() == config_before
    assert sidecar.section('skills') == records
    if origin != 'content':
        assert _bundle_tree_bytes(root) == originals
    if mutation == 'source':
        assert _bundle_tree_bytes(switched) == {
            'fixture/' + path: data for path, data in _bundle_tree_bytes(root / 'fixture').items()
        }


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
    assert client.get(
        '/api/skills', params={
            'scope': 'global'
        }).status_code == 200
    assert client.get('/api/health').status_code == 200
    # State-based proof of non-blocking lists: the 30s download is still active
    # after both responses, so neither request waited for its completion.
    active = client.get('/api/skills/operations/' + row['id']).json()['data']
    assert active['status'] in ('queued', 'running'), active
    cancelled = client.delete('/api/skills/operations/'
                              + row['id']).json()['data']
    assert cancelled['status'] == 'cancelled'


@pytest.fixture
def notices(monkeypatch):
    events = []
    monkeypatch.setattr(management.event_bus, 'publish', events.append)
    return events


@pytest.mark.parametrize('project_scope', [False, True])
def test_skill_crud_keeps_generic_broadcast_and_dependent_hints(api, notices, project_scope):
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
    assert client.delete(path).status_code == 200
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
    assert client.delete(path).status_code == 200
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


@pytest.mark.parametrize('directory,declared_name,incoming_name,overwrite', [
    ('foo', 'bar', 'foo', False),
    ('foo-bar', 'foo bar', 'foo/bar', True),
    ('FOO', 'bar', 'foo', False),
    ('foo bar', 'bar', 'foo-bar', True),
    ('foo', None, 'foo', False),
    ('my group', None, 'my-group', True),
    ('foo', '', 'foo', True),
])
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
    elif overwrite:
        for name in ('alpha', 'beta'):
            (target / name).mkdir()
            (target / name / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: Old\n---\n')
    (target / 'support.txt').write_bytes(b'Original\x00\xff\r\n')
    before = _bundle_tree_bytes(tree)
    response = client.post('/api/skills', json={
        'name': incoming_name, 'kind': 'bundle',
        'content': _bundle_content(incoming_name), 'overwrite': overwrite, 'scope': 'global',
    })
    if not overwrite or declared_name is None:
        assert response.status_code == (400 if overwrite else 409), response.text
        assert _bundle_tree_bytes(tree) == before
    else:
        assert response.status_code == 201, response.text
        assert response.json()['data']['name'] == incoming_name
        assert skills._dec_src(response.json()['data']['id']) == ('global', directory)
        assert not (target / 'support.txt').exists()
        assert (target / 'new.txt').read_text() == 'New support'
        sid = response.json()['data']['id']
        plan = operation(client, client.post(
            f'/api/skills/{sid}/restore-plans'))['result']
        assert plan['items'][0]['source'] is None
        restored = operation(client, client.post(
            f"/api/skills/plans/{plan['id']}/apply", json={'request_id': 'undo'}))
        assert restored['status'] == 'succeeded'
        assert _bundle_tree_bytes(tree) == before
        caps = client.get('/api/skills/' + sid).json()['data']['capabilities']
        assert caps['can_link'] and not caps.get('can_restore')
    assert set(tree.iterdir()) == {target}


@pytest.mark.parametrize('phase,failure', [
    ('incoming', 'empty'), ('installed', 'exception')])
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
def test_mcp_writes_announce_matching_scope(api, notices, project_scope):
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

    notices.clear()
    assert client.delete(path).status_code == 200
    assert notices == [{'path': path, 'method': 'DELETE', 'scopes': [scope]}]
    notices.clear()
    assert client.put('/api/mcps', json={'scope': scope, 'servers': []}).status_code == 200
    assert notices == [{'path': '/api/mcps', 'method': 'PUT', 'scopes': [scope]}]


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


@pytest.mark.asyncio
@pytest.mark.parametrize('capacity', [1, 2])
async def test_slow_subscriber_receives_resync_then_new_changes(capacity):
    bus = EventBus(max_queue=capacity)
    with bus.subscription() as queue:
        bus.publish({'scopes': ['project:A']})
        for i in range(6):
            bus.publish({'scopes': ['project:B'], 'id': i})
        assert queue.get_nowait() == {'path': '/api/events/resync', 'method': 'RESYNC'}
        if capacity > 1:
            assert queue.get_nowait()['id'] == 5
        await asyncio.to_thread(bus.publish, {'scopes': ['project:C']})
        assert await asyncio.wait_for(queue.get(), 1) == {'scopes': ['project:C']}
    assert bus.subscriber_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('disconnect', [True, False])
async def test_event_stream_delivers_threaded_changes_and_releases_subscriber(monkeypatch, disconnect):
    from app.api import events as events_api

    bus = EventBus()
    monkeypatch.setattr(events_api, 'event_bus', bus)
    response = await events_api.events()
    delivered = asyncio.Event()
    event = {'path': '/api/skills', 'method': 'PATCH'}

    async def send(message):
        body = message.get('body', b'')
        if b'event: ready' in body:
            await asyncio.to_thread(bus.publish, event)
        if b'event: change' in body:
            assert json.dumps(event).encode() in body
            delivered.set()
            if not disconnect:
                raise OSError('closed')

    async def receive():
        await delivered.wait()
        return {'type': 'http.disconnect'}

    stream = asyncio.wait_for(response({'type': 'http'}, receive, send), 2)
    if disconnect:
        await stream
    else:
        with pytest.raises(OSError, match='closed'):
            await stream
    assert delivered.is_set()
    assert bus.subscriber_count == 0


@pytest.mark.asyncio
async def test_shutdown_closes_remaining_services_on_operation_failure(monkeypatch):
    from unittest.mock import AsyncMock

    first = SimpleNamespace(aclose=AsyncMock(side_effect=PermissionError('cleanup failed')))
    second = SimpleNamespace(aclose=AsyncMock())
    service = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr(management, '_operations', {'first': first, 'second': second})
    monkeypatch.setattr(management, '_services', {'home': service})
    with pytest.raises(PermissionError, match='cleanup failed'):
        await management.shutdown()
    second.aclose.assert_awaited_once()
    service.aclose.assert_awaited_once()


@pytest.mark.parametrize('project_scope', [False, True])
@pytest.mark.parametrize('failure', ['permission', 'incomplete'])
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
