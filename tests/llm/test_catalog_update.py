"""Catalog refresh contracts: no provider credentials or public network."""
import asyncio
import json
import shutil
from unittest.mock import AsyncMock, patch

import pytest

from ms_agent.llm import catalog_update as service, model_catalog as catalog


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path))
    monkeypatch.setenv('MS_AGENT_MODEL_CATALOG', 'local')
    monkeypatch.setattr(catalog, '_cache', catalog._UNSET)
    # Keep validator coverage but avoid processing the full catalog each case.
    provider = catalog.validate_bundle()[0]['deepseek']
    return json.dumps({'deepseek': provider}, ensure_ascii=False).encode()


def test_refresh_is_atomic_pinned_and_selects_freshest(isolated, monkeypatch):
    active = catalog.catalog_info()
    monkeypatch.setattr(service, 'download', AsyncMock(return_value=isolated))
    assert asyncio.run(service.update(force=True))['result'] == 'updated'
    assert catalog.catalog_info() == active
    state = service.status()
    assert state['pending']['revision'] != active['revision']
    previous = (service.cache_dir() / 'current').read_bytes()
    monkeypatch.setattr(service, 'download', AsyncMock(return_value=b'{}'))
    assert asyncio.run(service.update(force=True))['result'] == 'failed'
    assert (service.cache_dir() / 'current').read_bytes() == previous
    monkeypatch.setattr(catalog, '_cache', catalog._UNSET)
    assert catalog.catalog_info()['location'] == 'cache'
    assert catalog.catalog_info()['revision'] == state['pending']['revision']
    bundled = catalog.validate_bundle()
    future = (bundled[0], dict(bundled[1], fetched_at='2099-01-01T00:00:00Z'))
    assert service.choose_bundle(future)[1]['location'] == 'bundled'
    (service.cache_dir() / previous.decode().strip() / catalog.SNAPSHOT).write_text('{}')
    assert service.choose_bundle(bundled)[1]['location'] == 'bundled'


def test_refresh_reuses_content_and_keeps_last_distinct_version(isolated, monkeypatch):
    root = service.cache_dir()
    provider = json.loads(isolated)['deepseek']
    download = AsyncMock()
    monkeypatch.setattr(service, 'download', download)

    def refresh(name):
        download.return_value = json.dumps({'deepseek': dict(provider, name=name)}).encode()
        assert asyncio.run(service.update(force=True))['result'] == 'updated'
        return root / (root / 'current').read_text()

    first, second = refresh('A'), refresh('B')
    assert first != second
    assert refresh('B') == second
    assert refresh('A') == first
    current = refresh('C')
    assert set(root.glob('version-*')) == {first, current}
    (current / catalog.SNAPSHOT).write_bytes(b'{}')
    repaired = refresh('C')
    assert service.cached_bundle()[0]['deepseek']['name'] == 'C'
    assert set(root.glob('version-*')) == {first, repaired}


def test_refresh_retries_cleanup_of_legacy_duplicates(isolated, monkeypatch):
    monkeypatch.setattr(service, 'download', AsyncMock(return_value=isolated))
    asyncio.run(service.update(force=True))
    root = service.cache_dir()
    current = root / (root / 'current').read_text()
    duplicate = shutil.copytree(current, root / 'version-duplicate')
    personal = root / 'version-notes'
    personal.mkdir()
    (personal / 'notes').write_text('keep')
    with patch('shutil.rmtree', side_effect=PermissionError):
        assert asyncio.run(service.update(force=True))['result'] == 'updated'
    assert duplicate.exists()
    assert asyncio.run(service.update(force=True))['result'] == 'updated'
    assert set(root.glob('version-*')) == {current, personal}


def test_cancel_and_concurrent_refresh_leave_old_pointer(isolated, monkeypatch):
    async def run():
        entered = asyncio.Event()
        async def download(timeout):
            entered.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(service, 'download', download)
        task = asyncio.create_task(service.update(force=True))
        await entered.wait()
        assert (await service.update(force=True))['result'] == 'busy'
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not (service.cache_dir() / 'current').exists()
        assert not service._UPDATE_LOCK.locked()
    asyncio.run(run())


def test_publish_failure_and_policy_keep_local_fallback(isolated, monkeypatch):
    from ms_agent.utils import atomic_file
    original = atomic_file.atomic_write_text
    def fail_pointer(path, *args, **kwargs):
        if path.name == 'current':
            raise OSError('write interrupted')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(atomic_file, 'atomic_write_text', fail_pointer)
    downloader = AsyncMock(return_value=isolated)
    monkeypatch.setattr(service, 'download', downloader)
    assert asyncio.run(service.update(force=True))['result'] == 'failed'
    assert service.cached_bundle() is None
    assert not list(service.cache_dir().glob('version-*'))
    assert catalog.catalog_info()['available']
    downloader.reset_mock()
    assert asyncio.run(service.update())['result'] == 'cached'
    assert asyncio.run(service.prepare_startup())['result'] == 'local'
    monkeypatch.setenv('MS_AGENT_MODEL_CATALOG', 'bundled')
    assert asyncio.run(service.update(force=True))['result'] == 'disabled'
    downloader.assert_not_called()


def test_failures_are_actionable_and_never_expose_exception_text(isolated, monkeypatch):
    import httpx
    import ssl

    certificate = httpx.ConnectError('private proxy URL and credentials')
    certificate.__cause__ = ssl.SSLCertVerificationError('untrusted issuer')
    denied = httpx.Response(403, request=httpx.Request('GET', catalog.SOURCE))
    for error, code in [(certificate, 'certificate'),
                        (httpx.HTTPStatusError('private URL', request=denied.request,
                                               response=denied), 'http'),
                        (httpx.ReadTimeout('private URL'), 'timeout'),
                        (httpx.ConnectError('private proxy'), 'network'),
                        (ValueError('invalid snapshot'), 'invalid_data'),
                        (PermissionError('private home path'), 'storage')]:
        monkeypatch.setattr(service, 'download', AsyncMock(side_effect=error))
        result = asyncio.run(service.update(force=True))
        assert result == {'result': 'failed', 'error_code': code,
                          'error_type': type(error).__name__}
        assert service.status()['last_check']['error_code'] == code
        assert 'private' not in json.dumps(service.status())
        assert catalog.catalog_info()['available']
