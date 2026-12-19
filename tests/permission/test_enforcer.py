"""Tests for PermissionEnforcer."""

import pytest

from ms_agent.permission.config import PermissionConfig
from ms_agent.permission.enforcer import PermissionEnforcer
from ms_agent.permission.handler import (
    AutoPermissionHandler,
    PermissionAction,
    PermissionResponse,
)
from ms_agent.permission.memory import PermissionMemory


def _interactive_config(**kwargs) -> PermissionConfig:
    """Build ask-mode config via from_dict (restricted → ask)."""
    raw = {'mode': 'restricted', **kwargs}
    if 'whitelist' in raw:
        raw['whitelist'] = list(raw['whitelist'])
    if 'blacklist' in raw:
        raw['blacklist'] = list(raw['blacklist'])
    config = PermissionConfig.from_dict(raw)
    assert config.mode == 'ask'
    return config


class MockDenyHandler:
    async def ask(self, tool_name, tool_args, context, suggestions=None):
        return PermissionResponse(action=PermissionAction.DENY, feedback='Denied by mock')


class MockAllowHandler:
    async def ask(self, tool_name, tool_args, context, suggestions=None):
        return PermissionResponse(action=PermissionAction.ALLOW_ONCE)


class MockAlwaysHandler:
    async def ask(self, tool_name, tool_args, context, suggestions=None):
        return PermissionResponse(
            action=PermissionAction.ALLOW_ALWAYS,
            pattern=tool_name,
        )


@pytest.fixture
def auto_enforcer():
    config = PermissionConfig(mode='auto')
    return PermissionEnforcer(config=config)


@pytest.fixture
def interactive_enforcer(tmp_path):
    config = _interactive_config(
        whitelist=('file_system---read_file',),
        blacklist=('code_executor---shell_executor:rm -rf *',),
    )
    handler = MockAllowHandler()
    memory = PermissionMemory(project_path=tmp_path)
    return PermissionEnforcer(config=config, handler=handler, memory=memory)


class TestAutoMode:
    @pytest.mark.asyncio
    async def test_always_allows(self, auto_enforcer):
        r = await auto_enforcer.check('any_tool', {})
        assert r.action == 'allow'
        assert 'Auto mode' in r.reason

    @pytest.mark.asyncio
    async def test_blacklist_denies(self):
        # A blacklist entry outranks even auto mode. The list ships EMPTY now
        # (network commands are ask rules, not refusals), so this states its own
        # rule rather than leaning on a default.
        config = PermissionConfig(
            mode='auto',
            blacklist=('code_executor---shell_executor:curl *', ),
        )
        r = await PermissionEnforcer(config=config).check(
            'code_executor---shell_executor',
            {'command': 'curl http://example.com'},
        )
        assert r.action == 'deny'
        assert 'blacklist' in r.reason


class TestFullAccessMode:
    @pytest.mark.asyncio
    async def test_allows_non_blacklisted(self):
        config = PermissionConfig(mode='strict')
        assert config.mode == 'full-access'
        enforcer = PermissionEnforcer(config=config)
        r = await enforcer.check('file_system---read_file', {'path': '/test'})
        assert r.action == 'allow'
        assert 'Full-access mode' in r.reason

    @pytest.mark.asyncio
    async def test_blacklist_denies(self):
        config = PermissionConfig(
            mode='full-access',
            blacklist=('code_executor---shell_executor:rm -rf *',),
        )
        enforcer = PermissionEnforcer(config=config)
        r = await enforcer.check(
            'code_executor---shell_executor',
            {'command': 'rm -rf /tmp'},
        )
        assert r.action == 'deny'
        assert 'blacklist' in r.reason


class TestInteractiveMode:
    @pytest.mark.asyncio
    async def test_whitelist_allows(self, interactive_enforcer):
        r = await interactive_enforcer.check('file_system---read_file', {'path': '/test'})
        assert r.action == 'allow'
        assert 'whitelist' in r.reason

    @pytest.mark.asyncio
    async def test_blacklist_denies(self, interactive_enforcer):
        r = await interactive_enforcer.check(
            'code_executor---shell_executor',
            {'command': 'rm -rf /tmp'},
        )
        assert r.action == 'deny'
        assert 'blacklist' in r.reason

    @pytest.mark.asyncio
    async def test_unknown_asks_handler(self, interactive_enforcer):
        r = await interactive_enforcer.check('unknown---tool', {'arg': 'val'})
        assert r.action == 'allow'  # MockAllowHandler returns allow_once

    @pytest.mark.asyncio
    async def test_deny_handler(self, tmp_path):
        config = _interactive_config()
        handler = MockDenyHandler()
        memory = PermissionMemory(project_path=tmp_path)
        enforcer = PermissionEnforcer(config=config, handler=handler, memory=memory)

        r = await enforcer.check('unknown---tool', {})
        assert r.action == 'deny'


