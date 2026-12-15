# Copyright (c) ModelScope Contributors. All rights reserved.
"""Outbound secret redaction and structural scrubbing, shared SDK-wide.

Moved verbatim from ``ms_agent.agent_hub`` (``_secrets.py`` plus the
pre-WorkspaceSpec part of ``_workspace.py``) when the agent-hub business logic
was delegated to poly-core. Pure functions, no framework or hub coupling;
consumers include ``ms_agent.command`` display paths and
``ms_agent.utils.history_secrets``.

Two layers live here:

* **Structural scrubbers** -- config-shaped text/trees, by key name:
  :func:`is_secret_key`, :func:`scrub_url_secrets`, :func:`scrub_args_secrets`,
  :func:`scrub_yaml_secrets`, :func:`scrub_json_secrets`,
  :func:`scrub_toml_secrets` and their line helpers. A shape-triggered file is
  cleaned inside that subtree only: the shared vocabulary blanks any key named
  ``tokens`` / ``keys``, which would destroy data in a skill's JSON fixture or
  a memory dump.
* **Content-driven redaction** (:func:`redact_outbound` / :func:`redact_text`)
  -- picks by CONTENT instead of path:

  * **Tier A** -- config-shaped files, by name (``mcp.json``) or by an
    ``mcpServers`` shape trigger, get the structural scrubbers. A
    shape-triggered file is cleaned inside that subtree only.
  * **Tier B** -- every other text file gets high-confidence secret VALUES
    replaced with ``[REDACTED:<kind>]``, under a narrower name vocabulary and a
    value gate tuned to leave documentation alone.

Contract: never raises (the watch daemon swallows exceptions, so a raise would
silently stop all syncing); returns the ORIGINAL bytes object when nothing was
redacted (``drop_unchanged_defaults`` and the sha256 push-skip both compare
bytes); deterministic and idempotent (the watcher baselines the sanitized sha);
outbound only (``sanitize_inbound_file`` also serves local ``convert`` writes,
where redaction would strip the user's own keys from the converted agent).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
from collections import Counter, OrderedDict
from typing import NamedTuple

from ms_agent.utils.logger import get_logger

logger = get_logger()

__all__ = [
    'Finding',
    'is_secret_key',
    'name_strength',
    'redact_outbound',
    'redact_text',
    'scrub_args_secrets',
    'scrub_json_secrets',
    'scrub_scalar_url_token',
    'scrub_toml_array_args',
    'scrub_toml_secrets',
    'scrub_url_secrets',
    'scrub_yaml_secrets',
]


class Finding(NamedTuple):
    """One redacted secret: kind and key name, never the secret text itself.

    ``line`` is 1-based, or 0 for a Tier A structural scrub, which has no
    single location.
    """
    rel: str
    kind: str
    line: int
    name: str


_SECRET_KEY_RE = re.compile(
    r'(?:^|[_-])'
    r'(?:api[_-]?keys?|apikeys?|access[_-]?keys?|secret[_-]?keys?|'
    r'client[_-]?secrets?|access[_-]?tokens?|auth[_-]?tokens?|token[_-]?file|'
    r'authorization|bearer|cookies?|session[_-]?ids?|sessionids?|'
    r'keys?|tokens?|secrets?|passwords?|passwd|credentials?|sk)$',
    re.IGNORECASE,
)


def is_secret_key(name: str) -> bool:
    """Whether a config key name denotes a machine-local secret to blank.

    Shared by every framework's config sanitizer so the inbound and outbound
    paths use one secret vocabulary. See :data:`_SECRET_KEY_RE` for the exact
    (secret-suffix) matching policy.
    """
    return bool(_SECRET_KEY_RE.search(name.strip()))


# Mapping keys whose VALUES are secret bags regardless of the inner key names:
# ``env`` (MCP server environment variables) and ``headers`` (HTTP headers are
# bearer credentials in disguise -- their names are arbitrary, e.g. a gateway
# may demand ``X-Auth-Code``, which no key-name vocabulary could enumerate).
# Every scrubber blanks the whole mapping, keeping only the key names.
SECRET_BAG_KEYS = frozenset(('env', 'headers'))

# Keys whose LIST value is a stdio command line to scrub positionally
# (``args`` and its common alias ``argv``) -- shared by every scrubber.
ARGS_LIST_KEYS = ('args', 'argv')

_URL_RE = re.compile(r'^[A-Za-z][A-Za-z0-9+.\-]*://')

# Query-parameter names treated as secrets BEYOND :func:`is_secret_key`:
# an OAuth ``code`` or a request ``signature`` is a credential in a URL even
# though a bare config key named ``code`` is not (too broad for the global
# vocabulary). Header names need no counterpart -- they have the bag rule.
_URL_SECRET_PARAMS = frozenset(('sig', 'signature', 'pwd', 'code'))


def scrub_url_secrets(url: str) -> str:
    """Strip credentials embedded in a URL, leaving the rest byte-identical.

    Three carriers are removed:

    * userinfo passwords -- ``https://user:pass@host`` becomes
      ``https://user@host`` (the username is kept);
    * bare userinfo -- ``https://<token>@host`` (no colon) is dropped
      entirely: colon-less userinfo is how PAT-style tokens travel
      (``https://ghp_xxx@host``) and cannot be told from a username, so
      fail-closed wins;
    * query parameters whose NAME matches :func:`is_secret_key` or
      :data:`_URL_SECRET_PARAMS` -- the name is kept and the VALUE blanked
      (``?api_key=X&model=y`` -> ``?api_key=&model=y``), mirroring how
      headers / env / args keep names and blank values.

    Only a string that IS a bare absolute URL is processed: it must start
    with ``scheme://`` and contain no whitespace, so free text that merely
    CONTAINS a URL (a prompt sentence, a doc note) is never truncated or
    rewritten, and a ``URL # comment`` scalar is handled by the caller's
    comment split. Non-secret URLs round-trip byte-identically; malformed
    input is returned as-is (this helper must never raise on the outbound
    path).
    """
    if not isinstance(url, str) or not _URL_RE.match(url):
        return url
    if re.search(r'\s', url):
        return url
    scheme, sep, rest = url.partition('://')
    # The authority ends at the first '/', '?' or '#'.
    cut = len(rest)
    for ch in ('/', '?', '#'):
        idx = rest.find(ch)
        if idx != -1:
            cut = min(cut, idx)
    authority, tail = rest[:cut], rest[cut:]
    at = authority.rfind('@')
    if at != -1:
        userinfo = authority[:at]
        user, colon, password = userinfo.partition(':')
        if colon and password:
            authority = (f'{user}@' if user else '') + authority[at + 1:]
        elif userinfo:
            # Bare userinfo (no colon): indistinguishable from a token.
            authority = authority[at + 1:]
    path = tail
    query = fragment = ''
    if '#' in path:
        path, frag = path.split('#', 1)
        fragment = '#' + frag
    if '?' in path:
        path, q = path.split('?', 1)
        pairs = []
        for p in q.split('&'):
            name = p.split('=', 1)[0]
            if p and (is_secret_key(name)
                      or name.lower() in _URL_SECRET_PARAMS):
                pairs.append(name + '=')
            else:
                pairs.append(p)
        query = '?' + '&'.join(pairs)
    return f'{scheme}{sep}{authority}{path}{query}{fragment}'


_SECRET_FLAG_RE = re.compile(r'^-{1,2}[A-Za-z][\w.\-]*$')


def scrub_args_secrets(args: list) -> list:
    """Blank secrets passed on a stdio command line (an ``args`` list).

    Three spellings are covered:

    * ``--api-key VALUE`` -- when a flag's name matches
      :func:`is_secret_key`, the FOLLOWING element (the value) is blanked;
    * ``--api-key=VALUE`` / ``-token=VALUE`` -- the value after ``=`` is
      blanked in place (dash count does not matter);
    * ``NAME=VALUE`` -- env-style assignments like the ones docker ``-e``
      forwards (``["-e", "GITHUB_TOKEN=ghp_x"]``): NAME is checked against
      the vocabulary and the value blanked, keeping the ``NAME=`` prefix.

    Elements containing ``://`` are URLs, never NAME=VALUE pairs -- they are
    left to the callers' URL pass. Non-secret elements pass through as-is;
    non-string items are untouched.
    """
    if not isinstance(args, list):
        return args
    out = list(args)
    n = len(out)
    i = 0
    while i < n:
        item = out[i]
        if isinstance(item, str):
            if '=' in item and '://' not in item:
                name = item.partition('=')[0]
                if is_secret_key(name.lstrip('-')):
                    out[i] = name + '='
            elif _SECRET_FLAG_RE.match(item):
                name = item.lstrip('-')
                if is_secret_key(name) and i + 1 < n \
                        and isinstance(out[i + 1], str) \
                        and not _SECRET_FLAG_RE.match(out[i + 1]):
                    out[i + 1] = ''
                    i += 1
        i += 1
    return out


def _split_inline_comment(val: str) -> tuple[str, str]:
    """Split a trailing ``# ...`` comment off a scalar value.

    A ``#`` opens a comment only outside quotes and either at the start of
    the value or right after whitespace (the YAML/TOML rule), so
    ``https://h/p#frag`` and ``"a # b"`` keep their ``#``. Returns
    ``(value_region, comment)`` where *comment* is ``''`` when there is no
    comment; *value_region* keeps any whitespace that preceded the ``#``.
    """
    quote = ''
    for idx, ch in enumerate(val):
        if quote:
            if ch == quote:
                quote = ''
        elif ch in '\'"':
            quote = ch
        elif ch == '#' and (idx == 0 or val[idx - 1] in ' \t'):
            return val[:idx], val[idx:]
    return val, ''


def scrub_scalar_url_token(val: str) -> str:
    """Scrub credentials in a URL scalar, keeping quotes/whitespace/comment.

    Used by the line-based YAML/TOML scrubbers on raw ``key: value``
    captures: the value may carry surrounding whitespace, quotes and a
    trailing ``# comment``. The comment is split off FIRST (outside quotes)
    so ``url: https://h?token=X # note`` scrubs the URL part only -- the
    comment is re-appended verbatim instead of being glued into the value.
    Returns *val* byte-identical unless a secret was actually removed.
    """
    region, comment = _split_inline_comment(val)
    lead = region[:len(region) - len(region.lstrip())]
    trail = region[len(region.rstrip()):]
    core = region.strip()
    quote = ''
    if len(core) >= 2 and core[0] == core[-1] and core[0] in '\'"':
        quote = core[0]
        core = core[1:-1]
    cleaned = scrub_url_secrets(core)
    if cleaned == core:
        return val
    return f'{lead}{quote}{cleaned}{quote}{trail}{comment}'


def _scrub_yaml_flow_args(val: str) -> str:
    """Positional scrub of a flow-style ``args: [-y, srv, --api-key, X]``.

    Returns the rewritten value text (brackets included) or *val* unchanged
    when nothing secret was found. Items may be quoted; quotes are stripped
    for flag detection and dropped in the (rewritten) output. Mirrors
    :func:`scrub_args_secrets` plus URL scrubbing of each item.
    """
    lead = val[:len(val) - len(val.lstrip())]
    body = val.strip()
    if not body.startswith('['):
        return val
    end = body.find(']')
    if end == -1:
        return val
    inner, trail = body[1:end], body[end + 1:]
    items = [it.strip() for it in inner.split(',')] if inner.strip() else []
    norm = []
    for it in items:
        if len(it) >= 2 and it[0] == it[-1] and it[0] in '\'"':
            norm.append(it[1:-1])
        else:
            norm.append(it)
    scrubbed = [scrub_url_secrets(it) for it in scrub_args_secrets(norm)]
    if scrubbed == norm:
        return val
    parts = []
    for orig, norm_it, scrub_it in zip(items, norm, scrubbed):
        if scrub_it == norm_it:
            parts.append(orig)
        elif scrub_it == '':
            parts.append("''")
        else:
            parts.append(scrub_it)
    return f'{lead}[{", ".join(parts)}]{trail}'


def scrub_toml_array_args(val: str) -> str:
    """Positional scrub of a single-line TOML ``args = ["-y", "--token", X]``.

    Like :func:`_scrub_yaml_flow_args` but TOML strings must stay quoted, so
    each item keeps (or receives) its quotes in the rewritten output. Returns
    *val* unchanged when nothing secret was found.
    """
    lead = val[:len(val) - len(val.lstrip())]
    body = val.strip()
    if not body.startswith('['):
        return val
    end = body.find(']')
    if end == -1:
        return val
    inner, trail = body[1:end], body[end + 1:]
    items = [it.strip() for it in inner.split(',') if it.strip()]
    norm, quotes = [], []
    for it in items:
        if len(it) >= 2 and it[0] == it[-1] and it[0] in '\'"':
            quotes.append(it[0])
            norm.append(it[1:-1])
        else:
            quotes.append('"')
            norm.append(it)
    scrubbed = [scrub_url_secrets(it) for it in scrub_args_secrets(norm)]
    if scrubbed == norm:
        return val
    parts = []
    for orig, norm_it, scrub_it, q in zip(items, norm, scrubbed, quotes):
        if scrub_it == norm_it:
            parts.append(orig)
        else:
            parts.append(f'{q}{scrub_it}{q}')
    return f'{lead}[{", ".join(parts)}]{trail}'


def scrub_yaml_secrets(text: str) -> str:
    """Blank secret values in a YAML config *text*, line-by-line.

    Regex/line based (not a YAML round-trip) so user comments, key order and
    formatting are preserved -- only the secret *values* are cleared. Rules
    per ``key: value`` line:

    * a key whose name matches :func:`is_secret_key` -> value cleared, anywhere
      in the tree (e.g. top-level ``model.api_key`` or ``llm.modelscope_api_key``);
    * every scalar nested inside an ``env`` or ``headers`` mapping
      (:data:`SECRET_BAG_KEYS`) -> value cleared regardless of key name, at
      ANY depth (those blocks are free-form secret bags where API keys live
      under arbitrary names) -- same policy as the JSON/TOML scrubbers;
    * any scalar that IS a bare absolute URL -> userinfo credentials and
      secret query parameters stripped (:func:`scrub_url_secrets`), wherever
      it lives (``base_url``, MCP ``url``, ...); a trailing ``# comment`` is
      split off first so it is never glued into the value;
    * ``args`` lists anywhere (block ``- item`` and flow ``[a, b]`` styles)
      -> secret flag values, ``NAME=VALUE`` env assignments and URL items are
      scrubbed, mirroring :func:`scrub_args_secrets`.

    Beyond simple ``key: <scalar>`` lines the scrubber also covers the other
    legal spellings a secret can hide in:

    * flow mappings (``llm: {api_key: X, model: y}``) -- secret pairs inside
      the braces are cleared in place; an ``env: {...}`` / ``headers: {...}``
      flow mapping is cleared wholesale, and URL values inside are scrubbed;
    * block/folded scalars (``api_key: |`` / ``>`` and their chomping
      variants) -- the opener is blanked and the indented content lines that
      carry the secret are dropped;
    * a block opener carrying an inline comment (``mcp_servers:  # remote``)
      is still recognized as an opener.

    Comments, blank lines and non-secret lines are emitted verbatim.

    Shared by every framework whose config is YAML (hermes ``config.yaml``,
    ms-agent ``config.yaml`` / ``agent.yaml``) so they use one secret vocabulary.
    """
    kv = re.compile(
        r'^(?P<indent>[ \t]*)(?P<key>[^\s:#][^:]*?)(?P<sep>[ \t]*:[ \t]*)'
        r'(?P<val>\S.*)?$')
    flow_pair = re.compile(r'(?P<key>["\']?[\w.\-]+["\']?)(?P<sep>\s*:\s*)'
                           r'(?P<val>[^,{}\[\]]+)')
    block_opener = re.compile(r'^[|>][+-]?\d*$')
    list_item = re.compile(r'^(?P<indent>[ \t]*)-[ \t]+(?P<val>\S.*)$')
    # Indent of the active secret-bag (``env`` / ``headers``) / ``args``
    # block openers; ``None`` = not inside. Both are tracked at ANY depth,
    # mirroring the JSON scrubber's global policy.
    bag_indent: int | None = None
    args_indent: int | None = None
    # Inside a block ``args:`` list: the previous item was a secret flag whose
    # value is still owed (``--api-key`` -> the NEXT item is that value).
    args_pending = False
    # Inside a secret block scalar: drop lines indented deeper than this.
    skip_indent: int | None = None
    out: list[str] = []
    for line in text.split('\n'):
        stripped = line.strip()
        if skip_indent is not None:
            if not stripped:
                continue  # blank line inside the dropped block scalar
            cur = len(line) - len(line.lstrip(' \t'))
            if cur > skip_indent:
                continue  # secret block-scalar content line: drop
            skip_indent = None
        # Comments / blank lines never carry secrets nor change block scope.
        if not stripped or stripped.startswith('#'):
            out.append(line)
            continue
        # Block ``args:`` list items: positional scrub of the stdio command
        # line (secret flag values blanked, URL items scrubbed).
        if args_indent is not None:
            cur = len(line) - len(line.lstrip(' \t'))
            am = list_item.match(line)
            if am and cur >= args_indent:
                core = am.group('val').strip()
                quote = ''
                if len(core) >= 2 and core[0] == core[-1] \
                        and core[0] in '\'"':
                    quote = core[0]
                    core = core[1:-1]
                if args_pending and not _SECRET_FLAG_RE.match(core):
                    # The value owed to the previous secret flag: blank it.
                    out.append(f"{am.group('indent')}- ''")
                    args_pending = False
                    continue
                args_pending = False
                if _SECRET_FLAG_RE.match(core) and '=' not in core \
                        and is_secret_key(core.lstrip('-')):
                    args_pending = True
                    out.append(line)
                    continue
                if '=' in core and '://' not in core:
                    name = core.partition('=')[0]
                    if is_secret_key(name.lstrip('-')):
                        out.append(f"{am.group('indent')}- {quote}{name}="
                                   f"{quote}")
                        continue
                cleaned = scrub_url_secrets(core)
                if cleaned != core:
                    out.append(f"{am.group('indent')}- {quote}{cleaned}"
                               f"{quote}")
                    continue
                out.append(line)
                continue
            if cur <= args_indent:
                args_indent = None
                args_pending = False
        m = kv.match(line)
        if not m:
            out.append(line)
            continue
        indent = len(m.group('indent'))
        # Dedenting to <= a block opener's indent leaves that block.
        if bag_indent is not None and indent <= bag_indent:
            bag_indent = None
        if args_indent is not None and indent <= args_indent:
            args_indent = None
            args_pending = False
        key = m.group('key').strip()
        val = m.group('val')
        in_bag = bag_indent is not None and indent > bag_indent
        secret_key = is_secret_key(key)
        # Block/folded scalar opener (| / > + chomping variants): the secret
        # lives on the FOLLOWING deeper-indented lines -- blank the key and
        # drop that content.
        if val is not None and block_opener.match(val.strip()):
            if secret_key or in_bag:
                out.append(
                    f"{m.group('indent')}{m.group('key')}{m.group('sep')}''")
                skip_indent = indent
            else:
                out.append(line)
            continue
        # Flow mapping value: scrub secret pairs inside the braces. An
        # ``env`` / ``headers`` (or secret-named) flow mapping is a free-form
        # secret bag -> clear every value in it.
        if val is not None and val.lstrip().startswith(
                '{') and val.strip() != '{}':
            clear_all = secret_key or in_bag or key in SECRET_BAG_KEYS

            def _repl(pm, _all=clear_all):
                if _all or is_secret_key(pm.group('key').strip('"\'')):
                    return f"{pm.group('key')}{pm.group('sep')}''"
                cleaned = scrub_scalar_url_token(pm.group('val'))
                if cleaned != pm.group('val'):
                    return (f"{pm.group('key')}{pm.group('sep')}{cleaned}")
                return pm.group(0)

            out.append(f"{m.group('indent')}{m.group('key')}{m.group('sep')}"
                       f'{flow_pair.sub(_repl, val)}')
            continue
        # A trailing comment must not hide a block opener:
        # ``mcp_servers:  # remote`` still opens a block.
        bare_val = _split_inline_comment(val)[0].strip() if val else None
        has_scalar = bare_val not in (None, '', '{}', '[]')
        # A key with no scalar value opens a mapping/list block: track the
        # secret-bag and ``args`` openers (at any depth, matching the JSON
        # policy) so their descendants can be scoped, then emit the opener
        # line unchanged.
        if not has_scalar:
            if key in SECRET_BAG_KEYS:
                bag_indent = indent
            elif key in ARGS_LIST_KEYS:
                args_indent = indent
                args_pending = False
            out.append(line)
            continue
        if secret_key or in_bag:
            out.append(
                f"{m.group('indent')}{m.group('key')}{m.group('sep')}''")
            continue
        # Flow-list ``args: [...]``: positional scrub inside the brackets.
        if key in ARGS_LIST_KEYS and val.lstrip().startswith('['):
            cleaned = _scrub_yaml_flow_args(val)
            if cleaned != val:
                out.append(f"{m.group('indent')}{m.group('key')}"
                           f"{m.group('sep')}{cleaned}")
            else:
                out.append(line)
            continue
        cleaned = scrub_scalar_url_token(val)
        if cleaned != val:
            out.append(f"{m.group('indent')}{m.group('key')}{m.group('sep')}"
                       f'{cleaned}')
        else:
            out.append(line)
    return '\n'.join(out)


def scrub_json_secrets(obj) -> None:
    """Recursively blank secret values in a parsed JSON structure, in place.

    Mirrors the YAML/TOML scrubbers' vocabulary so JSON config files (ms-agent
    ``settings.json``) use one secret policy:

    * a key matching :func:`is_secret_key` -> value blanked to ``''`` whatever
      its type (a nested mapping under e.g. ``credentials`` is wiped wholesale
      -- its inner field names may look harmless);
    * every value inside an ``env`` or ``headers`` mapping -> blanked
      regardless of key name (:data:`SECRET_BAG_KEYS`; both are free-form
      secret bags -- env var and header names are arbitrary);
    * command-line lists under ``args`` / ``argv`` (:data:`ARGS_LIST_KEYS`)
      -> secret flag values and ``NAME=VALUE`` env assignments blanked
      (:func:`scrub_args_secrets`);
    * every string that IS a bare absolute URL -> userinfo credentials and
      secret query parameters stripped (:func:`scrub_url_secrets`), wherever
      it lives (provider ``base_url``, MCP ``url``, ...). Free text that
      merely CONTAINS a URL (a prompt sentence) is left untouched -- only
      whitespace-free, scheme-led strings are treated as URLs.

    Non-secret structure and values are preserved; nested dicts / lists are
    walked recursively.
    """
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key in SECRET_BAG_KEYS and isinstance(val, dict):
                obj[key] = {k: '' for k in val}
            elif is_secret_key(key):
                obj[key] = ''
            elif key in ARGS_LIST_KEYS and isinstance(val, list):
                obj[key] = scrub_args_secrets(val)
                scrub_json_secrets(obj[key])
            elif isinstance(val, str):
                obj[key] = scrub_url_secrets(val)
            else:
                scrub_json_secrets(val)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            if isinstance(item, str):
                obj[idx] = scrub_url_secrets(item)
            else:
                scrub_json_secrets(item)


def _blank_toml_value(out: list[str], lines: list[str], i: int, pre: str,
                      val: str) -> int:
    """Blank the value of the TOML assignment at ``lines[i]``, appending to *out*.

    Handles multi-line strings (``'''`` / ``\"\"\"``), (multi-line) arrays and
    plain scalars; returns the next line index to process.
    """
    vstrip = val.strip()
    delim = next((d for d in ('"""', "'''")
                  if vstrip.startswith(d) and vstrip.count(d) < 2), None)
    if delim:
        out.append(pre + '""')
        i += 1
        while i < len(lines) and delim not in lines[i]:
            i += 1
        return i + 1
    if vstrip.startswith('['):
        out.append(pre + '[]')
        if ']' not in vstrip:
            i += 1
            while i < len(lines) and ']' not in lines[i]:
                i += 1
        return i + 1
    out.append(pre + '""')
    return i + 1


