# Copyright (c) ModelScope Contributors. All rights reserved.
import pytest
from omegaconf import OmegaConf

from ms_agent.workflow import WorkflowLoader


@pytest.fixture
def build_workflow(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'ms-agent-home'))
    (tmp_path / 'identity.yaml').write_text(
        'type: CodeAgent\nsave_history: false\n', encoding='utf-8')

    def build(tasks):
        config = OmegaConf.create({
            'type': 'DagWorkflow',
            'local_dir': str(tmp_path),
            **{
                name: {'agent_config': 'identity.yaml', **options}
                for name, options in tasks.items()
            },
        })
        return WorkflowLoader.build(config=config)

    return build


@pytest.mark.parametrize('draft_next', [['publish', 'review'], ['publish']],
                         ids=['reachable-cycle', 'disconnected-cycle'])
def test_rejects_cycles_when_a_root_exists(build_workflow, draft_next):
    with pytest.raises(ValueError, match='cycle'):
        build_workflow({
            'draft': {'next': draft_next},
            'review': {'next': 'edit'},
            'edit': {'next': 'review'},
            'publish': {},
        })


@pytest.mark.parametrize('has_root, error', [(True, 'cycle'),
                                             (False, 'No root task found')])
def test_self_loop_error_depends_on_root(build_workflow, has_root, error):
    tasks = {'review': {'next': 'review'}}
    if has_root:
        tasks['draft'] = {'next': 'review'}

    with pytest.raises(ValueError, match=error):
        build_workflow(tasks)


@pytest.mark.asyncio
async def test_acyclic_workflow_returns_terminal_output(build_workflow):
    workflow = build_workflow({'draft': {'next': 'publish'}, 'publish': {}})

    assert await workflow.run('draft content') == {'publish': 'draft content'}


@pytest.mark.asyncio
async def test_diamond_joins_both_branches(build_workflow):
    workflow = build_workflow({
        'draft': {'next': ['review', 'edit']},
        'review': {'next': 'publish'},
        'edit': {'next': 'publish'},
        'publish': {},
    })

    assert await workflow.run('draft') == {'publish': ['draft', 'draft']}
