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


def _numeric_series(lines):
    """Find one dominant row shape, ignoring only changes to ASCII digits."""
    shapes = [tuple(re.split(r'[0-9]+', line.rstrip('\r\n'))) for line in lines]
    pattern, n = Counter(shapes).most_common(1)[0]
    if n < max(12, len(lines) * .7) or len(pattern) < 4:
        return None
    return pattern, shapes, n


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
    series = _numeric_series(lines)
    if not series:
        return None
    pattern, shapes, n = series
    # The model needs to know which evidence it can rely on. Put every
    # exception before the two samples and preserve the actual line numbers
    # and character offsets. Never label changing digits as identical data.
    first = shapes.index(pattern)
    last = len(shapes) - shapes[::-1].index(pattern) - 1
    samples, exceptions = [], []
    offset = 0
    for i, (shape, line) in enumerate(zip(shapes, lines)):
        if shape != pattern or i in (first, last):
            if len(line) > 430:
                return None
            entry = f'L{i + 1} @{offset}: ' + line.rstrip('\r\n')
            (samples if shape == pattern else exceptions).append(entry)
        offset += len(line)
    coverage = ('The one other line is shown verbatim.' if len(exceptions) == 1
                else f'All {len(exceptions)} other lines are shown verbatim.')
    header = (
        f'[Source {ref} | {len(lines)} rows. Only {n - 2} records matching '
        'the samples below except for digits are folded. '
        f'{coverage} Line numbers preserve original order.]')
    note = ('[First and last numeric sample. Read the source if omitted '
            'numbers matter.]')
    out = '\n'.join([header, *exceptions, note, *samples])
    return out if len(out) <= min(len(content) * .45, 1250) else None


# Literal identifiers, not terms inferred from the answer or from a summary.
# Bounded alternatives avoid expensive matching on a long, untrusted line.
_IDENTIFIER = re.compile(
    r'(?<![A-Za-z0-9_])(?:[A-Za-z]{1,48}[-_=:]?[0-9]{1,20}|[0-9]{3,20}'
    r'|[A-Za-z]{1,48}(?:[._-][A-Za-z]{1,48}){1,5})(?![A-Za-z0-9_])')

# In "id=123, 456" the second value may appear as "id=456" in the tool.
_FIELD_NUMBER = re.compile(r'(?<=[=:])[0-9]{3,20}(?![A-Za-z0-9_])')


def source_lines(content, objective):
    """Return a few verbatim (character offset, line) pairs or abstain.

    A unique literal match or a change in the regular row shape can make a
    good pointer. Neither proves that the source, or the answer, is complete.
    """
    if len(content) > 62000 or not objective or len(objective) > 3000:
        return []
    lines = content.splitlines(keepends=True)
    if not 1 <= len(lines) <= 2400:
        return []
    query = re.sub(r'ctx:[0-9]+:[A-Za-z0-9_-]+', '', objective)
    terms = set(_IDENTIFIER.findall(query))
    if len(terms) > 48:
        return []
    matches = [
        terms.intersection(_IDENTIFIER.findall(line) + _FIELD_NUMBER.findall(line))
        for line in lines
    ]
    counts = Counter(term for row in matches for term in row)
    selected = {i for i, row in enumerate(matches)
                if any(counts[key] == 1 for key in row)}
    series = _numeric_series(lines) if len(content) >= 1400 else None
    if series:
        pattern, shapes, _ = series
        selected.update(i for i, shape in enumerate(shapes) if shape != pattern)
    if not 1 <= len(selected) <= 3:
        return []
    found, offset = [], 0
    for index, line in enumerate(lines):
        if index in selected:
            if len(line) > 280:
                return []
            found.append((offset, line.rstrip('\r\n')))
        offset += len(line)
    return found
