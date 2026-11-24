"""Summarize local trials without presenting source matching as task success.

CI labels have exact answer keys. Code/history answers require a separately
recorded source review. Failed and unisolated runs remain in the output.
"""
import argparse
import json
import re
from pathlib import Path


def estimate_cost(records, pricing):
    """Comparable list-price estimate, never an account invoice or plan charge.

    Rates are per million tokens. Cached input is a subset of prompt_tokens;
    reasoning is already included in completion_tokens. Missing rates/usage
    remain unknown rather than being reported as free.
    """
    known, missing = 0.0, []
    for record in records:
        model = record.get('model', '')
        rate = pricing.get('models', {}).get(model)
        usage = record.get('usage', {})
        if not rate or not record.get('usage_available'):
            missing.append(model or 'missing_model_or_usage')
            continue
        prompt = usage.get('prompt_tokens', 0)
        cached = usage.get('cached_tokens', 0)
        creation = usage.get('cache_creation_input_tokens', 0)
        # These experiments use OpenAI/System One normalized usage only.
        if (record.get('protocol') not in ('openai', 'systemone')
                or creation or cached > prompt):
            missing.append(model + ':unsupported_cache_accounting')
            continue
        amounts = {'input': prompt - cached, 'cache_read': cached,
                   'output': usage.get('completion_tokens', 0)}
        for kind, amount in amounts.items():
            price = rate.get(kind)
            if amount and price is None:
                missing.append(model + ':' + kind)
            elif amount:
                known += amount * price / 1_000_000
    return {'total': None if missing else round(known, 8),
            'known_total': round(known, 8), 'currency': pricing.get('currency'),
            'estimated': True, 'basis': pricing.get('basis'),
            'missing': sorted(set(missing)), 'actual_bill': None}


def extract_mapping(text, keys):
    best = {}
    for match in re.finditer('{', text):
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[match.start():])
            if isinstance(obj, dict) and len(set(obj) & keys) > len(set(best) & keys):
                best = obj
        except ValueError:
            pass
    return best


def summarize(root, pricing=None):
    truth = json.loads((root / 'quicksilver/truth/s08.json').read_text())['truth']
    rows = []
    for path in sorted((root / 'runs').glob('*/result.json')):
        data = json.loads(path.read_text())
        usage = data.get('usage', [])
        generation = [u for u in usage if u.get('protocol') != 'systemone']
        decisions = [u for u in usage if u.get('protocol') == 'systemone']
        def total(records, key):
            return sum(r.get('usage', {}).get(key) or 0 for r in records)
        calls = data.get('tool_calls', [])
        row = {
            'run': path.parent.name, 'status': data['status'],
            'eligible': bool(data.get('shell_isolation')),
            'isolation': data.get('shell_isolation', 'none: excluded'),
            'requested_model': data['requested_model'],
            'selected_model': data.get('selected_model'),
            'seconds': data['elapsed_seconds'], 'generation_calls': len(generation),
            'generation_input': total(generation, 'prompt_tokens'),
            'generation_output': total(generation, 'completion_tokens'),
            'cached_input': total(generation, 'cached_tokens'),
            'decision_calls': len(decisions),
            'decision_input': total(decisions, 'prompt_tokens'),
            'usage_is_lower_bound': data['status'] != 'completed' or any(
                not u.get('usage_available') for u in usage),
            'semantic_call_attempts': [c['tool_name'].split('---')[-1] for c in calls
                                       if c['tool_name'].startswith('semantic---')],
            'routing': data.get('route', {}),
            'quality': 'requires source review',
        }
        row['uncached_input'] = row['generation_input'] - row['cached_input']
        if pricing is not None:
            row['generation_cost'] = estimate_cost(generation, pricing)
            row['decision_cost'] = estimate_cost(decisions, pricing)
            row['total_cost'] = estimate_cost(usage, pricing)
        if path.parent.name.startswith('ci'):
            predicted = extract_mapping(data.get('final', ''), set(truth))
            row['ci_correct'] = sum(predicted.get(k) == v for k, v in truth.items())
            row['ci_coverage'] = len(set(predicted) & set(truth))
            row['quality'] = f"{row['ci_correct']}/80 exact labels"
        rows.append(row)
    return rows


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('root', type=Path)
    parser.add_argument('--pricing', type=Path,
                        help='Explicit dated per-million-token rate snapshot (JSON)')
    args = parser.parse_args()
    pricing = json.loads(args.pricing.read_text()) if args.pricing else None
    rows = summarize(args.root, pricing)
    (args.root / 'summary.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2))
    print(json.dumps({'trials': len(rows), 'eligible': sum(r['eligible'] for r in rows),
                      'completed': sum(r['eligible'] and r['status'] == 'completed' for r in rows)}))
