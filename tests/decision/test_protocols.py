"""Fixtures mirror the published API formats. No live keys required."""
import asyncio
import json

import httpx
import pytest

from ms_agent.config.decision import profile
from ms_agent.decision.client import DecisionHTTPClient
from ms_agent.decision.types import DecisionError, DecisionRequest, DecisionResponse

REQUEST = DecisionRequest(
    {'status': '未完成', 'image_url': 'just data'}, {
        'done': {'type': 'noul', 'instructions': 'Completed?'},
        'step': {
            'type': 'choice',
            'instructions': 'Next step?',
            'criteria': {'read': 'Read', 'wait': 'Wait'}
        },
        'quality': {
            'type': 'score',
            'instructions': 'Quality?',
            'criteria': ['low', 'high']
        }
    })


def fixture(protocol):
    if protocol == 'openai_decisions':
        return {
            'answers': [
                {
                    'name': 'step', 'type': 'choice', 'choice': 'read',
                    'confidence': 0.9,
                    'probabilities': [{'value': 'wait', 'probability': 0.1},
                                      {'value': 'read', 'probability': 0.9}]
                },
                {'name': 'done', 'type': 'predicate', 'probability': .2},
                {
                    'name': 'quality', 'type': 'score', 'score': .75,
                    'confidence': .75,
                    'probabilities': [
                        {'label': '1', 'value': 1, 'probability': .75},
                        {'label': '0', 'value': 0, 'probability': .25}
                    ],
                }
            ],
            'usage': {'input_tokens': 31, 'output_tokens': 0}
        }
    return {
        'answers': {
            'done': {'type': 'noul', 'noul': .2},
            'step': {
                'type': 'choice', 'choice': 'read', 'confidence': .9,
                'probabilities': {'read': .9, 'wait': .1}
            },
            'quality': {
                'type': 'score', 'confidence': .75,
                'score': .75, 'probabilities': {'0': .25, '1': .75},
                'legend': {'0': 'low', '1': 'high'}
            }
        },
        'usage': ({'total_input_tokens': 31, 'total_output_tokens': 0}
                  if protocol == 'gemini_decisions' else {'input_tokens': 31})
    }


def call(protocol, handler, *, request=REQUEST, base='https://example.test/v1'):
    async def run():
        client = DecisionHTTPClient(
            base_url=base, api_key='dummy-test', model='test',
            protocol=protocol, transport=httpx.MockTransport(handler))
        try:
            return await client.decide(request)
        finally:
            await client.aclose()
    return asyncio.run(run())


@pytest.mark.parametrize('protocol', [
    'systemone', 'openai_decisions', 'gemini_decisions'
])
def test_typed_payload_and_normalization(protocol):
    def handler(req):
        body = json.loads(req.content)
        assert body['model'] == 'test' and 'messages' not in body
        assert not req.url.query
        if protocol == 'gemini_decisions':
            assert 'authorization' not in req.headers
            assert req.headers['x-goog-api-key'] == 'dummy-test'
            assert req.url.path == '/v1beta/decisions'
            assert json.loads(body['input']) == REQUEST.state
            assert body['questions'] == REQUEST.questions
        else:
            assert req.headers['authorization'] == 'Bearer dummy-test'
            assert 'x-goog-api-key' not in req.headers
            if protocol == 'systemone':
                assert req.url.path == '/v1/systemone'
                assert body['state'] == REQUEST.state
            else:
                assert req.url.path == '/v1/decisions'
                assert body['input'] == [{
                    'role': 'user', 'content': [
                        {'type': 'input_json', 'data': REQUEST.state}]
                }]
                a, b, c = body['questions']
                assert a['type'] == 'predicate' and a['name'] == 'done'
                assert b['choices'][0] == {'value': 'read', 'description': 'Read'}
                assert c['levels'][1] == {'label': '1', 'description': 'high'}
        data = fixture(protocol)
        data['usage']['debug'] = {'request': 'private trace'}
        data['model'] = {'untrusted': 'private trace'}
        return httpx.Response(200, json=data)

    url = ('https://generativelanguage.googleapis.com/v1beta/openai/'
           if protocol == 'gemini_decisions' else
           'https://example.test/v1/systemone'
           if protocol == 'systemone' else 'https://example.test/v1/decisions')
    result = call(protocol, handler, base=url)
    assert result.answers['done']['noul'] == .2
    assert result.answers['quality']['score'] == .75
    assert result.answers['step']['probabilities']['read'] == .9
    assert result.usage['input_tokens'] == 31
    assert 'debug' not in result.usage and 'private trace' not in result.model
    assert profile({'protocol': protocol})['protocol'] == protocol