class TestBlacklistPriority:
    @pytest.mark.asyncio
    async def test_blacklist_over_whitelist(self, tmp_path):
        config = _interactive_config(
            whitelist=('code_executor---*',),
            blacklist=('code_executor---shell_executor:rm *',),
        )
        enforcer = PermissionEnforcer(
            config=config,
            handler=MockAllowHandler(),
            memory=PermissionMemory(project_path=tmp_path),
        )
        r = await enforcer.check(
            'code_executor---shell_executor',
            {'command': 'rm -rf /'},
        )
        assert r.action == 'deny'


class TestMemoryIntegration:
    @pytest.mark.asyncio
    async def test_session_memory(self, tmp_path):
        config = _interactive_config()
        memory = PermissionMemory(project_path=tmp_path)
        memory.add_session('custom---tool')
        enforcer = PermissionEnforcer(
            config=config,
            handler=MockDenyHandler(),
            memory=memory,
        )
        r = await enforcer.check('custom---tool', {})
        assert r.action == 'allow'

    @pytest.mark.asyncio
    async def test_persistent_memory(self, tmp_path):
        config = _interactive_config()
        memory = PermissionMemory(project_path=tmp_path)
        memory.add('custom---tool', scope='project')
        enforcer = PermissionEnforcer(
            config=config,
            handler=MockDenyHandler(),
            memory=memory,
        )
        r = await enforcer.check('custom---tool', {})
        assert r.action == 'allow'

    @pytest.mark.asyncio
    async def test_allow_always_persists(self, tmp_path):
        config = _interactive_config()
        memory = PermissionMemory(project_path=tmp_path)
        enforcer = PermissionEnforcer(
            config=config,
            handler=MockAlwaysHandler(),
            memory=memory,
        )

        r = await enforcer.check('new---tool', {})
        assert r.action == 'allow'

        # Second call should match from memory
        enforcer2 = PermissionEnforcer(
            config=config,
            handler=MockDenyHandler(),
            memory=memory,
        )
        r2 = await enforcer2.check('new---tool', {})
        assert r2.action == 'allow'


class TestModifyAction:
    @pytest.mark.asyncio
    async def test_modify_returns_updated_args(self, tmp_path):
        class MockModifyHandler:
            async def ask(self, tool_name, tool_args, context, suggestions=None):
                return PermissionResponse(
                    action=PermissionAction.MODIFY,
                    updated_args={'command': 'ls -la'},
                )

        config = _interactive_config()
        enforcer = PermissionEnforcer(
            config=config,
            handler=MockModifyHandler(),
            memory=PermissionMemory(project_path=tmp_path),
        )
        r = await enforcer.check('code_executor---shell_executor', {'command': 'rm -rf /'})
        assert r.action == 'allow'
        assert r.updated_args == {'command': 'ls -la'}


