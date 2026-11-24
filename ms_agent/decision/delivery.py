"""Compact, usable material judgments with a complete JSON receipt."""
from collections import Counter
import json


def compact_selection(tool, items, rows, coverage, stats, *, classified):
    """Classification and relevance use different status/return contracts."""
    originals = {item.id: item for item in items}
    groups, review = {}, {'uncertain': [], 'unprocessed': []}
    for row in rows:
        if classified and row['status'] == 'matched':
            row['status'] = 'classified'
        status = row['status']
        if status in review:
            review[status].append(row['id'])
        elif status in ('classified', 'matched'):
            groups.setdefault(row.get('label', 'matched'), []).append(row['id'])
    counts = dict(Counter(row['status'] for row in rows))
    counts.update(discovered=len(items), candidates=min(len(items), tool.options['max_candidates']),
                  not_reviewed=0)
    partial = (bool(coverage['skipped']) or coverage['discovery_limited']
               or bool(review['unprocessed']) or bool(coverage.get('unknown_ids')))
    # Pending items are the work to hand back, not 16 arbitrary positive previews.
    pending = [row for row in rows if row['status'] in review]
    positives = [row for row in rows if row['status'] in ('classified', 'matched')]
    visible = (pending + (positives[:2] if classified else positives))[:12]
    for row in visible:
        original = originals[row['id']]
        limit = 1400 if row['status'] in review else 240 if classified else 1800
        row['snippet'] = original.text[:limit]
        row['snippet_truncated'] = len(original.text) > limit or original.truncated
    result = {
        'tool': 'select_materials', 'mode': 'classification' if classified else 'filter',
        'coverage': 'partial' if partial else 'complete',
        'scope': 'enumerated records; judgments need task-appropriate verification',
        'counts': counts, 'source': coverage, 'usage': stats,
        'groups': groups, 'group_counts': {k: len(v) for k, v in groups.items()},
        'review_ids': review, 'results': visible,
        'ready': not partial and not pending,
        'next_step': (
            'Groups contain completed classifications, not a request to classify the source again. '
            'Inspect review_ids using the supplied original snippets or line ranges, and spot-check '
            'if the task requires it. A confident label is not a relevance verdict. '
            'When coverage and review are complete, deliver the mapping from the JSON receipt; '
            'reopen the full source only if you find a concrete inconsistency.' if classified else
            'Read selected and uncertain original records. Search only selected IDs when more '
            'localization is needed. A negative judgment is not proof of absence.')}
    # The full receipt uses stable source IDs; raw record IDs are convenience only.
    assignments = {r['id']: r['label'] for r in rows if r['status'] == 'classified'}
    result.update(tool.artifacts.store_json({
        'mode': result['mode'], 'assignments': assignments,
        'groups': groups, 'review_ids': review, 'results': rows,
        'source': coverage, 'counts': counts}, namespace='semantic'))
    bound_result(result)
    return result


def bound_result(result, limit=16000):
    """Always return valid bounded JSON; the receipt retains omitted references."""
    def size():
        return len(json.dumps(result, ensure_ascii=False))
    while result['results'] and size() > limit:
        result['results'].pop()
        result['details_in_artifact'] = True
    if size() > limit:
        result.pop('groups', None)
        result.pop('review_ids', None)
        result['source'] = {k: v for k, v in result['source'].items()
                            if k not in ('skipped', 'unknown_ids')}
        result['details_in_artifact'] = True
    if size() > limit:
        result.pop('possible_overrides', None)
        result.pop('relationship_candidates', None)
        if 'topics' in result:
            result['topic_ids'] = list(result.pop('topics'))