@pytest.mark.parametrize('invalid', [
    'names', 'choices', 'refusal', 'probability', 'level', 'usage', 'missing',
    'unexpected', 'server', 'redirect', 'json'
])
def test_bad_provider_responses_are_not_silent_negatives(invalid):
    def handler(req):
        payload = fixture('openai_decisions')
        answers = payload['answers']
        if invalid == 'names':
            answers.append(answers[0])
        if invalid == 'choices':
            answers[0]['probabilities'].append(answers[0]['probabilities'][0])
        if invalid == 'refusal':
            answers[1]['type'] = 'refusal'
        if invalid == 'probability':
            answers[0]['probabilities'][0]['probability'] = -1
        if invalid == 'level':
            answers[2]['probabilities'][0]['label'] = '0'
        if invalid == 'usage':
            payload['usage']['input_tokens'] = 'bad'
        if invalid == 'missing':
            answers.pop()
        if invalid == 'unexpected':
            answers[0]['name'] = 'not_requested'
        if invalid == 'server':
            return httpx.Response(503, text='do-not-log')
        if invalid == 'redirect':
            return httpx.Response(302, headers={'location': 'https://elsewhere.test'})
        if invalid == 'json':
            return httpx.Response(200, text='{"answers": [], "answers": {}}')
        return httpx.Response(200, json=payload)

    with pytest.raises(DecisionError) as exc:
        call('openai_decisions', handler)
    assert 'dummy-test' not in str(exc.value)
    assert 'do-not-log' not in str(exc.value)


@pytest.mark.parametrize('protocol',
                         ['systemone', 'openai_decisions', 'gemini_decisions'])
@pytest.mark.parametrize('field', ['probability', 'score'])
def test_large_integer_in_decision_batch_isolated(protocol, field):
    from ms_agent.decision.batch import DecisionBatchRunner

    async def run():
        calls = 0

        def handler(req):
            nonlocal calls
            calls += 1
            payload = fixture(protocol)
            if calls == 1:
                if protocol == 'openai_decisions':
                    if field == 'probability':
                        payload['answers'][1]['probability'] = 10**400
                    else:
                        payload['answers'][2]['score'] = 10**400
                elif field == 'probability':
                    payload['answers']['done']['noul'] = 10**400
                else:
                    payload['answers']['quality']['score'] = 10**400
            return httpx.Response(200, json=payload)

        client = DecisionHTTPClient(
            base_url='https://example.test/v1',
            api_key='dummy-test',
            model='test',
            protocol=protocol,
            transport=httpx.MockTransport(handler))
        try:
            runner = DecisionBatchRunner(client, concurrency=1)
            results, usage = await runner.run_requests([REQUEST, REQUEST])
            assert results[0] == {
                'status': 'unprocessed',
                'reason': 'decision_unavailable'
            }
            assert results[1]['status'] == 'processed'
            assert results[1]['answers']['quality']['score'] == .75
            assert usage['requests'] == 2
            assert usage['completed_requests'] == 1
            assert usage['unprocessed'] == 1
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize('body', [
    '{"answers":{"q":{"type":"noul","noul":NaN}}}',
    '{"answers":{"q":{"type":"noul","noul":2}}}',
    '{"answers":{"q":{"type":"noul","noul":true}}}',
    '{"answers":{"q":{"type":"choice","choice":"x"}}}', 'null', 'not-json',
])
def test_invalid_native_answers(body):
    request = DecisionRequest({}, {'q': REQUEST.questions['done']})
    with pytest.raises(DecisionError):
        DecisionResponse.parse(body, request)


@pytest.mark.parametrize('value', ['sk-' + '7s5bZXBq' * 4, 'sk-sp-' + 'aB9.' * 12,
                                   '-----BEGIN ' + 'PRIVATE KEY-----'])
def test_sensitive_decision_payload_never_reaches_http(value):
    request = DecisionRequest({'tool_output': value}, REQUEST.questions)
    with pytest.raises(DecisionError) as exc:
        call('systemone', lambda _: pytest.fail('Unexpected HTTP call'), request=request)
    assert value not in str(exc.value)


def test_limits_and_endpoint_mismatch_fail_before_io():
    def forbidden(_):
        pytest.fail('Unexpected HTTP call')

    with pytest.raises(DecisionError):
        call('openai_decisions', forbidden, request=DecisionRequest({}, {
            'x': {'type': 'score', 'instructions': 'Score',
                  'criteria': [str(i) for i in range(11)]}}))
    with pytest.raises(DecisionError):
        call('gemini_decisions', forbidden,
             base='https://example.test/v1/systemone')


@pytest.mark.parametrize('protocol', [
    'systemone', 'openai_decisions', 'gemini_decisions'
])
def test_explicit_screenshot_only_and_no_remote_urls(protocol):
    import base64
    from dataclasses import replace
    png = b'\x89PNG\r\n\x1a\n' + b'fixture'
    encoded = base64.b64encode(png).decode()

    def handler(req):
        data = json.loads(req.content)
        if protocol == 'systemone':
            assert req.headers['TypeSafe-Danger-Zone-Images'] == 'true'
            marker = data['state']['screenshot']
            assert data['assets'][marker]['data_base64'] == encoded
        elif protocol == 'openai_decisions':
            part = data['input'][0]['content'][1]
            assert part == {'type': 'input_image',
                            'image_url': 'data:image/png;base64,' + encoded}
        else:
            assert data['input'][1] == {
                'type': 'image', 'data': encoded, 'mime_type': 'image/png'}
        return httpx.Response(200, json=fixture(protocol))

    req = replace(REQUEST, image_png=png)
    assert 'fixture' not in repr(req)
    call(protocol, handler, request=req)
    for image in (b'https://example.test/screenshot', png + bytes(4 * 1024 * 1024)):
        with pytest.raises(DecisionError, match='PNG'):
            call(protocol, lambda _: pytest.fail('Unexpected request'),
                 request=replace(REQUEST, image_png=image))
