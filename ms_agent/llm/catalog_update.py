# Copyright (c) ModelScope Contributors. All rights reserved.
"""Explicit catalog refresh. Queries remain offline and pinned for the process."""
from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import ssl
import tempfile
import threading
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

from . import model_catalog as catalog

_UPDATE_LOCK = threading.Lock()
_REFRESH_SECONDS = 24 * 3600
_RETRY_SECONDS = 15 * 60


def cache_dir() -> Path:
    from ms_agent.project.paths import global_home
    return global_home() / 'cache' / 'models.dev' / 'v1'


def policy() -> str:
    """auto: source startup refresh; local: cache allowed; bundled: fixed data."""
    value = os.environ.get('MS_AGENT_MODEL_CATALOG', 'auto').lower()
    if value not in ('auto', 'local', 'bundled'):
        raise ValueError(
            'MS_AGENT_MODEL_CATALOG must be auto, local or bundled')
    return value


def _state() -> dict:
    try:
        value = json.loads((cache_dir() / 'state.json').read_text())
        if (not isinstance(value, dict)
                or type(value.get('checked_at')) not in (int, float)
                or not math.isfinite(value['checked_at'])):
            return {}
        return value
    except (OSError, ValueError):
        return {}


def cached_bundle():
    if policy() == 'bundled':
        return None
    try:
        name = (cache_dir() / 'current').read_text().strip()
        if not name or Path(name).name != name or not name.startswith(
                'version-'):
            return None
        return catalog.validate_bundle(cache_dir() / name)
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def choose_bundle(bundled):
    cached = cached_bundle()
    if cached and (not bundled
                   or _timestamp(cached[1]) > _timestamp(bundled[1])):
        return cached[0], dict(cached[1], location='cache')
    if bundled:
        return bundled[0], dict(bundled[1], location='bundled')
    return None


def _timestamp(manifest):
    return datetime.fromisoformat(manifest['fetched_at'].replace(
        'Z', '+00:00'))


def status() -> dict:
    active = catalog.catalog_info()
    try:
        bundled = catalog.validate_bundle(catalog.DATA_DIR)
    except (OSError, ValueError, TypeError, RecursionError):
        bundled = None
    candidate = choose_bundle(bundled)
    pending = candidate[1] if candidate and candidate[1]['revision'] != active[
        'revision'] else None
    return {
        'active': active,
        'pending': pending,
        'policy': policy(),
        'last_check': _state(),
        'updating': _UPDATE_LOCK.locked()
    }


async def download(timeout: float = 8) -> bytes:
    return await catalog.download(timeout)


def _failure(error: Exception) -> dict:
    """Expose actionable categories without leaking URLs or proxy credentials."""
    import httpx

    cause = error
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, ssl.SSLError):
            code = 'certificate'
            break
        cause = cause.__cause__ or cause.__context__
    else:
        timeout_types = (TimeoutError, asyncio.TimeoutError,
                         httpx.TimeoutException)
        if isinstance(error, timeout_types):
            code = 'timeout'
        elif isinstance(error, httpx.HTTPStatusError):
            code = 'http'
        elif isinstance(error, httpx.RequestError):
            code = 'network'
        elif isinstance(error, OSError):
            code = 'storage'
        elif isinstance(error, (ValueError, TypeError, RecursionError)):
            code = 'invalid_data'
        else:
            code = 'unknown'
    return {
        'result': 'failed',
        'error_type': type(error).__name__,
        'error_code': code
    }


def _cache_versions(root: Path, current: str,
                    digest: str) -> tuple[Path | None, set[Path]]:
    """Return the matching version and paths outside the two-version cache."""
    versions = set()
    candidates = []
    files = {catalog.SNAPSHOT, catalog.MANIFEST, 'LICENSE'}
    for path in root.glob('version-*'):
        # Never follow directory links or prune unrelated files.
        with suppress(OSError, ValueError, RecursionError):
            if path.is_symlink() or path.resolve() != path:
                continue
            entries = list(path.iterdir())
            if {p.name for p in entries} != files:
                continue
            if any(p.is_symlink() or not p.is_file() for p in entries):
                continue
            versions.add(path)
            info = catalog._read_manifest(path)
            candidates.append((path.name == current, _timestamp(info), path,
                               info['sha256'] == digest))

    # Prefer the active pointer over timestamps. Check full contents only
    # for candidates we might keep, even when upgrading a large old cache.
    reusable = previous = None
    for _, _, path, matches in sorted(candidates, reverse=True):
        if (matches and reusable) or (not matches and previous):
            continue
        try:
            catalog.validate_bundle(path)
        except (OSError, ValueError, TypeError, RecursionError):
            continue
        if matches:
            reusable = path
        else:
            previous = path
    return reusable, versions - {reusable, previous}


