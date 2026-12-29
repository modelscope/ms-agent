# MS-Agent development

MS-Agent is a Python framework for agents, tools and workflows, with CLI, TUI
and WebUI interfaces.

## Git workflow

- Never push directly to `upstream/main` (`modelscope/ms-agent`'s `main` branch).
  This includes normal pushes, force pushes, ref-update APIs and emergency
  reverts, regardless of remote aliases or available bypass permissions.
- All changes to upstream `main`, including reverts, must go through a pull
  request and satisfy the repository's required reviews and checks. Never bypass
  these rules to complete a task.
- Before every push, verify the current branch, destination repository and
  destination branch. Push to the intended feature or PR branch. A request to
  "push the current branch" never authorizes a direct push to upstream `main`.
- Never make task changes on `main`; use the intended PR or feature branch
  in an appropriate worktree.
- Keep the current worktree on its task branch. Do not switch it to `main` or
  another branch without an explicit request; use another idle local worktree
  when a different checkout is needed.

## Architecture

- `ms_agent/agent/`, `llm/`, `workflow/`: execution loops, model adapters and
  multi-step orchestration.
- `ms_agent/config/`: configuration loading, provider settings, skills and MCP
  configuration. Extend these APIs when adding configuration options.
- `ms_agent/project/`, `session/`: project workspaces, session persistence and
  context assembly. Use these services rather than writing a second storage
  implementation in an interface layer.
- `ms_agent/tools/`, `skill/`, `mcp/`: tool execution, skill discovery and MCP
  connections. Keep discovery, configuration and runtime lifecycle separate.
- `ms_agent/ui/`: shared interaction events and input contracts; `cli/`, `tui/`
  and `webui/backend/` adapt them to their interfaces.
- `ms_agent/agent_hub/`: facade re-exporting poly-core's `poly_core.agenthub`
  (agent configuration and memory conversion between frameworks).
- `webui/`: FastAPI API and React Router frontend. See `webui/AGENTS.md` for UI
  conventions and request/stream handling.
- `projects/`, `examples/`, `tests/`, `docs/`: applications, examples, tests and
  bilingual documentation.
- `.dev_scripts/webui/`: package preparation and release validation; `setup.py`
  loads the build helper from this directory.

## Implementation guidelines

Keep model and tool execution in the SDK. Interface adapters should translate
requests, events and errors without duplicating agent execution or persistence.
When changing event payloads, check consumers in `ms_agent/ui/`, `ms_agent/tui/`
and `webui/backend/app/backends/ms_agent/` as well as frontend event types.

Async execution must handle cancellation and close the resources it owns,
including tasks, subprocesses, connections and file watchers. Cover normal
completion and interrupted execution when changing resource lifecycles.

Declare dependencies in the appropriate `requirements/` extra. WebUI dependencies
must also agree with `webui/backend/pyproject.toml` and its lockfile. Keep optional
integrations out of imports needed by unrelated SDK features.

Follow `setup.cfg` for SDK Python formatting and the existing conventions within
WebUI modules. Development skills are available in `.agents/skills/`.

Keep English and Chinese user documentation aligned when changing commands,
options or configuration.

## Unit tests

- Check existing coverage before adding tests. Extend the nearest suite and
  reuse its fixtures. For behavior-preserving refactors, run the existing tests.
- Each new case must catch a distinct, realistic regression. For bug fixes,
  verify that the test fails before the fix and passes afterward when practical.
- Assert observable behavior. Avoid coupling tests to private helpers or call
  order. Never test only that a mock returns the value you configured.
- Parameterize equivalent cases. Add a new test file only when no existing
  suite fits. Keep one-off diagnostic scripts out of the repository.
- Add platform-specific cases for a documented requirement or a reproduced
  failure. Report which platforms you ran on and which checks were skipped.
  Simulated paths do not establish native filesystem behavior.
- Consolidate duplicate coverage as you work. When removing a feature, remove
  its obsolete tests, fixtures and helpers in the same change.
- Review the test diff before submitting. For routine production changes, aim
  for about half as many new test lines as new production lines. Above 1:1,
  simplify the tests or explain which risks justify the extra coverage.
  Never sacrifice readability or coverage to meet a ratio. Test counts are
  not a quality metric.

WebUI test commands are in `webui/README.md`. Check installed-package behavior
with `.dev_scripts/webui/check_webui_install.py`.
