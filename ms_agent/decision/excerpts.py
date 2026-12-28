"""Small reversible views over journaled evidence. No calls or external reads."""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass


@dataclass(frozen=True)
class Page:
    ref: str
    offset: int
    text: str

    @property
    def location(self):
        return f'{self.ref}, offset={self.offset}, limit={len(self.text)}'


def original_page(row, args, originals):
    """Recognize only pages matching the exact immutable source and call.

    Never trust a reference printed by a different tool or recover through a
    second page of a page. A failed or unresolvable read stays protected.
    """
    if (not isinstance(args, dict) or row.get('is_error')
            or not isinstance(row.get('content'), str)):
        return None
    ref = args.get('ref')
    match = re.fullmatch(r'ctx:([0-9]{1,20}):([a-zA-Z0-9_-]{1,128})',
                         ref) if isinstance(ref, str) else None
    if not match:
        return None
    offset, limit = args.get('offset', 0), args.get('limit', 2000)
    if (type(offset) is not int or type(limit) is not int
            or offset < 0 or not 1 <= limit <= 8000):
        return None
    original = originals.get(int(match[1]))
    if (not original or original.get('tool_call_id') != match[2]
            or 'context_read' in str(original.get('name', ''))
            or original.get('is_error') or original.get('role') != 'tool'):
        return None
    body = original.get('content')
    if not isinstance(body, str) or offset >= len(body):
        return None
    page = body[offset:offset + limit]
    try:
        data = json.loads(row.get('content'))
    except (ValueError, TypeError, RecursionError):
        return None
    if (not isinstance(data, dict) or type(data.get('offset')) is not int
            or type(data.get('total_chars')) is not int):
        return None
    if data != {'ref': ref, 'offset': offset, 'total_chars': len(body),
                'next_offset': offset + limit if offset + limit < len(body) else None,
                'content': page}:
        return None
    return Page(ref, offset, page)


def repetitive_excerpt(content, ref):
    """Preserve lines outside a dominant numeric template in a short preview.

    The caller uses this only for already selected low-relevance outputs.
    No lossless claim about omitted numbers. Show source offsets for recovery.
    """
    if not 1400 <= len(content) <= 62000:
        return None
    lines = content.splitlines(keepends=True)
    if not 12 <= len(lines) <= 2400:
        return None
    shapes = [tuple(re.split(r'[0-9]+', line.rstrip('\r\n'))) for line in lines]
    pattern, n = Counter(shapes).most_common(1)[0]
    if n < max(12, len(lines) * .7) or len(pattern) < 4:
        return None
    matches = [i for i, shape in enumerate(shapes) if shape == pattern]
    hidden = set(matches[1:-1])
    parts = [
        f'[Partial tool output. {len(lines)} lines; {n - 2} repeated-format '
        f'rows with varying values omitted. Original: {ref}]\n'
    ]
    offset = 0
    for i, line in enumerate(lines):
        if i not in hidden:
            if len(line) > 430:
                return None
            parts.append(f'L{i + 1} @{offset}: ' + line)
        offset += len(line)
    parts.append('\n[Offsets are characters. Read the original only if missing values matter.]')
    out = ''.join(parts)
    return out if len(out) <= min(len(content) * .45, 1250) else None