class TestNetworkCommandsAsk:
    """curl/wget/ssh/... used to sit in the DEFAULT BLACKLIST, which nothing can
    override — so the agent reported "blocked" and the user had no way to permit
    it, in any mode. They are ask rules now: confirmed, never silently refused."""

    @pytest.mark.asyncio
    async def test_curl_asks_in_interactive_mode(self, tmp_path):
        class Probe:
            asked = 0

            async def ask(self, tool_name, tool_args, context, suggestions=None):
                Probe.asked += 1
                return PermissionResponse(action=PermissionAction.ALLOW_ONCE)

        enforcer = PermissionEnforcer(
            config=_interactive_config(),
            handler=Probe(),
            memory=PermissionMemory(project_path=tmp_path),
        )
        r = await enforcer.check('code_executor---shell_executor',
                                 {'command': 'curl --version'})
        assert r.action == 'allow'
        assert Probe.asked == 1

    @pytest.mark.asyncio
    async def test_curl_still_asks_under_full_access(self, tmp_path):
        """Reaching the network is worth one deliberate click even from a user
        who waved the agent through everything else — the ask rule outranks the
        mode AND the whitelist."""
        class Probe:
            asked = 0

            async def ask(self, tool_name, tool_args, context, suggestions=None):
                Probe.asked += 1
                return PermissionResponse(action=PermissionAction.ALLOW_ONCE)

        config = PermissionConfig.from_dict({
            'mode': 'full-access',
            'whitelist': ['code_executor---shell_executor'],
        })
        enforcer = PermissionEnforcer(
            config=config,
            handler=Probe(),
            memory=PermissionMemory(project_path=tmp_path),
        )
        r = await enforcer.check('code_executor---shell_executor',
                                 {'command': 'curl https://example.com'})
        assert r.action == 'allow'
        assert Probe.asked == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'provider_action,expected_action,expected_asks',
        [('allow_once', 'allow', 0), ('deny', 'deny', 0),
         ('uncertain', 'allow', 1)],
    )
    async def test_curl_uses_provider_in_auto_mode(
            self, tmp_path, provider_action, expected_action, expected_asks):
        from ms_agent.permission.provider import ProviderDecision

        class Provider:

            async def decide(self, tool_name, tool_args, context, suggestions):
                assert context == f'Ask rule matched: {tool_name}:curl *'
                return ProviderDecision(provider_action, 'Provider reason')

        class Handler:
            asked = 0

            async def ask(self, tool_name, tool_args, context, suggestions=None):
                self.asked += 1
                assert context == 'Provider reason'
                return PermissionResponse(action=PermissionAction.ALLOW_ONCE)

        handler = Handler()
        enforcer = PermissionEnforcer(
            config=PermissionConfig.from_dict({'mode': 'auto'}),
            handler=handler,
            memory=PermissionMemory(project_path=tmp_path),
            provider=Provider(),
        )
        decision = await enforcer.check('code_executor---shell_executor',
                                        {'command': 'curl https://example.com'})
        assert decision.action == expected_action
        assert handler.asked == expected_asks

    @pytest.mark.asyncio
    async def test_ordinary_command_unaffected_in_auto_mode(self, tmp_path):
        class Probe:
            asked = 0

            async def ask(self, tool_name, tool_args, context, suggestions=None):
                Probe.asked += 1
                return PermissionResponse(action=PermissionAction.ALLOW_ONCE)

        enforcer = PermissionEnforcer(
            config=PermissionConfig.from_dict({'mode': 'auto'}),
            handler=Probe(),
            memory=PermissionMemory(project_path=tmp_path),
        )
        r = await enforcer.check('code_executor---shell_executor',
                                 {'command': 'ls -la'})
        assert r.action == 'allow'
        assert Probe.asked == 0

    @pytest.mark.asyncio
    async def test_curl_denied_when_nobody_can_be_asked(self, tmp_path):
        """Headless: AutoPermissionHandler answers "allow" to everything, so
        running the thing an ask rule exists to gate would be worse than
        refusing."""
        enforcer = PermissionEnforcer(
            config=PermissionConfig.from_dict({'mode': 'auto'}),
            handler=AutoPermissionHandler(),
            memory=PermissionMemory(project_path=tmp_path),
        )
        r = await enforcer.check('code_executor---shell_executor',
                                 {'command': 'curl https://example.com'})
        assert r.action == 'deny'
        assert 'No permission decision provider is configured' in r.reason

    @pytest.mark.asyncio
    async def test_allow_network_opts_out(self, tmp_path):
        class Probe:
            asked = 0

            async def ask(self, tool_name, tool_args, context, suggestions=None):
                Probe.asked += 1
                return PermissionResponse(action=PermissionAction.ALLOW_ONCE)

        config = PermissionConfig.from_dict({
            'mode': 'auto',
            'allow_network': True,
        })
        enforcer = PermissionEnforcer(
            config=config,
            handler=Probe(),
            memory=PermissionMemory(project_path=tmp_path),
        )
        r = await enforcer.check('code_executor---shell_executor',
                                 {'command': 'curl https://example.com'})
        assert r.action == 'allow'
        assert Probe.asked == 0

class TestAutoDecidesUncertainCalls:
    @pytest.mark.asyncio
    async def test_provider_allow_and_deny(self, tmp_path):
        from ms_agent.permission.enforcer import PermissionDecision
        from ms_agent.permission.provider import ProviderDecision

        class Provider:
            def __init__(self):
                self.action = 'allow_once'

            async def decide(self, tool_name, tool_args, context, suggestions):
                return ProviderDecision(self.action, reason=context or 'because')

        provider = Provider()
        enforcer = PermissionEnforcer(
            config=PermissionConfig(mode='auto'),
            handler=MockDenyHandler(),
            memory=PermissionMemory(project_path=tmp_path),
            provider=provider,
        )
        allowed = await enforcer.check(
            'code_executor---shell_executor',
            {'command': 'python3 -c "print(1)"'},
            force_decision=PermissionDecision(action='ask', reason='runs code'),
        )
        assert allowed.action == 'allow'
        assert 'runs code' in allowed.reason

        provider.action = 'deny'
        denied = await enforcer.check(
            'code_executor---shell_executor',
            {'command': 'python3 -c "print(1)"'},
            force_decision=PermissionDecision(
                action='ask', reason='runs code'),
        )
        assert denied.action == 'deny'

    @pytest.mark.asyncio
    async def test_uncertain_without_a_person_is_denied(self, tmp_path):
        enforcer = PermissionEnforcer(
            config=PermissionConfig(mode='auto'),
            memory=PermissionMemory(project_path=tmp_path),
        )
        from ms_agent.permission.enforcer import PermissionDecision
        decision = await enforcer.check(
            'file_system---read_file',
            {'path': '/tmp/x'},
            force_decision=PermissionDecision(action='ask', reason='outside'),
        )
        assert decision.action == 'deny'
        assert 'uncertain' in decision.reason.lower()


