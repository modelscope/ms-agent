"""One stable working copy and one undo target per managed Skill.

A filesystem notification arrives *after* the writer changed the directory.
Keep immutable snapshots outside the live tree, and publish their references
together in the installation record. The upstream digest is independent.
"""
from __future__ import annotations

import shutil
import uuid
from datetime import datetime, timezone

from .content import copy_content, manifest
from .models import SkillManagementError


def snapshot(state, directory):
    identity = uuid.uuid4().hex
    root = state / 'snapshots' / identity
    root.mkdir(mode=0o700, parents=True)
    try:
        digest = copy_content(directory, root / 'content')
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return {'id': identity, 'digest': digest, 'snapshot': True}


def location(state, ref):
    identity = ref['id']
    if not isinstance(identity,
                      str) or uuid.UUID(hex=identity).hex != identity:
        raise SkillManagementError('STATE_INVALID', 'Invalid snapshot ID.')
    return state / ('snapshots'
                    if ref.get('snapshot') else 'backups') / identity


def discard(state, old, keep):
    """Run only after publication or rollback. The stable copy may now be undo."""

    def paths(row):
        return {
            location(state, row[k])
            for k in ('snapshot', 'backup') if row and row.get(k)
        }

    for path in paths(old) - paths(keep):
        shutil.rmtree(path, ignore_errors=True)


def backup(ref, row):
    return {
        **ref,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'record': {
            k: row[k]
            for k in ('source', 'installed', 'baseline_known', 'content_name')
            if k in row
        },
    }


def edited(state, target, old, previous=None):
    """Stage a complete edit. An importer can supply the pre-swap directory."""
    row = dict(old or {})
    current = manifest(target)[0]
    stable = row.get('snapshot')
    if previous is not None:
        # Even a pending edit is the undo target of a confirmed overwrite.
        before = manifest(previous)[0]
        if before != current and (not stable or stable['digest'] != before):
            stable = snapshot(state, previous)
            row['backup'] = backup(stable, row)
    if stable and stable['digest'] == current:
        return None
    try:
        row['snapshot'] = snapshot(state, target)
        if row['snapshot']['digest'] != current:
            raise SkillManagementError('PLAN_STALE',
                                       'Skill is still changing.')
        if stable:
            row['backup'] = backup(stable, row)
        row['generation'] = row.get('generation', 0) + 1
        row['runtime_skill_id'] = target.name
        if row.get('source'):
            baseline = row['installed']['content_digest']
            status = ('unknown' if not row.get('baseline_known', True) else
                      'clean' if current == baseline else 'modified')
            # A first scan of an edited pre-snapshot install must keep the
            # verified, pinned revision available until a real backup exists.
            if not stable and not row.get('backup') and status == 'modified':
                row['legacy_restore'] = True
            else:
                row.pop('legacy_restore', None)
            row['update'] = {**row.get('update', {}), 'local_status': status}
        else:
            row.update(source=None, installed={'content_digest': current})
        return row
    except BaseException:
        discard(state, row, old)
        raise
