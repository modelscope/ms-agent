"""Skill raw responses own stable descriptors, not replaceable tree paths."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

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


def _scope(headers=()):
    return {'type': 'http', 'method': 'GET', 'headers': list(headers),
            'extensions': {'http.response.pathsend': {}}}


async def _receive():
    raise AssertionError('file responses must not read the request body')


@pytest.mark.parametrize('name,ctype,range_header', [
    ('page.html', 'text/html', None),
    ('asset.bin', 'application/octet-stream', None),
    ('source.ts', 'text/typescript', None),
    ('asset.bin', 'application/octet-stream', 'bytes=65530-65549'),
])
def test_raw_response_survives_coordinated_delete_before_send(
        raw_skill, name, ctype, range_header):
    sid, root = raw_skill
    (root / 'assets').mkdir()
    # More than two response chunks, including non-UTF-8 bytes and a short tail.
    content = bytes(range(256)) * 600 + b'original complete tail'
    target = root / 'assets' / name
    target.write_bytes(content)
    prepared, deleted = Event(), Event()
    messages, responses = [], []

    async def send(message):
        assert deleted.is_set(), 'response started before deletion completed'
        messages.append(message)

    def respond():
        response = routes.raw_skill_file(sid, f'assets/{name}')
        responses.append(response)
        prepared.set()
        assert deleted.wait(5)
        headers = () if range_header is None else (
            (b'range', range_header.encode()),)
        asyncio.run(response(_scope(headers), _receive, send))

    with ThreadPoolExecutor(max_workers=1) as pool:
        sending = pool.submit(respond)
        try:
            assert prepared.wait(5)
            # This is the real SDK-coordinated mutation, not a mocked unlink.
            # It must finish while the response still owns its source descriptor.
            skills.delete_skill(sid)
            assert not root.exists()
        finally:
            deleted.set()
        sending.result(5)

    response = responses[0]
    assert response.source.closed
    start = messages[0]
    headers = dict(start['headers'])
    assert headers[b'content-type'].decode().startswith(ctype)
    assert headers[b'x-content-type-options'] == b'nosniff'
    if ctype == 'text/html':
        assert headers[b'content-security-policy'].startswith(b'sandbox ')
        assert b'allow-same-origin' not in headers[b'content-security-policy']
    else:
        assert b'content-security-policy' not in headers
    chunks = [message['body'] for message in messages[1:]]
    expected = content if range_header is None else content[65530:65550]
    assert b''.join(chunks) == expected
    assert int(headers[b'content-length']) == len(expected)
    assert start['status'] == (200 if range_header is None else 206)
    assert all(len(chunk) <= response.chunk_size for chunk in chunks)
    assert messages[-1]['more_body'] is False
    assert all(message['type'] == 'http.response.body' for message in messages[1:])
    if range_header is not None:
        assert headers[b'content-range'] == f'bytes 65530-65549/{len(content)}'.encode()
    else:
        assert len(chunks) >= 3


@pytest.mark.parametrize('failure', [RuntimeError, asyncio.CancelledError])
def test_raw_response_closes_source_when_send_fails(raw_skill, failure):
    sid, _ = raw_skill
    response = routes.raw_skill_file(sid, 'SKILL.md')

    async def failed_send(message):
        if message['type'] == 'http.response.body':
            raise failure('interrupted send')

    with pytest.raises(failure, match='interrupted send'):
        asyncio.run(response(_scope(), _receive, failed_send))
    assert response.source.closed


def test_raw_response_closes_source_when_construction_fails(raw_skill, monkeypatch):
    sid, _ = raw_skill
    opened = []
    original = skills.raw_skill_file

    def capture(*args):
        result = original(*args)
        opened.append(result[0])
        return result

    def fail(*args):
        raise RuntimeError('response construction failed')

    monkeypatch.setattr(skills, 'raw_skill_file', capture)
    monkeypatch.setattr(routes, '_RawFileResponse', fail)
    with pytest.raises(RuntimeError, match='response construction failed'):
        routes.raw_skill_file(sid, 'SKILL.md')
    assert len(opened) == 1 and opened[0].closed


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
