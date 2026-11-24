import asyncio

from omegaconf import OmegaConf

from ms_agent.agent.llm_agent import LLMAgent
from ms_agent.config.decision import profile


def test_agent_registers_only_enabled_tools_and_matching_guidance(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))

    async def run():
        config = OmegaConf.create({
            'llm': {'service': 'openai', 'model': 'fixture', 'api_key': 'fixture',
                    'base_url': 'https://example.invalid/v1', 'use_provider_router': True},
            'output_dir': str(tmp_path / 'workspace'),
            'tools': {'file_system': {'mcp': False},
                      'semantic': {'mcp': False, 'include': ['select_materials']}},
            'execution': {'mode': 'decision'},
            'decision': profile({'provider': 'fixture', 'model': 'judge',
                                 'base_url': 'https://example.invalid/v1',
                                 'policy_version': 'v2'}),
        })
        agent = LLMAgent(config)
        agent.prepare_llm()
        agent.prepare_runtime()
        try:
            await agent.prepare_tools()
            agent._init_session_log()
            await agent._prepare_decision()
            names = [t['tool_name'] for t in await agent.tool_manager.get_tools()]
            assert 'semantic---select_materials' in names
            assert 'semantic---semantic_find' not in names
            assert 'semantic---select_materials' in agent._semantic_guidance
            assert 'semantic---semantic_find' not in agent._semantic_guidance
        finally:
            await agent.cleanup_tools()

    asyncio.run(run())
