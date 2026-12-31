# Copyright (c) ModelScope Contributors. All rights reserved.
import os
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional


class SkillSourceType(Enum):
    LOCAL_DIR = 'local'
    MODELSCOPE = 'modelscope'
    GIT = 'git'


@dataclass
class SkillSource:
    type: SkillSourceType
    path: Optional[str] = None
    repo_id: Optional[str] = None
    url: Optional[str] = None
    revision: Optional[str] = None
    subdir: Optional[str] = None
    enabled: bool = True
    origin: str = 'config'
    plugin_id: Optional[str] = None
    capability: Optional[str] = None


_MODELSCOPE_URI_RE = re.compile(
    r'^modelscope://(?P<repo>[^@#]+)(?:@(?P<rev>[^#]+))?(?:#(?P<sub>.+))?$')

# Skill pages are served from these hosts; the Skill repo is the first two
# path segments after ``/skills/``.
_MODELSCOPE_SKILL_URL_RE = re.compile(
    r'^https?://(?:www\.)?(?P<host>modelscope\.(?:cn|ai))/skills(?P<path>/.*)?$'
)

# A Skill repo identifier as accepted by the hub.
_OWNER_REPO_RE = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')

_AT_PREFIX_RE = re.compile(r'^@(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)$')


def _skill_url_repo_id(raw: str) -> Optional[str]:
    """Return the Skill repo id addressed by a ModelScope Skill page URL.

    The repo id is ``owner/repo``; the trailing route (``/files``,
    ``/tree/<rev>``, ...), the query string and the fragment describe the web
    page, not the repository, so they are ignored. The two segments after
    ``/skills/`` are read as written, so an address with an empty segment,
    such as ``/skills//owner/repo/files``, is not mistaken for the repo
    ``repo/files``. Returns ``None`` when *raw* is not a Skill page URL or
    does not carry a well-formed repo id.
    """
    m = _MODELSCOPE_SKILL_URL_RE.match(raw)
    if not m:
        return None
    # Cut the query string and the fragment first; ``urlsplit`` cannot be used
    # here because it reads a leading ``//`` as a network location and would
    # turn ``//owner/repo`` into ``/repo``.
    path = (m.group('path') or '/').split('#', 1)[0].split('?', 1)[0]
    segments = path[1:].split('/', 2)[:2]
    if len(segments) < 2:
        return None
    repo_id = '/'.join(segments)
    return repo_id if _OWNER_REPO_RE.match(repo_id) else None


def _looks_like_path(raw: str) -> bool:
    """Return True when *raw* is clearly meant to be a local filesystem path
    rather than a hub identifier (e.g. starts with ``/``, ``./``, ``~``, or
    contains path separators that don't match the ``owner/repo`` pattern).
    """
    return raw.startswith(('/', './', '../', '~'))


def parse_skill_source(raw: str) -> SkillSource:
    """Parse a raw string into a SkillSource.

    Supported formats (checked in order):
      - /abs/path  or  ./rel/path  or  ~/path     -> LOCAL_DIR
      - modelscope://owner/repo[@rev][#subdir]     -> MODELSCOPE
      - https://modelscope.cn/skills/owner/repo    -> MODELSCOPE
      - @owner/repo  (CLI shorthand)               -> MODELSCOPE
      - https://... or git://...                   -> GIT
      - owner/repo  (when path does not exist)     -> MODELSCOPE
      - anything else                              -> LOCAL_DIR
    """
    if _looks_like_path(raw):
        resolved = str(Path(raw).expanduser().resolve())
        return SkillSource(type=SkillSourceType.LOCAL_DIR, path=resolved)

    m = _MODELSCOPE_URI_RE.match(raw)
    if m:
        return SkillSource(
            type=SkillSourceType.MODELSCOPE,
            repo_id=m.group('repo'),
            revision=m.group('rev'),
            subdir=m.group('sub'),
        )

    repo_id = _skill_url_repo_id(raw)
    if repo_id:
        return SkillSource(
            type=SkillSourceType.MODELSCOPE,
            repo_id=repo_id,
        )

    m = _AT_PREFIX_RE.match(raw)
    if m:
        return SkillSource(
            type=SkillSourceType.MODELSCOPE,
            repo_id=m.group('repo'),
        )

    if raw.startswith(('https://', 'http://', 'git://')):
        return SkillSource(type=SkillSourceType.GIT, url=raw)

    if _OWNER_REPO_RE.match(raw) and not os.path.exists(raw):
        return SkillSource(type=SkillSourceType.MODELSCOPE, repo_id=raw)

    resolved = str(Path(raw).resolve()) if not os.path.isabs(raw) else raw
    return SkillSource(type=SkillSourceType.LOCAL_DIR, path=resolved)