class TestRememberedPatternBreadth:
    """`allow_always` remembering the approval at PROJECT scope is BY DESIGN —
    the user asked for "从此放行". What was wrong is WHAT got remembered: with no
    pattern supplied the bare TOOL NAME was stored, and for the shell that means
    every future command, so approving `ls -la` once permanently released the
    entire shell — which is what made it look like the whole project had been
    switched to full access."""

    class _PatternlessAlways:
        """A UI that answers the ask without naming a pattern — what the WebUI
        authorization card sends."""

        async def ask(self, tool_name, tool_args, context, suggestions=None):
            return PermissionResponse(action=PermissionAction.ALLOW_ALWAYS)

    @pytest.mark.asyncio
    async def test_shell_remembers_the_command_not_the_whole_tool(self, tmp_path):
        memory = PermissionMemory(project_path=tmp_path)
        enforcer = PermissionEnforcer(
            config=_interactive_config(),
            handler=self._PatternlessAlways(),
            memory=memory,
        )
        r = await enforcer.check('code_executor---shell_executor',
                                 {'command': 'ls -la'})
        assert r.action == 'allow'
        # The approved command, remembered — including with no arguments at all.
        assert memory.matches('code_executor---shell_executor',
                              {'command': 'ls /tmp'})
        assert memory.matches('code_executor---shell_executor',
                              {'command': 'ls'})
        # A DIFFERENT command is not covered by having approved `ls`.
        assert not memory.matches('code_executor---shell_executor',
                                  {'command': 'rm -rf build'})

    @pytest.mark.asyncio
    async def test_the_narrow_pattern_persists_to_the_project(self, tmp_path):
        """The approval outliving the conversation is the FEATURE; only its
        reach across commands was ever too wide."""
        enforcer = PermissionEnforcer(
            config=_interactive_config(),
            handler=self._PatternlessAlways(),
            memory=PermissionMemory(project_path=tmp_path),
        )
        await enforcer.check('code_executor---shell_executor',
                             {'command': 'ls -la'})
        # A fresh memory — i.e. a new conversation — reads the same file back.
        reloaded = PermissionMemory(project_path=tmp_path)
        assert reloaded.matches('code_executor---shell_executor',
                                {'command': 'ls -la'})
        assert not reloaded.matches('code_executor---shell_executor',
                                    {'command': 'curl https://example.com'})

    @pytest.mark.asyncio
    async def test_argument_less_command_remembers_itself(self, tmp_path):
        """Approving bare `whoami` must cover `whoami` — the remembered pattern
        used not to match the very command it was generated from."""
        memory = PermissionMemory(project_path=tmp_path)
        enforcer = PermissionEnforcer(
            config=_interactive_config(),
            handler=self._PatternlessAlways(),
            memory=memory,
        )
        await enforcer.check('code_executor---shell_executor',
                             {'command': 'whoami'})
        assert memory.matches('code_executor---shell_executor',
                              {'command': 'whoami'})

    @pytest.mark.asyncio
    async def test_fallback_never_widens_past_the_tool(self, tmp_path):
        """`web_search` suggests a server-wide `web_search---*`; a FALLBACK must
        not be broader than the tool the user actually approved."""
        memory = PermissionMemory(project_path=tmp_path)
        enforcer = PermissionEnforcer(
            config=_interactive_config(),
            handler=self._PatternlessAlways(),
            memory=memory,
        )
        await enforcer.check('web_search---search', {'query': 'x'})
        assert memory.matches('web_search---search', {'query': 'y'})
        assert not memory.matches('web_search---fetch_page', {'url': 'z'})

    @pytest.mark.asyncio
    async def test_a_caller_supplied_pattern_still_wins(self, tmp_path):
        """A UI that DOES put the suggestion list in front of the user (the TUI)
        keeps deciding the breadth itself — the fallback only fills a gap."""

        class Chooses:
            async def ask(self, tool_name, tool_args, context, suggestions=None):
                return PermissionResponse(
                    action=PermissionAction.ALLOW_ALWAYS,
                    pattern='code_executor---shell_executor',
                )

        memory = PermissionMemory(project_path=tmp_path)
        enforcer = PermissionEnforcer(
            config=_interactive_config(),
            handler=Chooses(),
            memory=memory,
        )
        await enforcer.check('code_executor---shell_executor',
                             {'command': 'ls -la'})
        assert memory.matches('code_executor---shell_executor',
                              {'command': 'rm -rf build'})