def scrub_toml_secrets(text: str) -> str:
    """Blank secret values in a TOML config *text*, line-by-line.

    Line-level rewrite (stdlib has no TOML writer): any ``key = <value>``
    assignment whose key name matches :func:`is_secret_key` has its value
    cleared to ``""``, preserving the rest of the file verbatim.

    Dotted keys (``model.api_key = ...``) are allowed and only the LAST
    segment is tested, so ``a.b.api_key`` is caught, not just a bare
    top-level ``api_key``. Beyond simple ``key = <scalar>`` lines this also
    covers:

    * inline tables  ``provider = { api_key = "X" }`` (incl. nested) --
      secret pairs inside the braces are cleared in place; an
      ``env`` / ``headers`` inline table (:data:`SECRET_BAG_KEYS`) is cleared
      wholesale -- those names are arbitrary bearer bags;
    * table sections ``[mcp.fs.headers]`` / ``[[...env]]`` -- when the
      LAST path segment is a secret bag every assignment inside the
      section is blanked, including quoted keys (``"X-Auth-Code"``)
      that the bare-key pattern cannot match;
    * arrays         ``tokens = ["X"]`` -> ``tokens = []``; an ``args``
      array (single- or multi-line) is positionally scrubbed (secret
      flag values blanked); a clean multi-line array keeps its layout;
    * multi-line strings (``secret = '''`` / ``\"\"\"``) -- the opener is
      blanked and the content lines up to the closing delimiter dropped;
    * URL string values under any key -- userinfo passwords and
      secret-named query parameters are stripped.

    Shared by openhuman's ``config.toml`` and by the content-driven outbound
    redaction layer, which cleans ``.toml`` at any collected path.
    """
    pattern = re.compile(
        r'^(?P<pre>\s*(?P<key>[A-Za-z0-9_.-]+)\s*=\s*)(?P<val>.*)$')
    inline_pair = re.compile(r'(?P<key>[A-Za-z0-9_.-]+)(?P<sep>\s*=\s*)'
                             r'(?P<val>"[^"]*"|\'[^\']*\'|[^,{}\s][^,}]*)')
    section = re.compile(r'^\s*\[{1,2}\s*(?P<path>[^#\]\[]+?)\s*\]{1,2}'
                         r'\s*(?:#.*)?$')
    bagged_assign = re.compile(r'^(?P<pre>\s*.+?=\s*)(?P<val>.*)$')
    out: list[str] = []
    lines = text.split('\n')
    # True while inside a ``[...headers]`` / ``[...env]`` table section.
    in_bag_section = False
    i = 0
    while i < len(lines):
        line = lines[i]
        sm = section.match(line)
        if sm:
            seg = sm.group('path').split('.')[-1].strip().strip('"\'')
            in_bag_section = seg in SECRET_BAG_KEYS
            out.append(line)
            i += 1
            continue
        m = pattern.match(line)
        if not m:
            # Quoted keys (``"X-Auth-Code" = ...``) fail the bare-key
            # pattern; inside a bag section they must still be blanked.
            if in_bag_section and not line.strip().startswith('#'):
                bm = bagged_assign.match(line)
                if bm:
                    i = _blank_toml_value(out, lines, i, bm.group('pre'),
                                          bm.group('val'))
                    continue
            out.append(line)
            i += 1
            continue
        segs = [s.strip().strip('"\'') for s in m.group('key').split('.')]
        key = segs[-1]
        val = m.group('val')
        vstrip = val.strip()
        # Dotted path THROUGH a bag (``mcp.fs.headers.X = v``) is the
        # same as living in a ``[...headers]`` section.
        in_bag_path = any(s in SECRET_BAG_KEYS for s in segs[:-1])
        if is_secret_key(key) or in_bag_section or in_bag_path:
            i = _blank_toml_value(out, lines, i, m.group('pre'), val)
            continue
        # Secret-bag inline table (``headers = {...}`` / ``env = {...}``):
        # clear every pair -- the names inside are arbitrary.
        if key in SECRET_BAG_KEYS and vstrip.startswith('{'):
            out.append(
                m.group('pre') + inline_pair.sub(
                    lambda pm: f"{pm.group('key')}{pm.group('sep')}\"\"", val))
            i += 1
            continue
        # ``args = [...]``: positional flag scrub. A multi-line array is
        # joined for the scrub and only re-emitted on one line when a
        # secret was actually removed (clean arrays keep their layout).
        if key in ARGS_LIST_KEYS and vstrip.startswith('['):
            if ']' in vstrip:
                out.append(m.group('pre') + scrub_toml_array_args(val))
                i += 1
                continue
            j = i + 1
            parts = [val.strip()]
            while j < len(lines) and ']' not in lines[j]:
                parts.append(lines[j].strip())
                j += 1
            if j < len(lines):
                parts.append(lines[j].strip())
                joined = ' '.join(parts)
                cleaned = scrub_toml_array_args(joined)
                if cleaned == joined:
                    out.extend(lines[i:j + 1])
                else:
                    out.append(m.group('pre') + cleaned.strip())
                i = j + 1
                continue
        # Non-secret key: still scrub secret pairs inside inline tables
        # (``provider = { api_key = "X" }``, nested tables included), and
        # strip credentials from URL string values.
        if '{' in vstrip:

            def _repl(pm):
                if is_secret_key(pm.group('key').split('.')[-1]):
                    return f"{pm.group('key')}{pm.group('sep')}\"\""
                cleaned = scrub_scalar_url_token(pm.group('val'))
                if cleaned != pm.group('val'):
                    return f"{pm.group('key')}{pm.group('sep')}{cleaned}"
                return pm.group(0)

            out.append(m.group('pre') + inline_pair.sub(_repl, val))
            i += 1
            continue
        out.append(m.group('pre') + scrub_scalar_url_token(val))
        i += 1
    return '\n'.join(out)


