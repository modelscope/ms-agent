"""The section that tells the agent which directories under its working
directory are the framework's own records."""
from omegaconf import OmegaConf

from ms_agent.agent.llm_agent import LLMAgent


def _agent_for(workspace, session_id='abc123', log_dir=None):
    agent = LLMAgent.__new__(LLMAgent)
    agent.config = OmegaConf.create({'output_dir': str(workspace)})

    class _Runtime:
        pass

    runtime = _Runtime()
    runtime.session_id = session_id
    agent.runtime = runtime

    if log_dir is not None:

        class _Log:
            directory = log_dir

        agent.session_log = _Log()
    return agent


def test_section_is_absent_without_a_session_log(tmp_path):
    """No sessions/ in the workspace and no log to point at: say nothing."""
    workspace = tmp_path / 'plain-project'
    workspace.mkdir()
    assert _agent_for(workspace)._build_workspace_internals_section() == ''


def test_snapshot_note_does_not_promise_reverting_when_disabled(tmp_path):
    workspace = tmp_path / 'managed-project'
    (workspace / 'sessions' / 'abc123').mkdir(parents=True)

    section = _agent_for(workspace)._build_workspace_internals_section()

    assert 'cannot be reverted from `snapshots/`' in section
    assert 'is what makes reverting workspace changes possible' not in section


def test_snapshot_note_mentions_reverting_when_enabled(tmp_path):
    workspace = tmp_path / 'managed-project'
    (workspace / 'sessions' / 'abc123').mkdir(parents=True)
    agent = _agent_for(workspace)
    agent.config = OmegaConf.create({
        'output_dir': str(workspace),
        'enable_snapshots': True,
    })

    section = agent._build_workspace_internals_section()

    assert '`snapshots/` is what makes reverting workspace changes possible.' in section


def test_external_records_are_named_with_their_real_path(tmp_path):
    """A project opened from an existing folder keeps its transcripts in the
    data directory. Without saying where, the model guesses when asked — the
    observed guess was a `conversations/` directory that does not exist.

    The folder here also contains a `sessions/` directory of the USER'S own:
    where the log writes decides which description applies, not what the
    working directory happens to contain."""
    workspace = tmp_path / 'mounted-project'
    (workspace / 'sessions').mkdir(parents=True)  # user's own, not ours
    records = tmp_path / 'data' / 'projects' / 'p1' / 'sessions' / 'abc123'
    records.mkdir(parents=True)

    section = _agent_for(
        workspace, session_id='abc123',
        log_dir=records)._build_workspace_internals_section()

    assert str(records) in section
    assert '.ms_agent/' in section
    assert 'outside the working directory' in section
    assert "the user's own" in section
    assert 'at the root of your working directory' not in section
    # The echo warning is shared: a machine-wide search reaches the records
    # wherever they live.
    assert 'match your own conversation' in section


def test_section_names_the_directories_and_this_session(tmp_path):
    workspace = tmp_path / 'managed-project'
    (workspace / 'sessions' / 'abc123').mkdir(parents=True)
    (workspace / '.ms_agent').mkdir()

    section = _agent_for(workspace)._build_workspace_internals_section()

    assert 'sessions/' in section
    assert '.ms_agent/' in section
    assert 'sessions/abc123/' in section
    # The reason the agent needs this at all: its own prompt is already on
    # disk, so a search for a phrase from the request finds the transcript.
    assert 'match your own conversation' in section


def test_the_named_directory_is_the_one_being_written_to(tmp_path):
    """The agent's tag is not its session directory; sending the model after
    `sessions/Agent-default/` would send it somewhere that does not exist."""
    workspace = tmp_path / 'managed-project'
    real = workspace / 'sessions' / 'de43058dc0b1'
    real.mkdir(parents=True)

    agent = _agent_for(workspace, session_id='Agent-default', log_dir=real)
    section = agent._build_workspace_internals_section()
    assert 'sessions/de43058dc0b1/' in section
    assert 'Agent-default' not in section


def test_it_reaches_the_system_prompt(tmp_path):
    """Guards the wiring, not just the builder."""
    workspace = tmp_path / 'managed-project'
    (workspace / 'sessions' / 'sid').mkdir(parents=True)

    agent = _agent_for(workspace, session_id='sid')
    # ``system`` reads through the config; set it where it actually comes from.
    agent.config = OmegaConf.create({
        'output_dir': str(workspace),
        'tools': {'todo_list': {
            'plan_filename': str(workspace / 'sessions/sid/plan.json'),
            'plan_md_filename': str(workspace / 'sessions/sid/plan.md'),
        }},
        'prompt': {
            'system': 'BASE PROMPT'
        },
    })
    agent._memory_guidance = None
    agent._skill_injector = None
    agent._skill_runtime = None
    agent._personalization_enabled = lambda: False

    content = agent._build_system_content()
    assert content.startswith('BASE PROMPT')
    assert 'sessions/sid/' in content
    assert str(workspace / 'sessions/sid/plan.json') in content
    assert str(workspace / 'sessions/sid/plan.md') in content
    assert 'branched session' not in content

    from ms_agent.session import SessionLog
    agent.session_log = SessionLog(workspace / 'sessions/sid', 'session_sid')
    agent.session_log.set_metadata_field('fork_after_seq', 6)
    assert 'branched session with an independent plan' in agent._build_system_content()


def test_system_prompt_does_not_dump_config_playbook(tmp_path, monkeypatch):
    """86119007: the memory/MCP playbook stays out of the always-on system prompt."""
    home = tmp_path / 'ms_home'
    home.mkdir()
    monkeypatch.setenv('MS_AGENT_HOME', str(home))
    workspace = tmp_path / 'mounted'
    workspace.mkdir()
    records = tmp_path / 'data' / 'projects' / 'p1' / 'sessions' / 'sid'
    records.mkdir(parents=True)

    section = _agent_for(
        workspace, session_id='sid',
        log_dir=records)._build_workspace_internals_section()

    assert '## Configuring memory and MCP' not in section
    assert '/memory on' not in section
    assert '/mcp add' not in section
    assert 'Do not add memory settings to' not in section
    memory_md = str(workspace.resolve() / '.ms_agent' / 'memory' / 'MEMORY.md')
    assert memory_md not in section
