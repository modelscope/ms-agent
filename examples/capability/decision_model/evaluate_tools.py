"""Small real-provider tool evaluation against rebuilt Quicksilver fixtures.

Inputs and answer keys remain in separate directories. No credential or source
request body is written to the report. See the experiment README for provenance.
"""
import argparse
import asyncio
import json
from pathlib import Path

from dotenv import dotenv_values
from omegaconf import OmegaConf

from ms_agent.decision.client import SystemOneClient
from ms_agent.tools.semantic import SemanticTools


def full_rows(result, workspace):
    if result.get('artifact_path'):
        text = (workspace / result['artifact_path']).read_text()
        if result.get('artifact_format') == 'json':
            return json.loads(text)['results']
        return json.loads(text.split('=== STDOUT ===\n', 1)[1].split(
            '\n\n=== STDERR ===', 1)[0])['results']
    return result['results']


async def evaluate(args):
    env = dotenv_values(Path(__file__).resolve().parents[3] / '.env')
    client = SystemOneClient(
        base_url=env[args.decision_prefix + '_BASE_URL'],
        api_key=env[args.decision_prefix + '_API_KEY'],
        model='decision-model')
    root = Path(args.data_root).resolve()
    rows = []
    try:
        async def run(case):
            sid = {'ci': 's08', 'auth': 's06', 'lodash': 's09', 'rank': 's10'}[case]
            workspace = root / 'data' / sid
            truth = json.loads((root / 'truth' / (sid + '.json')).read_text())
            tool = SemanticTools(OmegaConf.create({'output_dir': str(workspace), 'tools': {}}),
                                 client, options={'concurrency': args.concurrency,
                                                  'max_candidates': args.max_candidates})
            if case == 'ci':
                result = await tool.select_materials(truth['input'], truth['question'],
                                                    labels=truth['labelDescriptions'])
                predictions = {r['id'].split(':', 1)[1]: r.get('label')
                               for r in full_rows(result, workspace)
                               if r['status'] != 'unprocessed'}
                correct = sum(predictions.get(k) == v for k, v in truth['truth'].items())
                rows.append({'case': case, 'correct': correct,
                             'total': len(truth['truth']), 'result': result})
            elif case == 'auth':
                result = await tool.semantic_find(truth['question'], path=truth['input'],
                                                  keywords=['auth', 'credential', 'token'],
                                                  max_results=20)
                predicted = {r['path'] for r in result['results'] if r.get('score', 0) >= .65}
                predicted -= set(truth.get('neutral', []))
                expected = set(truth['truth'])
                rows.append({'case': case, 'tp': len(predicted & expected),
                             'predicted': len(predicted), 'expected': len(expected),
                             'result': result})
            else:
                keys = list(truth['queries'])
                if args.queries:
                    keys = [k for k in keys if k in args.queries.split(',')]
                for key in keys:
                    result = await tool.semantic_find(truth['queries'][key],
                                                      path=truth['input'], max_results=5)
                    if case == 'rank':
                        hit = any(r['path'] in truth['truth'][key]
                                  for r in result['results'][:3])
                    else:
                        lo, hi = truth['truth'][key]
                        hit = any(r['start_line'] <= hi and r['end_line'] >= lo
                                  for r in result['results'])
                    rows.append({'case': case, 'query': key, 'hit': hit, 'result': result})
            print(json.dumps({'finished': case, 'runs': len(rows)}), flush=True)
        # Separate task concurrency from bounded request concurrency.
        for case in args.cases.split(','):
            await run(case)
    finally:
        await client.aclose()
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(rows, ensure_ascii=False, indent=2))
    print(json.dumps([{k: v for k, v in r.items() if k != 'result'} for r in rows]))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--data-root', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--cases', default='ci,auth')
    parser.add_argument('--queries', default='')
    parser.add_argument('--concurrency', type=int, default=8)
    parser.add_argument('--max-candidates', type=int, default=128)
    parser.add_argument('--decision-prefix', default='OPENAI')
    asyncio.run(evaluate(parser.parse_args()))