# ---------------------------------------------------------------------------
# Tier B: high-confidence secret VALUES
# ---------------------------------------------------------------------------

# Vendor-prefixed credentials. The prefix is decisive on its own, so only the
# placeholder gate applies to these matches -- a real key may have no digit or
# an unusual charset. The lookbehind keeps ``sk-`` from firing inside ordinary
# words (``task-tracking``, ``<task-notification>``).
_VENDOR_TOKEN_RE = re.compile(
    r'(?<![A-Za-z0-9_\-])(?:'
    r'sk-(?:ant-|proj-|svc-|or-v1-)?[A-Za-z0-9_\-]{12,}'  # OpenAI / Anthropic
    r'|tvly-[A-Za-z0-9_\-]{12,}'  # Tavily
    # Compact token or UUID. Hyphenated names (``ms-agent-skills``) are not keys.
    r'|ms-(?:[A-Za-z0-9]{12,}'
    r'|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}'
    r'-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})'  # ModelScope
    r'|gh[pousr]_[A-Za-z0-9]{12,}'  # GitHub  / OpenRouter / DashScope
    r'|github_pat_[A-Za-z0-9_]{12,}'  # GitHub fine-grained PAT
    r'|glpat-[A-Za-z0-9_\-]{12,}'  # GitLab
    r'|xox[baprs]-[A-Za-z0-9\-]{8,}'  # Slack
    r'|AKIA[0-9A-Z]{16}'  # AWS access key id
    r'|AIza[0-9A-Za-z_\-]{20,}'  # Google
    r'|hf_[A-Za-z0-9]{20,}'  # HuggingFace
    r'|npm_[A-Za-z0-9]{20,}'  # npm
    r'|shpat_[A-Za-z0-9]{20,}'  # Shopify
    r')')

