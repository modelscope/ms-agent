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
    # Groups already carry every assigned ID. Only pending rows need broad
    # source context, with a small sample for field and interpretation checks.
    visible = (pending + positives[:3])[:12]
    for row in visible:
        original = originals[row['id']]
        limit = 1400 if row['status'] in review else 320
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
            'Groups contain all decided source IDs, including entries outside the previews. '
            'Resolve uncertain and unprocessed IDs using their snippets or individual line '
            'ranges before claiming completeness. When ready, use the groups for the requested '
            'list or counts. Recheck specific records when necessary; do not repeat the whole '
            'classification without a concrete discrepancy. These are model judgments.')}
    # The API keeps qualified IDs for tool composition. An extra delivery
    # view is safe only for one JSONL source with explicit, unique record IDs.
    if (not partial and not pending and items
            and len({i.path for i in items}) == 1
            and items[0].path.endswith(('.jsonl', '.ndjson'))):
        try:
            ids = {i.id: json.loads(i.text)['id'] for i in items}
            if all(isinstance(x, str) and x.strip() for x in ids.values()) and (
                    len(set(ids.values())) == len(items)):
                result['record_groups'] = {
                    label: [ids[x] for x in group] for label, group in groups.items()
                }
                result['next_step'] = (
                    'record_groups is the result using original IDs, including rows outside '
                    'the preview. Use it directly for the requested list. Verify a specific '
                    'row if needed. Do not reclassify the whole collection without a concrete '
                    'discrepancy. The artifact preserves all references.')
        except (ValueError, KeyError, TypeError, RecursionError):
            pass
    # The full receipt uses stable source IDs; raw record IDs are convenience only.
    assignments = {r['id']: r['label'] for r in rows if r['status'] == 'classified'}
    result.update(tool.artifacts.store_json({
        'mode': result['mode'], 'assignments': assignments,
        'groups': groups, 'review_ids': review, 'results': rows,
        **({'record_groups': result['record_groups']} if 'record_groups' in result else {}),
        'source': coverage, 'counts': counts}, namespace='semantic'))
    bound_result(result)
    return result


def bound_result(result, limit=16000):
    """Always return valid bounded JSON; the receipt retains omitted references."""
    def size():
        return len(json.dumps(result, ensure_ascii=False))
    if size() > limit:
        if result.pop('record_groups', None) is not None:
            result['next_step'] = ('Use the qualified IDs in groups. The JSON artifact '
                                   'preserves all source references.')
    while result['results'] and size() > limit:
        result['results'].pop()
        result['details_in_artifact'] = True
    if size() > limit:
        result.pop('groups', None)
        result['next_step'] = ('Open the JSON artifact to see all groups and review IDs. '
                               'Do not infer completeness from the preview.')
        result.pop('review_ids', None)
        result['source'] = {k: v for k, v in result['source'].items()
                            if k not in ('skipped', 'unknown_ids')}
        result['details_in_artifact'] = True
    if size() > limit:
        result.pop('possible_overrides', None)
        result.pop('relationship_candidates', None)
        if 'topics' in result:
            result['topic_ids'] = list(result.pop('topics'))
