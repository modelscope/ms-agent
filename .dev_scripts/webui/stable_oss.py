#!/usr/bin/env python3
# Copyright (c) ModelScope Contributors. All rights reserved.
"""Mirror an existing stable PyPI wheel after verifying its Git and ACR provenance."""
import argparse
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from development_version import RELEASE
import oss_distribution as delivery
from publish_webui_release import REGISTRY_IMAGE


def read_public(operation, *args):
    """Retry transport failures and delayed PyPI visibility, never provenance errors."""
    for attempt in range(3):
        try:
            return operation(*args)
        except (subprocess.SubprocessError, urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            if attempt == 2 or isinstance(getattr(exc, 'reason', None), ssl.SSLCertVerificationError):
                raise
            if isinstance(exc, urllib.error.HTTPError) and exc.code not in (404, 408, 429, 500, 502, 503, 504):
                raise
            time.sleep(2 ** (attempt + 1))


def tag_commit(version):
    # Resolve annotated and lightweight tags without checking out historical code.
    ref = 'refs/tags/v' + version
    refs = subprocess.check_output(
        ['git', 'ls-remote', '--exit-code', 'https://github.com/modelscope/ms-agent.git',
         ref, ref + '^{}'], text=True, timeout=60, stderr=subprocess.PIPE)
    commits = {name: sha for sha, name in (line.split() for line in refs.splitlines())}
    return commits.get(ref + '^{}', commits[ref])


def image_receipt(version, commit, expected_digest):
    target = REGISTRY_IMAGE + ':' + version
    inspect = ['docker', 'buildx', 'imagetools', 'inspect']
    raw = subprocess.check_output(inspect + ['--raw', target], timeout=120, stderr=subprocess.PIPE)
    digest = REGISTRY_IMAGE + '@sha256:' + hashlib.sha256(raw).hexdigest()
    if expected_digest is not None and expected_digest != digest:
        raise ValueError('ACR tag changed after publication')
    # This pipeline publishes one linux/amd64 image. Read its config by immutable digest.
    image_id = json.loads(raw)['config']['digest']
    config = json.loads(subprocess.check_output(
        inspect + ['--format', '{{json .Image}}', digest], timeout=120, stderr=subprocess.PIPE))
    labels = config['config']['Labels']
    if (not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id)
            or labels['org.opencontainers.image.revision'] != commit
            or labels['org.opencontainers.image.version'] != version):
        raise ValueError('ACR image does not match the release')
    return {'image': target, 'image_digest': digest, 'image_id': image_id,
            'wheel_sha256': labels['com.modelscope.ms-agent.wheel-sha256']}


def download_wheel(directory, version, commit, expected_hash):
    wheel = directory / f'ms_agent-{version}-py3-none-any.whl'
    with urllib.request.urlopen(f'https://pypi.org/pypi/ms-agent/{version}/json', timeout=30) as response:
        files = json.load(response)['urls']
    package, = [item for item in files if item['filename'] == wheel.name]
    url = urllib.parse.urlsplit(package['url'])
    if (package['yanked'] or package['digests']['sha256'] != expected_hash
            or (url.scheme, url.netloc) != ('https', 'files.pythonhosted.org')):
        raise ValueError('The published PyPI wheel is unavailable or differs from ACR')
    with urllib.request.urlopen(package['url'], timeout=120) as response, wheel.open('wb') as stream:
        shutil.copyfileobj(response, stream)
    if delivery.sha256(wheel) != expected_hash:
        raise ValueError('Downloaded wheel checksum mismatch')
    with zipfile.ZipFile(wheel) as archive:
        manifest = json.loads(archive.read('ms_agent/webui/RESOURCE-MANIFEST.json'))
    if manifest['sdk_commit'] != commit or manifest['sdk_version'] != version:
        raise ValueError('Wheel does not match the release')
    return wheel


def mirror(store, version, *, commit=None, image_digest=None):
    if not version.isascii() or not re.fullmatch(RELEASE, version):
        raise ValueError('Only stable X.Y.Z releases can be mirrored')
    if commit is None and image_digest is None:
        print('Resolving the published release tag')
        commit = read_public(tag_commit, version)
    elif not commit or not image_digest:
        raise ValueError('A release needs both the tag commit and ACR receipt')
    if not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise ValueError('Invalid release commit')
    print('Checking the published ACR image')
    image = read_public(image_receipt, version, commit, image_digest)
    checksum = image.pop('wheel_sha256')
    with tempfile.TemporaryDirectory(dir=store.state) as temp:
        print('Checking the published PyPI wheel')
        wheel = read_public(download_wheel, Path(temp), version, commit, checksum)
        print('Mirroring verified release to OSS')
        receipt = delivery.store_wheel(store, wheel, version, commit, checksum)
        delivery.record_delivery(store, {**receipt, **image})
    print('Matching stable wheel/image delivery completed: ' + version)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('version')
    parser.add_argument('--backfill', action='store_true')
    parser.add_argument('--commit')
    parser.add_argument('--image-digest')
    args = parser.parse_args()
    if args.backfill:
        if args.commit is not None or args.image_digest is not None:
            parser.error('Backfill resolves its own tag and image')
    elif not args.commit or not args.image_digest:
        parser.error('Provide both --commit and --image-digest or explicitly select --backfill')
    root = Path(os.environ.get('MS_AGENT_OSS_ROOT', ''))
    if not root.is_absolute():
        parser.error('Set MS_AGENT_OSS_ROOT to an absolute directory')
    os.umask(0o077)
    try:
        mirror(delivery.OssStore(root), args.version, commit=args.commit, image_digest=args.image_digest)
    except delivery.OssError as exc:
        parser.exit(1, str(exc) + '\n')
    except Exception:
        # Never log private OSS locations, remote responses or command arguments.
        parser.exit(1, 'Stable delivery failed. Check the tag, ACR, PyPI and runner configuration.\n')


if __name__ == '__main__':
    main()
