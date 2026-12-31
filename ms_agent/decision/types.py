"""Provider-independent request validation and typed probabilistic answers."""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

# Dotted token-plan keys and private key blocks complement the SDK's
# high-confidence free-text checks. Never include the match in an error.
_CREDENTIAL = re.compile(
    r'(?<![\w-])sk-sp-[A-Za-z0-9_.-]{16,}|'
    r'-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----')


def contains_credential(text: str) -> bool:
    from ms_agent.command.usage import contains_secret
    return bool(_CREDENTIAL.search(text)) or contains_secret(text)


class DecisionError(ValueError):
    """A decision could not be used; contains no provider credentials/body."""


@dataclass(frozen=True)
class DecisionCapabilities:
    types: tuple[str, ...] = ('noul', 'choice', 'score')
    max_questions: int = 16
    max_options: int = 255
    max_input_chars: int = 64000
    max_levels: int = 255
    max_png_bytes: int = 0


@dataclass(frozen=True)
class DecisionRequest:
    state: dict[str, Any]
    questions: dict[str, dict[str, Any]]
    request_id: str = ''
    # Only caller-supplied image bytes. Never capture a browser or fetch a URL.
    image_png: bytes | None = field(default=None, repr=False)

    def validate(self, caps: DecisionCapabilities) -> None:
        if self.image_png is not None:
            if (not isinstance(self.image_png, bytes)
                    or not self.image_png.startswith(b'\x89PNG\r\n\x1a\n')
                    or len(self.image_png) > caps.max_png_bytes):
                raise DecisionError('Unsupported or oversized PNG input')
        if not isinstance(self.state, dict) or not isinstance(
                self.questions, dict):
            raise DecisionError(
                'Decision state and questions must be JSON objects')
        if not self.questions or len(self.questions) > caps.max_questions:
            raise DecisionError('Invalid number of decision questions')
        try:
            encoded = json.dumps(
                {
                    'state': self.state,
                    'questions': self.questions
                },
                ensure_ascii=False,
                allow_nan=False)
        except (ValueError, TypeError):
            raise DecisionError(
                'Decision input must be finite JSON data') from None
        if len(encoded) > caps.max_input_chars:
            raise DecisionError('Decision input exceeds the configured limit')
        if contains_credential(encoded):
            raise DecisionError('Decision input may contain credentials')
        for key, q in self.questions.items():
            if not isinstance(key, str) or not key or not isinstance(q, dict):
                raise DecisionError('Invalid decision question')
            kind = q.get('type')
            if kind not in caps.types or not isinstance(
                    q.get('instructions'), str):
                raise DecisionError('Unsupported decision question type')
            if kind == 'noul':
                continue
            criteria = q.get('criteria')
            if (kind == 'choice' and not isinstance(criteria, dict)
                    or kind == 'score' and not isinstance(criteria, list)):
                raise DecisionError('Invalid decision criteria')
            limit = caps.max_levels if kind == 'score' else caps.max_options
            if not 2 <= len(criteria) <= limit:
                raise DecisionError('Invalid number of decision options')
            if isinstance(criteria, dict) and not all(
                    isinstance(k, str) and k for k in criteria):
                raise DecisionError(
                    'Decision option IDs must be nonempty strings')
            values = criteria.values() if isinstance(criteria,
                                                     dict) else criteria
            if not all(isinstance(v, str) and v for v in values):
                raise DecisionError('Decision options need descriptions')


def _prob(value: Any) -> float:
    # Bounds must be checked before math.isfinite, which converts integers to
    # float and can raise OverflowError on a malformed provider response.
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not 0 <= value <= 1 or not math.isfinite(value)):
        raise DecisionError('Invalid decision probability')
    return float(value)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise DecisionError('Duplicate key in decision response')
        result[key] = value
    return result


@dataclass(frozen=True)
class DecisionResponse:
    answers: dict[str, dict[str, Any]]
    model: str = ''
    usage: dict = field(default_factory=dict)
    elapsed_ms: float = 0

    @classmethod
    def parse(cls, body: str, request: DecisionRequest, *, elapsed_ms=0):
        try:
            raw = json.loads(body, object_pairs_hook=unique_object)
        except (ValueError, TypeError, RecursionError):
            raise DecisionError('Malformed decision response') from None
        return cls.from_mapping(raw, request, elapsed_ms=elapsed_ms)

    @classmethod
    def from_mapping(cls, raw, request: DecisionRequest, *, elapsed_ms=0):
        try:
            answers = raw['answers']
            if not isinstance(answers, dict):
                raise DecisionError('Invalid decision answers')
            if set(answers) != set(request.questions):
                raise DecisionError('Decision question IDs do not match')
            for key, question in request.questions.items():
                answer = answers[key]
                if answer['type'] != question['type']:
                    raise DecisionError('Decision answer type does not match')
                if answer['type'] == 'noul':
                    _prob(answer['noul'])
                    continue
                probabilities = answer['probabilities']
                criteria = question['criteria']
                expected = set(criteria) if isinstance(criteria, dict) else {
                    str(i)
                    for i in range(len(criteria))
                }
                if set(probabilities) != expected:
                    raise DecisionError('Decision options do not match')
                values = [_prob(p) for p in probabilities.values()]
                # Some providers round to two places. A long list must not
                # make empty distributions or grossly invalid mass acceptable.
                tolerance = min(0.1, 0.005 * len(values)) + 1e-9
                if abs(sum(values) - 1) > tolerance:
                    raise DecisionError('Invalid decision distribution')
                if 'confidence' in answer:
                    _prob(answer['confidence'])
                if answer['type'] == 'choice':
                    if answer['choice'] not in expected:
                        raise DecisionError('Unknown decision choice')
                    if probabilities[answer['choice']] + 0.01 < max(values):
                        raise DecisionError(
                            'Decision choice conflicts with its distribution')
                else:
                    mean = sum(int(k) * v for k, v in probabilities.items())
                    score = answer['score']
                    tolerance = 0.005 * sum(range(len(values))) + 0.01
                    if (isinstance(score, bool)
                            or not isinstance(score, (int, float))
                            or not 0 <= score <= len(values) - 1
                            or not math.isfinite(score)
                            or abs(score - mean) > tolerance):
                        raise DecisionError('Invalid decision score')
            usage = raw.get('usage', {})
            if not isinstance(usage, dict):
                raise DecisionError('Invalid decision usage')
            # Usage enters the session journal. Exclude provider debug fields.
            counts = {}
            for key in ('input_tokens', 'output_tokens', 'total_tokens',
                        'cached_tokens', 'cache_read_input_tokens',
                        'cache_creation_input_tokens', 'reasoning_tokens'):
                if key in usage:
                    if type(usage[key]) is not int or usage[key] < 0:
                        raise DecisionError('Invalid decision token count')
                    counts[key] = usage[key]
            model = raw.get('model', '')
            if not isinstance(model, str) or len(model) > 512 or contains_credential(model):
                model = ''
            return cls(answers, model, counts, elapsed_ms)
        except DecisionError:
            raise
        except (ValueError, TypeError, KeyError, AttributeError):
            raise DecisionError('Malformed decision response') from None


class DecisionClient(Protocol):
    capabilities: DecisionCapabilities

    async def decide(self,
                     request: DecisionRequest,
                     *,
                     timeout: float = 5) -> DecisionResponse:
        ...

    async def aclose(self) -> None:
        ...
