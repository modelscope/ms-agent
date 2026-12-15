"""Skill raw responses own stable descriptors, not replaceable tree paths."""
import json
from pathlib import Path

import pytest

from app.api import skills as routes
from app.backends.errors import BadRequest, NotFound
from app.backends.ms_agent import skills
from app.backends.ms_agent.bootstrap import bootstrap
from app.backends.ms_agent.common import home
from app.schemas.skill import SkillCreate


@pytest.fixture
def raw_skill(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    bootstrap()
    skill = skills.create_skill(SkillCreate(
        name='raw-fixture', kind='bundle', scope='global',
        content=json.dumps({'format': 'webui.skill.bundle.v1', 'files': [
            {'path': 'raw-fixture/SKILL.md', 'content':
             '---\nname: raw-fixture\ndescription: raw fixture\n---\nOriginal'},
        ]})))
    return skill.id, Path(home()) / 'skills/raw-fixture'


@pytest.mark.parametrize('byte_range', [None, 'bytes=1-3'])
def test_raw_response_survives_delete_before_send(raw_skill, byte_range):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    sid, root = raw_skill
    (root / 'page.html').write_bytes(b'original')
    response = routes.raw_skill_file(sid, 'page.html')
    skills.delete_skill(sid)
    assert not root.exists()

    app = FastAPI()

    @app.get('/file')
    def deliver():
        return response

    with TestClient(app) as client:
        got = client.get('/file', headers={'Range': byte_range} if byte_range else {})
    assert got.status_code == (206 if byte_range else 200)
    assert got.content == (b'rig' if byte_range else b'original')
    assert got.headers['x-content-type-options'] == 'nosniff'
    policy = got.headers['content-security-policy']
    assert policy.startswith('sandbox ') and 'allow-same-origin' not in policy
    assert response.source.closed


@pytest.mark.parametrize('link_kind', ['file', 'directory', 'internal'])
def test_raw_skill_rejects_symbolic_links(raw_skill, tmp_path, link_kind):
    sid, root = raw_skill
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.bin').write_bytes(b'private bytes')
    if link_kind == 'file':
        (root / 'link.bin').symlink_to(outside / 'secret.bin')
        path = 'link.bin'
    elif link_kind == 'directory':
        (root / 'link').symlink_to(outside, target_is_directory=True)
        path = 'link/secret.bin'
    else:
        (root / 'link.md').symlink_to(root / 'SKILL.md')
        path = 'link.md'
    with pytest.raises((BadRequest, NotFound)):
        skills.raw_skill_file(sid, path)


def test_raw_skill_rejects_traversal_and_missing_files(raw_skill):
    sid, _ = raw_skill
    with pytest.raises(BadRequest):
        skills.raw_skill_file(sid, '../secret.bin')
    with pytest.raises(NotFound):
        skills.raw_skill_file(sid, 'missing.bin')