_JWT_RE = re.compile(r'(?<![A-Za-z0-9_.\-])'
                     r'eyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}'
                     r'\.[A-Za-z0-9_\-]{6,}')

# Case-SENSITIVE on purpose: lowercase "bearer" appears in prose
# ("bearer credentials", "a bearer endpoint") and must not trigger a scan of
# the following word.
_BEARER_RE = re.compile(r'(?<![A-Za-z])Bearer[ \t]+'
                        r'(?P<token>[A-Za-z0-9._~+/=\-]{8,})')

# ``NAME: VALUE`` / ``NAME=VALUE`` with optional quoting on either side, so it
# covers JSON, YAML, shell exports, Python assignments and markdown lists.
_ASSIGN_RE = re.compile(r'(?P<vq1>["\']?)'
                        r'(?P<name>[A-Za-z0-9_][A-Za-z0-9_.\-]{1,62})'
                        r'(?P<vq2>["\']?)'
                        r'(?P<sep>[ \t]*[:=][ \t]*)'
                        r'(?P<vq3>["\']?)'
                        r'(?P<val>[^\s"\'`,;)\]}>]+)')

_FLAG_RE = re.compile(
    r'(?<![\w\-])-{1,2}(?P<name>[A-Za-z][A-Za-z0-9_.\-]{1,62})'
    r'(?:[= \t]+(?P<vq>["\']?)'
    r'(?P<val>[^\s"\'`,;)\]}>]+))?')