def _publish(raw: bytes, fetched_at: str) -> dict:
    from ms_agent.utils.atomic_file import (atomic_write_bytes,
                                            atomic_write_json,
                                            atomic_write_text)

    manifest = catalog.manifest_for(raw, fetched_at)
    root = cache_dir().resolve()
    root.mkdir(parents=True, exist_ok=True)
    current = ''
    with suppress(OSError, ValueError):
        current = (root / 'current').read_text().strip()
    reusable, expired = _cache_versions(root, current, manifest['sha256'])
    if reusable:
        # Renew freshness without rewriting the snapshot or its license.
        version = reusable
        original = (version / catalog.MANIFEST).read_bytes()
        atomic_write_json(version / catalog.MANIFEST, manifest, fsync=True)
    else:
        version = _install(root, raw, manifest)

    if version.name != current:
        try:
            atomic_write_text(root / 'current', version.name, fsync=True)
        except OSError:
            # A failed switch must not change which previous version is newest.
            if reusable:
                atomic_write_bytes(version / catalog.MANIFEST, original)
            else:
                shutil.rmtree(version, ignore_errors=True)
            raise
    for path in expired:
        with suppress(OSError):
            shutil.rmtree(path)
    return manifest


def _install(root: Path, raw: bytes, manifest: dict) -> Path:
    from ms_agent.utils.atomic_file import atomic_write_json

    with tempfile.TemporaryDirectory(
            prefix='.download-', dir=root) as temporary:
        stage = Path(temporary)
        for name, data in ((catalog.SNAPSHOT, raw),
                           ('LICENSE',
                            (catalog.DATA_DIR / 'LICENSE').read_bytes())):
            with (stage / name).open('wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        atomic_write_json(stage / catalog.MANIFEST, manifest, fsync=True)
        catalog.validate_bundle(stage)
        # Publish the entire validated directory before switching the pointer.
        version = root / ('version-' + stage.name.removeprefix('.download-'))
        os.replace(stage, version)
        return version


async def update(*, force: bool = False, timeout: float = 8) -> dict:
    """Refresh user data only; cancellation never publishes a partial download."""
    from ms_agent.utils.atomic_file import atomic_write_json
    from ms_agent.utils.file_lock import file_lock

    if policy() == 'bundled':
        return {'result': 'disabled'}
    if not _UPDATE_LOCK.acquire(blocking=False):
        return {'result': 'busy'}
    try:
        with file_lock(cache_dir() / 'update', timeout=0):
            previous = _state()
            interval = _REFRESH_SECONDS if previous.get(
                'result') == 'updated' else _RETRY_SECONDS
            if (not force and
                    time.time() - previous.get('checked_at', 0) < interval):
                if previous.get('result') != 'updated' or cached_bundle():
                    return {'result': 'cached'}
            try:
                raw = await download(timeout)
                # No await after this cancellation checkpoint until publication.
                await asyncio.sleep(0)
                manifest = _publish(raw,
                                    datetime.now(timezone.utc).isoformat())
                result = {
                    'result': 'updated',
                    'revision': manifest['revision']
                }
            except asyncio.CancelledError:
                raise
            except Exception as error:
                result = _failure(error)
            atomic_write_json(
                cache_dir() / 'state.json',
                dict(result, checked_at=time.time()),
                fsync=True)
            return result
    except TimeoutError:
        return {'result': 'busy'}
    except OSError as error:
        return _failure(error)
    finally:
        _UPDATE_LOCK.release()


async def prepare_startup() -> dict:
    """Run before registry initialization. Installed distributions stay local."""
    source = (Path(catalog.__file__).resolve().parents[2]
              / 'setup.py').is_file()
    if policy() == 'auto' and source:
        return await update()
    return {'result': 'local'}
