"""Export a local Codex transcript for a private, manually reviewed fixture.

Only user/assistant visible messages are included. Tool payloads, reasoning,
credentials and system/developer instructions are excluded. Automatic redaction
is a first pass: review the export before sending it to a model or sharing it.
"""
import argparse
import hashlib
import json
import re
from pathlib import Path

from dotenv import dotenv_values


def redact(text, secrets=()):
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        if len(secret) > 8:
            text = text.replace(secret, '[REDACTED_SECRET]')
    text = re.sub(r'(?i)\bsk[-_][A-Za-z0-9_.\\-]{8,}', '[REDACTED_KEY]', text)
    text = re.sub(r'(?i)(?:Bearer\s+)[A-Za-z0-9_./+=-]{8,}', 'Bearer [REDACTED]', text)
    text = re.sub(r'/Users/[^/\s"\x27<>]+', '/Users/local-user', text)
    text = text.replace(Path.home().name, 'local-user')
    text = re.sub(r'\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b', '[REDACTED_EMAIL]', text)
    text = re.sub(r'@[\u3400-\u9fff]+(?:\([^)]*\))?', '[REDACTED_PERSON]', text)
    text = re.sub(r'(?i)([?&](?:token|key|api_key|access_token)=)[^\s&"<>]+', r'\1[REDACTED]', text)
    return text


def export(source, destination):
    env = dotenv_values(Path(__file__).resolve().parents[3] / '.env')
    secrets = [v for k, v in env.items() if any(s in k for s in ('KEY', 'TOKEN', 'SECRET'))]
    raw = Path(source).read_bytes()
    records, summaries = [], 0
    for line in raw.splitlines():
        row = json.loads(line)
        if row.get('type') == 'compacted':
            summaries += 1
        payload = row.get('payload') or {}
        if row.get('type') != 'response_item' or payload.get('type') != 'message':
            continue
        if payload.get('role') not in ('user', 'assistant') or payload.get('channel') == 'analysis':
            continue
        text = '\n'.join(c.get('text', '') for c in payload.get('content', [])
                         if c.get('type') in ('input_text', 'output_text', 'text'))
        if not text.strip() or text.startswith(('# AGENTS.md instructions', '<environment_context>',
                                               '<external_codex_apps_')):
            continue
        records.append({'id': f'turn-{len(records) + 1:04d}', 'role': payload['role'],
                        'content': redact(text, secrets)})
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in records))
    return {'source_sha256': hashlib.sha256(raw).hexdigest(),
            'export_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'messages': len(records), 'bytes': path.stat().st_size,
            'compactions_excluded': summaries, 'manual_review_required': True}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('source')
    parser.add_argument('destination')
    args = parser.parse_args()
    print(json.dumps(export(args.source, args.destination)))