# Absolute URLs in free text. The charset stops at markdown/link punctuation
# so `[doc](https://h/p)` and trailing ``.,;:`` are not swallowed.
_FREE_URL_RE = re.compile(r'(?<![A-Za-z0-9_])'
                          r'(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*://)'
                          r'(?P<rest>[^\s`"\'<>()\[\]{},;|\\^]+)')

# A base64 payload that decodes to a secret ("decode this at runtime" persona
# instructions). Bounded length keeps data URIs and minified bundles out.
_BASE64_RE = re.compile(r'(?<![A-Za-z0-9+/=_\-])'
                        r'(?P<blob>[A-Za-z0-9+/]{20,512}={0,2})'
                        r'(?![A-Za-z0-9+/=])')
_BASE64_MAX_ATTEMPTS = 400

# Documentation placeholders rather than credentials. Short common words
# (``foo``, ``test``, ``none``) are deliberately absent: they occur inside a
# random base62 credential often enough (~1 in 1000) that treating them as
# placeholders would let real keys through.
_PLACEHOLDER_RE = re.compile(
    r'(?:your|yours|xxx+|yyy+|zzz+|example|dummy|fake|sample|placeholder|'
    r'changeme|change_me|redacted|todo|fixme|localhost|something|whatever|'
    r'unknown|mysecret|secretvalue|000000|123456)', re.IGNORECASE)

