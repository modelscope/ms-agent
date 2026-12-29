"""Bounded local material reads with stable original-source references."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from ms_agent.decision.types import contains_credential
from ms_agent.tools.filesystem_tool import _is_denied_path
from ms_agent.utils.workspace_context import WorkspaceContext

_SKIP_PARTS = {'.git', 'node_modules', '.venv', '__pycache__', 'dist', 'build',
               '.ms_agent'}
_SECRET = re.compile(r'(^\.(git|ms_agent|git-credentials|gitconfig|npmrc|pypirc|envrc)$|'
                     r'^\.env($|\.)|\.(env|pem|key|p12|pfx)$|^id_(rsa|ed25519)|'
                     r'^(credentials|secrets)(\.|$))', re.I)


@dataclass
class Material:
    id: str
    path: str
    start_line: int
    end_line: int
    text: str
    content_hash: str
    truncated: bool = False
    role: str = ''

    def reference(self, *, preview=400):
        result = {'id': self.id, 'path': self.path,
                'start_line': self.start_line, 'end_line': self.end_line,
                'content_hash': self.content_hash,
                'snippet': self.text[:preview], 'truncated': self.truncated}
        if self.role:
            result['role'] = self.role
        return result


class MaterialReader:

    def __init__(self, config, *, safety=None, permissions=None,
                 max_files=200, max_bytes=2_000_000):
        from ms_agent.permission.config import SafetyConfig
        from ms_agent.permission.safety import SafetyGuard
        self.ws = WorkspaceContext.from_config(config)
        self.safety = safety or SafetyGuard(
            SafetyConfig(), [str(self.ws.root)], workspace_root=str(self.ws.root))
        self.permissions = permissions
        self.max_files = max_files
        self.max_bytes = max_bytes

    async def allowed(self, path):
        path = path.resolve()
        if (not path.is_relative_to(self.ws.root)
                or any(_SECRET.search(part) for part in path.relative_to(self.ws.root).parts)
                or _is_denied_path(path, self.ws.root, self.ws.deny_globs)):
            return False
        args = {'path': str(path)}
        if self.safety.check('file_system---read_file', args).action != 'allow':
            return False
        if self.permissions is not None:
            decision = await self.permissions.check('file_system---read_file', args)
            if decision.action != 'allow':
                return False
        return True

    async def files(self, source):
        root = (self.ws.root / source).resolve()
        if not await self.allowed(root):
            raise ValueError('Material source is not an allowed workspace path')
        if root.is_file():
            return [root], False
        if not root.is_dir():
            raise ValueError('Material source does not exist')
        # rg honours nested ignore files. Do not silently scan ignored content
        # on machines without the scanner.
        rg = shutil.which('rg')
        if not rg:
            raise ValueError('Directory discovery requires ripgrep; pass a file instead')
        proc = await asyncio.create_subprocess_exec(
            rg, '--files', '--sort', 'path', '--', str(root),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        paths = []
        truncated = False
        async def scan():
            nonlocal truncated
            while line := await proc.stdout.readline():
                path = Path(line.decode('utf-8').rstrip('\r\n'))
                if _SKIP_PARTS.intersection(path.relative_to(root).parts):
                    continue
                if len(paths) >= self.max_files:
                    truncated = True
                    break
                paths.append(path)
        try:
            await asyncio.wait_for(scan(), 15)
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.wait()
        return paths, truncated

    async def read(self, source, *, format='auto', window_chars=8000):
        paths, limited = await self.files(source)
        materials, skipped = [], []
        total_bytes = 0
        for path in paths:
            relative = path.relative_to(self.ws.root).as_posix()
            if not await self.allowed(path):
                skipped.append({'path': relative, 'reason': 'read_denied'})
                continue
            try:
                size = path.stat().st_size
                if size > self.max_bytes or total_bytes + size > 8_000_000:
                    skipped.append({'path': relative, 'reason': 'read_budget'})
                    continue
                data = path.read_bytes()
                total_bytes += len(data)
                if len(data) > self.max_bytes or b'\x00' in data:
                    raise UnicodeError()
                text = data.decode('utf-8')
            except (OSError, UnicodeError):
                skipped.append({'path': relative, 'reason': 'unreadable_text'})
                continue
            # Exclude the whole file before generating snippets or IDs:
            # an unprocessed record can still be displayed in a tool card.
            if await asyncio.to_thread(contains_credential, text):
                skipped.append({'path': relative, 'reason': 'sensitive_content'})
                continue
            digest = hashlib.sha256(data).hexdigest()
            kind = format
            # "history" describes the content, not necessarily Markdown.
            # A JSONL transcript must retain its per-turn IDs and boundaries.
            json_lines = path.suffix in ('.jsonl', '.ndjson')
            if kind == 'auto' or (kind == 'history' and json_lines):
                kind = 'jsonl' if json_lines else 'text'
            try:
                parts = list(split_material(text, kind, window_chars))
                source_lines = text.splitlines() if kind == 'jsonl' else []
                for ident, lo, hi, body, cut in parts:
                    role = ''
                    if kind == 'jsonl':
                        role = json.loads(source_lines[lo - 1]).get('role', '')
                    elif kind == 'history':
                        heading = re.match(r'^#{1,4}\s+(user|assistant|用户|助手)\b', body, re.I)
                        if heading:
                            role = {'用户': 'user', '助手': 'assistant'}.get(
                                heading[1].lower(), heading[1].lower())
                    role = role if role in ('user', 'assistant', 'tool', 'system') else ''
                    materials.append(Material(
                        id=f'{relative}:{ident}', path=relative,
                        start_line=lo, end_line=hi, text=body,
                        content_hash=digest, truncated=cut, role=role))
            except ValueError:
                skipped.append({'path': relative, 'reason': 'invalid_records'})
        return materials, {'discovered_files': len(paths),
                           'discovery_limited': limited,
                           'read_bytes': total_bytes, 'skipped': skipped}


def split_material(text, format, limit):
    """Never silently discard the tail of a classified record.

    JSONL preserves record boundaries. Markdown history preserves heading
    boundaries; oversized messages stay visibly incomplete rather than being
    classified as independent fragments with different final states.
    """
    lines = text.splitlines()
    if format in ('jsonl', 'lines'):
        seen = set()
        for i, line in enumerate(lines, 1):
            if not line.strip():
                continue
            if format == 'jsonl':
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError('Expected JSON objects')
                if (value.get('_source') == 'compaction' or value.get('_type')
                        or value.get('context_summary')):
                    continue
                ident = str(value.get('id', value.get('seq', i)))
                if ident in seen:
                    raise ValueError('Duplicate record ID')
                seen.add(ident)
                # Keep role/sequence and other evidence, not only the text field.
                body = json.dumps(value, ensure_ascii=False)
            else:
                ident, body = str(i), line
            yield ident, i, i, body[:limit], len(body) > limit
        return
    if format == 'history':
        starts = [i for i, line in enumerate(lines)
                  if re.match(r'^#{1,4}\s+(?:user|assistant|agent|用户|助手|turn\b|第\s*\d)',
                              line, re.I)]
        starts = sorted(set([0, *starts]))
        for index, lo in enumerate(starts):
            hi = starts[index + 1] if index + 1 < len(starts) else len(lines)
            body = '\n'.join(lines[lo:hi])
            if body.strip():
                yield str(lo + 1), lo + 1, hi, body[:limit], len(body) > limit
        return
    if format not in ('auto', 'text'):
        raise ValueError('Unknown material format')
    start = 0
    while start < len(lines):
        end, size = start, 0
        while end < len(lines) and size + len(lines[end]) + 1 <= limit:
            size += len(lines[end]) + 1
            end += 1
        if end == start:
            yield str(start + 1), start + 1, start + 1, lines[start][:limit], True
            start += 1
        else:
            yield str(start + 1), start + 1, end, '\n'.join(lines[start:end]), False
            start = end if end == len(lines) else max(start + 1, end - 5)
