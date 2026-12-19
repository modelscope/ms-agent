import json

import pytest

from ms_agent.llm.utils import Message
from ms_agent.permission.provider import LlmDecisionProvider


@pytest.mark.asyncio
async def test_approval_model_receives_policy_and_accepts_fenced_json():
    class Model:

        calls = 0

        def generate(self, messages, **kwargs):
            self.calls += 1
            assert kwargs['tools'] == []
            assert kwargs['reasoning_effort'] == 'off'
            assert kwargs['max_continue_runs'] == 1
            payload = json.loads(messages[-1].content)
            assert payload['effective_policy'] == {
                'allowed_directories': ['/tmp'],
                'read_only_directories': ['/reference'],
            }
            assert payload['risk_context'] == 'Path includes a variable'
            return Message(
                role='assistant',
                content='```json\n{"action": "allow_once", "reason": "Read only"}\n```',
            )

    model = Model()
    provider = LlmDecisionProvider(
        model,
        effective_policy={
            'allowed_directories': ('/tmp', ),
            'read_only_directories': ('/reference', ),
        },
    )
    decision = await provider.decide('code_executor---shell_executor',
                                     {'command': 'grep pattern "$file"'},
                                     'Path includes a variable', [])
    assert decision.action == 'allow_once'
    assert decision.reason == 'Read only'
    assert model.calls == 1