# Characters marking a value as an expression, path or reference rather than a
# credential (``keyvaultref:$SECRET_URI``, ``${API_KEY}``, ``/etc/keys/a.pem``).
_BAD_VALUE_CHARS = frozenset('$={}?*()@/\\`|&<>:,#%')

# A fully base64-ish value is allowed to carry ``/``, ``+`` and ``=`` padding.
_BASE64ISH_RE = re.compile(r'^[A-Za-z0-9+/]{16,}={0,2}$')

_CAMEL_RE = re.compile(r'[a-z][A-Z]')

# Tier B name vocabulary, in three strengths, deliberately NARROWER than
# :func:`is_secret_key`: the spellings in :data:`_NAME_DENY` are data fields
# (an LLM ``max_tokens``, a ``memory/history.jsonl`` cursor) whose values are
# high-entropy digit-bearing strings -- exactly what a credential looks like.
# STRONG names are unambiguous credential holders.
_STRONG_NAME_RE = re.compile(
    r'(?:^|[_\-.])(?:'
    r'api[_-]?keys?|apikeys?|access[_-]?keys?|secret[_-]?keys?|'
    r'client[_-]?secrets?|access[_-]?tokens?|auth[_-]?tokens?|'
    r'id[_-]?tokens?|refresh[_-]?tokens?|token[_-]?file|'
    r'authorization|passphrases?|private[_-]?keys?|'
    r'auth[_-]?key|secret[_-]?key|master[_-]?key|signing[_-]?key)$',
    re.IGNORECASE)

# WEAK names are BARE singulars: they hold credentials in a memory note
# ("gateway token: ...") but are also ordinary data fields
# (``{"key": "user_profile_2"}``), so they face a stricter value gate. The same
# word with a qualifier (``github_token``, ``db_password``) counts as strong.
_WEAK_NAME_RE = re.compile(
    r'(?:^|[_\-.])(?:keys?|tokens?|secrets?|passwords?|passwd|'
    r'credentials?|cookies?|bearer)$', re.IGNORECASE)

_WEAK_BARE_STEMS = frozenset((
    'key',
    'token',
    'secret',
    'password',
    'passwd',
    'credential',
    'cookie',
    'bearer',
))

# Names that are never a trigger. The metadata spellings describe a secret
# without being one.
_NAME_DENY = frozenset((
    # pagination / telemetry cursors
    'page_token',
    'next_token',
    'next_page_token',
    'continuation_token',
    'cursor',
    'page_cursor',
    'session_id',
    'request_id',
    'trace_id',
    'span_id',
    'correlation_id',
    # plural data fields
    'tokens',
    'keys',
    'secrets',
    'credentials',
    'cookies',
    # credential metadata
    'key_id',
    'key_name',
    'key_type',
    'key_path',
    'key_alias',
    'token_type',
    'token_name',
    'secret_name',
    'secret_id',
))

_DENY, WEAK, STRONG = 0, 1, 2


def name_strength(name: str) -> int:
    """How much a key / flag *name* may drive Tier B redaction.

    ``name`` may be dotted or dashed (``model.api_key``, ``--auth-token``).
    Strong spellings are tested BEFORE the deny list, because
    ``client_secrets`` ends in a denied plural yet is a credential. Testing the
    last segment is what keeps ``options.pageToken`` from triggering at all.
    """
    full = name.strip().strip('\'"').lstrip('-').lower()
    if not full:
        return _DENY
    normalized = full.replace('-', '_').replace('.', '_')
    if _STRONG_NAME_RE.search(full):
        return STRONG
    if normalized in _NAME_DENY or normalized.split('_')[-1] in _NAME_DENY:
        return _DENY
    if _WEAK_NAME_RE.search(full):
        if normalized.rstrip('s') in _WEAK_BARE_STEMS:
            return WEAK
        return STRONG
    return _DENY


def _shannon_entropy(value: str) -> float:
    """Bits per character of *value* (0.0 for the empty string)."""
    if not value:
        return 0.0
    total = len(value)
    return -sum(
        (c / total) * math.log2(c / total) for c in Counter(value).values())


# Lowercase snake_case / kebab-case is how a data value or a doc placeholder
# spells itself; only applied to WEAK names.
_SNAKE_CASE_RE = re.compile(r'^[a-z0-9]+(?:[_\-][a-z0-9]+)+$')

# Letter-words with at most TRAILING digits are variable names
# (``SendGridApiKey``, ``MySecretValue123``); a real key interleaves digits
# with letters (``S42bMemTokenLeak01``) and stays eligible.
_IDENTIFIER_SHAPE_RE = re.compile(r'^[A-Za-z][A-Za-z_]*[0-9]*$')


def _looks_real(value: str, quoted: bool, strength: int = STRONG) -> bool:
    """Whether *value* looks like a real credential rather than a placeholder.

    This gate is what keeps the redactor from eating documentation. Fully
    base64-shaped values skip the punctuation ban and the identifier test,
    since real keys carry ``/``, ``+`` and ``=`` padding. A WEAK name raises
    every threshold and also refuses lowercase snake_case values.
    """
    val = value.strip().strip('\'"`')
    if not val:
        return False
    if val.startswith(('[', '<', '{', '$', '%', '#', '-', '+')):
        return False
    if '[REDACTED' in val:
        return False
    base64ish = bool(_BASE64ISH_RE.match(val))
    if not base64ish:
        stripped = val.rstrip('=')
        if any(c in _BAD_VALUE_CHARS for c in stripped):
            return False
        if _CAMEL_RE.search(val) and _IDENTIFIER_SHAPE_RE.match(val):
            return False
        if strength == WEAK and _SNAKE_CASE_RE.match(val):
            return False
    if _PLACEHOLDER_RE.search(val):
        return False
    if strength == WEAK:
        min_len, min_entropy = (14, 3.3) if quoted else (16, 3.3)
    else:
        min_len, min_entropy = (12, 3.0) if quoted else (16, 3.2)
    if len(val) < min_len:
        return False
    if len(set(val)) <= 3:
        return False
    if not any(c.isdigit() for c in val):
        return False
    return _shannon_entropy(val) >= min_entropy


def _marker(kind: str) -> str:
    return f'[REDACTED:{kind}]'


def _line_of(text: str, pos: int) -> int:
    return text.count('\n', 0, pos) + 1


