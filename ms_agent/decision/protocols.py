"""Wire formats for typed decisions. Adapters never turn a review into chat."""
from __future__ import annotations

import base64
import json
import uuid

from .types import (DecisionCapabilities, DecisionError, DecisionRequest,
                    DecisionResponse, unique_object)


MAX_PNG_BYTES = 4 * 1024 * 1024


def _image(request):
    return base64.b64encode(request.image_png).decode('ascii')


class SystemOne:
    """System One as exposed by TypeSafe, OpenRouter and Bailian."""

    path = '/systemone'
    capabilities = DecisionCapabilities(max_png_bytes=MAX_PNG_BYTES)

    @staticmethod
    def headers(key):
        return {'Authorization': 'Bearer ' + key}

    @staticmethod
    def encode(model: str, request: DecisionRequest):
        data = {
            'model': model,
            'state': request.state,
            'questions': request.questions
        }
        if request.image_png is not None:
            marker = uuid.uuid4().hex
            data['state'] = {'context': request.state, 'screenshot': marker}
            data['assets'] = {
                marker: {'type': 'image', 'format': 'png',
                         'data_base64': _image(request)}
            }
        return data

    @staticmethod
    def decode(raw, request):
        return raw


class GeminiDecisions(SystemOne):
    path = '/decisions'

    @staticmethod
    def headers(key):
        return {'x-goog-api-key': key}

    @staticmethod
    def encode(model, request):
        # The text input is a compact JSON document. Values in untrusted
        # state cannot inject Gemini parts or cause remote file fetches.
        content = json.dumps(
            request.state, ensure_ascii=False, separators=(',', ':'))
        if request.image_png is not None:
            content = [
                {'type': 'text', 'text': content},
                {'type': 'image', 'mime_type': 'image/png',
                 'data': _image(request)}
            ]
        return {'model': model, 'input': content,
                'questions': request.questions}

    @staticmethod
    def decode(raw, request):
        usage = raw.get('usage') or {}
        for source, dest in (('total_input_tokens', 'input_tokens'),
                             ('total_output_tokens', 'output_tokens')):
            if source in usage:
                usage[dest] = usage[source]
        return {**raw, 'usage': usage}


class OpenAIDecisions(SystemOne):
    path = '/decisions'
    capabilities = DecisionCapabilities(max_levels=10, max_png_bytes=MAX_PNG_BYTES)

    @staticmethod
    def encode(model, request):
        questions = []
        for name, item in request.questions.items():
            question = {
                'type': item['type'],
                'name': name,
                'instructions': item['instructions']
            }
            if item['type'] == 'noul':
                question['type'] = 'predicate'
            elif item['type'] == 'choice':
                question['choices'] = [
                    {'value': key, 'description': text}
                    for key, text in item['criteria'].items()
                ]
            else:
                # Preserve the caller's order even for identical descriptions.
                question['levels'] = [
                    {'label': str(i), 'description': text}
                    for i, text in enumerate(item['criteria'])
                ]
            questions.append(question)
        parts = [{'type': 'input_json', 'data': request.state}]
        if request.image_png is not None:
            parts.append({'type': 'input_image',
                          'image_url': 'data:image/png;base64,' + _image(request)})
        return {
            'model': model,
            'input': [{'role': 'user', 'content': parts}],
            'questions': questions
        }

    @staticmethod
    def decode(raw, request):
        answers = {}
        for item in raw['answers']:
            name, kind = item['name'], item['type']
            if name not in request.questions or name in answers:
                raise DecisionError('Invalid decision answer name')
            if kind == 'refusal':
                # Never treat refusal as an answer of "no" or silently omit it.
                raise DecisionError('Decision question declined')
            if kind == 'predicate':
                answers[name] = {'type': 'noul', 'noul': item['probability']}
                continue
            if kind not in ('choice', 'score'):
                raise DecisionError('Unknown decision answer type')
            probabilities = {}
            for option in item['probabilities']:
                value = option['value']
                if kind == 'score':
                    if type(value) is not int or option['label'] != str(value):
                        raise DecisionError('Inconsistent decision level')
                    value = str(value)
                if not isinstance(value, str) or value in probabilities:
                    raise DecisionError('Invalid decision option')
                probabilities[value] = option['probability']
            answer = {
                'type': kind,
                kind: item[kind],
                'confidence': item['confidence'],
                'probabilities': probabilities,
            }
            if kind == 'score':
                answer['legend'] = {
                    str(i): v
                    for i, v in enumerate(request.questions[name]['criteria'])
                }
            answers[name] = answer
        return {**raw, 'answers': answers}


PROTOCOLS = {
    'systemone': SystemOne,
    'openai_decisions': OpenAIDecisions,
    'gemini_decisions': GeminiDecisions,
}


def parse_response(body, protocol, request, elapsed_ms):
    try:
        raw = json.loads(body, object_pairs_hook=unique_object)
        normalized = protocol.decode(raw, request)
        return DecisionResponse.from_mapping(
            normalized, request, elapsed_ms=elapsed_ms)
    except DecisionError:
        raise
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        raise DecisionError('Malformed decision response') from None