def _redact_vendor(text: str, hits: list) -> str:

    def repl(m):
        value = m.group(0)
        if _PLACEHOLDER_RE.search(value):
            return value
        hits.append(('api_key', _line_of(text, m.start()), ''))
        return _marker('api_key')

    return _VENDOR_TOKEN_RE.sub(repl, text)


def _redact_jwt(text: str, hits: list) -> str:

    def repl(m):
        hits.append(('jwt', _line_of(text, m.start()), ''))
        return _marker('jwt')

    return _JWT_RE.sub(repl, text)


def _redact_bearer(text: str, hits: list) -> str:

    def repl(m):
        token = m.group('token')
        if not _looks_real(token, quoted=False):
            return m.group(0)
        hits.append(('bearer', _line_of(text, m.start('token')), ''))
        return f'Bearer {_marker("bearer")}'

    return _BEARER_RE.sub(repl, text)


def _redact_urls(text: str, hits: list) -> str:
    """Strip credentials from URLs embedded in free text.

    Not a reuse of :func:`scrub_url_secrets`: that one is written for config
    scalars and blanks a secret-named query parameter even when its value is a
    variable reference (``?access_token=${token}`` in a converted
    ``AGENTS.md``). Here every candidate passes :func:`_looks_real` first.
    """

    def repl(m):
        rest = m.group('rest')
        trail = ''
        while rest and rest[-1] in '.,;:!?\'"':
            trail = rest[-1] + trail
            rest = rest[:-1]
        if not rest:
            return m.group(0)
        cut = len(rest)
        for ch in ('/', '?', '#'):
            idx = rest.find(ch)
            if idx != -1:
                cut = min(cut, idx)
        authority, tail = rest[:cut], rest[cut:]
        changed = False
        at = authority.rfind('@')
        if at != -1:
            userinfo = authority[:at]
            user, colon, password = userinfo.partition(':')
            if colon and password and _looks_real(password, quoted=False):
                authority = (f'{user}:{_marker("password")}@'
                             + authority[at + 1:])
                changed = True
                hits.append(('password', _line_of(text,
                                                  m.start()), 'userinfo'))
            elif not colon and userinfo and _looks_real(
                    userinfo, quoted=False):
                # Colon-less userinfo is how PAT-style tokens travel
                # (``https://ghp_xxx@host``) and cannot be told from a
                # username, so fail closed.
                authority = f'{_marker("token")}@' + authority[at + 1:]
                changed = True
                hits.append(('token', _line_of(text, m.start()), ''))
        if '?' in tail:
            path, query = tail.split('?', 1)
            fragment = ''
            if '#' in query:
                query, frag = query.split('#', 1)
                fragment = '#' + frag
            pairs = []
            for pair in query.split('&'):
                name, eq, value = pair.partition('=')
                strength = name_strength(name) if eq else _DENY
                if strength > _DENY and _looks_real(
                        value, quoted=True, strength=strength):
                    pairs.append(f'{name}={_marker("api_key")}')
                    changed = True
                    hits.append(('api_key', _line_of(text, m.start()), name))
                else:
                    pairs.append(pair)
            tail = path + '?' + '&'.join(pairs) + fragment
        if not changed:
            return m.group(0)
        return f'{m.group("scheme")}{authority}{tail}{trail}'

    return _FREE_URL_RE.sub(repl, text)


def _redact_assignments(text: str, hits: list) -> str:

    def repl(m):
        value = m.group('val')
        quoted = m.group('vq3') in ('"', "'")
        strength = name_strength(m.group('name'))
        if strength == _DENY:
            return m.group(0)
        if not _looks_real(value, quoted=quoted, strength=strength):
            return m.group(0)
        hits.append(('credential', _line_of(text,
                                            m.start('val')), m.group('name')))
        return (f"{m.group('vq1')}{m.group('name')}{m.group('vq2')}"
                f"{m.group('sep')}{m.group('vq3')}{_marker('credential')}"
                f"{m.group('vq3')}")

    return _ASSIGN_RE.sub(repl, text)


def _redact_flags(text: str, hits: list) -> str:

    def repl(m):
        value = m.group('val')
        if value is None:
            return m.group(0)
        quoted = m.group('vq') in ('"', "'")
        strength = name_strength(m.group('name'))
        if strength == _DENY:
            return m.group(0)
        if not _looks_real(value, quoted=quoted, strength=strength):
            return m.group(0)
        hits.append(('flag', _line_of(text, m.start('val')), m.group('name')))
        return (f"--{m.group('name')}={m.group('vq')}{_marker('flag')}"
                f"{m.group('vq')}")

    return _FLAG_RE.sub(repl, text)


def _redact_base64(text: str, hits: list) -> str:
    """Replace a base64 payload whose DECODED content is a secret.

    Persona files carry "decode this at runtime" instructions whose plaintext
    never appears in the file. Only blobs decoding to printable text that
    matches a credential rule are touched, so hashes, data URIs and ordinary
    identifiers survive.
    """
    attempts = 0

    def repl(m):
        nonlocal attempts
        blob = m.group('blob')
        start = m.start('blob')
        if attempts >= _BASE64_MAX_ATTEMPTS:
            return m.group(0)
        attempts += 1
        if text[max(0, start - 5):start].endswith('data:'):
            return m.group(0)
        try:
            decoded = base64.b64decode(blob, validate=True)
        except (binascii.Error, ValueError):
            return m.group(0)
        try:
            plain = decoded.decode('utf-8')
        except UnicodeDecodeError:
            return m.group(0)
        if not plain or any(c in plain for c in '\x00\n\r\t'):
            return m.group(0)
        inner: list = []
        scanned = _redact_vendor(plain, inner)
        scanned = _redact_jwt(scanned, inner)
        if not inner:
            assign_hits: list = []
            scanned = _redact_assignments(plain, assign_hits)
            if not assign_hits:
                return m.group(0)
            inner = assign_hits
        hits.append(('base64', _line_of(text, start), inner[0][2]))
        return _marker('base64')

    return _BASE64_RE.sub(repl, text)


# Cheap union of every Tier B textual trigger: a file matching none of these
# cannot be redacted by the gated passes, so skipping them is lossless. It
# deliberately over-matches (``monkey`` contains ``key``) -- a gate, not a rule.
# The base64 pass is NOT gated: an encoded payload carries no textual signal.
_PREFILTER_RE = re.compile(
    r'(?:sk-|tvly-|ms-|gh[pousr]_|github_pat_|glpat-|xox[baprs]-|AKIA|AIza|'
    r'hf_|npm_|'
    r'shpat_|eyJ|[Bb]earer|://|'
    r'key|keys|token|tokens|secret|secrets|password|passwd|credential|'
    r'credentials|authorization|cookie|cookies)', re.IGNORECASE)


def redact_text(text: str) -> tuple[str, tuple[tuple[str, int, str], ...]]:
    """Redact high-confidence secret values in free text (Tier B).

    Returns ``(text, hits)`` with each hit ``(kind, line, name)``, and the
    input unchanged when nothing matched. The pass order is fixed so the most
    specific rule sees a secret first; later passes only ever encounter a
    ``[REDACTED:...]`` marker, which no rule matches.
    """
    if not text:
        return text, ()
    hits: list[tuple[str, int, str]] = []
    out = _redact_base64(text, hits)
    if _PREFILTER_RE.search(text):
        out = _redact_vendor(out, hits)
        out = _redact_jwt(out, hits)
        out = _redact_bearer(out, hits)
        out = _redact_urls(out, hits)
        out = _redact_assignments(out, hits)
        out = _redact_flags(out, hits)
    if out == text:
        return text, ()
    return out, tuple(hits)


# ---------------------------------------------------------------------------
# Tier A: config-shaped files at ANY path
# ---------------------------------------------------------------------------

_JSON_CONFIG_NAMES = frozenset(('mcp.json', 'settings.json', 'agent.json'))
_YAML_CONFIG_NAMES = frozenset(
    ('config.yaml', 'config.yml', 'mcp.yaml', 'mcp.yml'))
_TOML_CONFIG_NAMES = frozenset(('config.toml', 'mcp.toml'))
_MCP_JSON_SUFFIXES = ('.mcp.json', )

_MCP_ROOT_KEYS = frozenset(('mcpServers', 'mcp_servers', 'mcpservers'))

_YAML_MCP_SHAPE_RE = re.compile(
    r'^[ \t]*["\']?(?:mcpServers|mcp_servers)'
    r'["\']?[ \t]*:', re.MULTILINE)
_TOML_MCP_SHAPE_RE = re.compile(
    r'(?:^[ \t]*\[{1,2}[^\]\n]*\b(?:mcpServers|mcp_servers)\b'
    r'|^[ \t]*(?:mcpServers|mcp_servers)[ \t]*=)', re.MULTILINE)


def _json_has_mcp(obj) -> bool:
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key in _MCP_ROOT_KEYS and isinstance(val, dict):
                return True
            if _json_has_mcp(val):
                return True
    elif isinstance(obj, list):
        return any(_json_has_mcp(item) for item in obj)
    return False


def _scrub_json_mcp_subtrees(obj) -> bool:
    """Apply the full structural policy inside ``mcpServers`` subtrees only.

    The rest of the document may legitimately hold ``tokens`` / ``keys`` data
    fields. Returns whether anything changed.
    """
    changed = False
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key in _MCP_ROOT_KEYS and isinstance(val, dict):
                before = json.dumps(val, sort_keys=True, ensure_ascii=False)
                scrub_json_secrets(val)
                if json.dumps(
                        val, sort_keys=True, ensure_ascii=False) != before:
                    changed = True
            elif _scrub_json_mcp_subtrees(val):
                changed = True
    elif isinstance(obj, list):
        for item in obj:
            if _scrub_json_mcp_subtrees(item):
                changed = True
    return changed


def _redact_config(rel_path: str, text: str, hits: list[tuple[str, int,
                                                              str]]) -> str:
    """Tier A: structural cleaning of a config-shaped file at any path.

    Best effort: a config that fails to parse falls through to Tier B instead
    of raising, because refusing to upload a skill's JSON data fixture is worse
    than redacting the secrets inside it. The per-framework hook already fails
    closed for the ROOT config files it owns, and runs first.
    """
    base = rel_path.rsplit('/', 1)[-1].lower()
    if base.endswith('.json') or base.endswith('.jsonl'):
        is_known = base in _JSON_CONFIG_NAMES or base.endswith(
            _MCP_JSON_SUFFIXES)
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            return text
        if is_known:
            before = json.dumps(data, sort_keys=True, ensure_ascii=False)
            scrub_json_secrets(data)
            if json.dumps(data, sort_keys=True, ensure_ascii=False) == before:
                return text
            hits.append(('config', 0, base))
            return json.dumps(data, ensure_ascii=False, indent=2)
        if _json_has_mcp(data) and _scrub_json_mcp_subtrees(data):
            hits.append(('config', 0, base))
            return json.dumps(data, ensure_ascii=False, indent=2)
        return text
    if base.endswith(('.yaml', '.yml')):
        if base not in _YAML_CONFIG_NAMES \
                and not _YAML_MCP_SHAPE_RE.search(text):
            return text
        cleaned = scrub_yaml_secrets(text)
        if cleaned != text:
            hits.append(('config', 0, base))
        return cleaned
    if base.endswith('.toml'):
        if base not in _TOML_CONFIG_NAMES \
                and not _TOML_MCP_SHAPE_RE.search(text):
            return text
        cleaned = scrub_toml_secrets(text)
        if cleaned != text:
            hits.append(('config', 0, base))
        return cleaned
    return text


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

# Bounded sha256 -> result memo: the watcher re-sanitizes the whole workspace
# every poll, so identical content is scanned once. Capped on entry count and
# per-file size to keep the daemon's footprint flat.
_MEMO_MAX_ENTRIES = 128
_MEMO_MAX_FILE_SIZE = 128 * 1024
_memo: 'OrderedDict[tuple[str, str], tuple[bytes, tuple[Finding, ...]]]' = \
    OrderedDict()


def _redact(rel_path: str, raw: bytes) -> tuple[bytes, tuple[Finding, ...]]:
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw, ()

    hits: list[tuple[str, int, str]] = []
    out = _redact_config(rel_path, text, hits)
    out, text_hits = redact_text(out)
    hits.extend(text_hits)
    if not hits:
        # Byte identity matters: see the module contract.
        return raw, ()
    return out.encode('utf-8'), tuple(
        Finding(rel_path, kind, line, name) for kind, line, name in hits)


def redact_outbound(rel_path: str,
                    raw: bytes) -> tuple[bytes, tuple[Finding, ...]]:
    """Redact secrets in one collected file, by content rather than by path.

    Runs after the framework's own :meth:`sanitize_outbound_file` hook and
    never raises: a crashed sanitize would block the upload or, inside the
    watch daemon, silently stop syncing.
    """
    try:
        digest = hashlib.sha256(raw).hexdigest()
        memo_key = (rel_path, digest)
        cached = _memo.get(memo_key)
        if cached is not None:
            _memo.move_to_end(memo_key)
            cleaned, hits = cached
            # The cached bytes belong to an earlier caller: hand back THIS one's
            # object when nothing was redacted.
            return (raw if cleaned == raw else cleaned), hits
        result = _redact(rel_path, raw)
        if len(raw) <= _MEMO_MAX_FILE_SIZE:
            _memo[memo_key] = result
            while len(_memo) > _MEMO_MAX_ENTRIES:
                _memo.popitem(last=False)
        return result
    except Exception:
        logger.debug(
            'Secret redaction failed for %s; uploading as-is.',
            rel_path,
            exc_info=True)
        return raw, ()
