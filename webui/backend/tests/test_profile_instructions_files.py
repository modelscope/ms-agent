"""File-backed personalization: the inputs write real files + one-time
migration of the legacy locations (settings field / sidecar / project field)."""
import json
import os
from pathlib import Path

import pytest

from app.backends.ms_agent import instructions, profile, sidecar
from app.backends.ms_agent.bootstrap import bootstrap
from app.schemas.instruction import InstructionUpsert
from app.schemas.profile import ProfileUpsert


@pytest.fixture()
def fresh_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("MS_AGENT_HOME", str(home))
    from ms_agent.prompting import workspace_files as wf

    wf.reset_cache()
    yield home
    wf.reset_cache()


def test_bootstrap_materializes_empty_prompt_templates(fresh_home):
    from ms_agent.prompting import workspace_files as wf

    bootstrap()

    for name in ("SOUL.md", "AGENTS.md", "PROFILE.md"):
        assert (fresh_home / name).is_file()
    assert wf.strip_for_injection(
        (fresh_home / "AGENTS.md").read_text(encoding="utf-8")) == ""
    assert wf.strip_for_injection(
        (fresh_home / "PROFILE.md").read_text(encoding="utf-8")) == ""


def test_bootstrap_preserves_existing_prompt_files(fresh_home):
    agents = "Always answer in Chinese.\n"
    profile_text = "---\nversion: 1\n---\n\n# About Me\n- Call me: Alice\n"
    (fresh_home / "AGENTS.md").write_text(agents, encoding="utf-8")
    (fresh_home / "PROFILE.md").write_text(profile_text, encoding="utf-8")

    bootstrap()

    assert (fresh_home / "AGENTS.md").read_text(encoding="utf-8") == agents
    assert (fresh_home / "PROFILE.md").read_text(
        encoding="utf-8") == profile_text


def test_bootstrap_respects_deleted_builtin_prompt_file(fresh_home):
    from ms_agent.prompting import workspace_files as wf

    bootstrap()
    (fresh_home / "AGENTS.md").unlink()
    wf.reset_cache()  # simulate the next service process

    bootstrap()

    assert not (fresh_home / "AGENTS.md").exists()


def test_global_instruction_writes_agents_md(fresh_home):
    instructions.upsert_instruction(
        "global", InstructionUpsert(content="Always answer in French."))
    text = (fresh_home / "AGENTS.md").read_text(encoding="utf-8")
    assert "Always answer in French." in text
    assert text.lstrip().startswith("---")  # seeded header preserved
    got = instructions.get_instruction("global")
    assert got.content == "Always answer in French."
    # and the SDK actually injects it
    from ms_agent.prompting import workspace_files as wf

    assert "Always answer in French." in wf.global_instructions_block()


@pytest.mark.parametrize("kind", ["global", "project"])
def test_instruction_conflict_preserves_latest_content(fresh_home, tmp_path, kind):
    from app.backends.errors import Conflict
    from app.backends.ms_agent.common import pm

    scope = "global"
    if kind == "project":
        folder = tmp_path / "instruction-project"
        folder.mkdir()
        project = pm().open_folder(str(folder))
        scope = f"project:{project.id}"
    instructions.upsert_instruction(scope, InstructionUpsert(content="original"))
    baseline = instructions.get_instruction(scope).content
    instructions.upsert_instruction(scope, InstructionUpsert(content="external"))
    with pytest.raises(Conflict):
        instructions.upsert_instruction(scope, InstructionUpsert(
            content="draft", expected_content=baseline))
    assert instructions.get_instruction(scope).content == "external"
    saved = instructions.upsert_instruction(scope, InstructionUpsert(
        content="draft", expected_content="external"))
    assert saved.content == "draft"


@pytest.mark.parametrize("kind", ["global", "project"])
def test_instruction_compare_and_commit_is_one_transaction(fresh_home, tmp_path, monkeypatch, kind):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.backends.errors import Conflict
    from app.backends.ms_agent.common import pm

    scope = "global"
    if kind == "project":
        folder = tmp_path / "instruction-transaction"
        folder.mkdir()
        scope = f"project:{pm().open_folder(str(folder)).id}"
    instructions.upsert_instruction(scope, InstructionUpsert(content="A"))
    name = "_global_read" if kind == "global" else "_project_read"
    original = getattr(instructions, name)
    compared, release, attempted = Event(), Event(), Event()

    def paused(*args):
        value = original(*args)
        if not compared.is_set():
            compared.set()
            assert release.wait(2)
        return value

    def update():
        attempted.set()
        return instructions.upsert_instruction(scope, InstructionUpsert(
            content="C", expected_content="A"))

    monkeypatch.setattr(instructions, name, paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(instructions.upsert_instruction, scope,
                            InstructionUpsert(content="B", expected_content="A"))
        try:
            assert compared.wait(2)
            second = pool.submit(update)
            assert attempted.wait(2)
            assert not second.done()
        finally:
            release.set()
        assert first.result(timeout=2).content == "B"
        with pytest.raises(Conflict):
            second.result(timeout=2)
    assert instructions.get_instruction(scope).content == "B"


@pytest.mark.parametrize("kind", ["global", "project"])
@pytest.mark.parametrize("transport", ["sdk", "http"])
@pytest.mark.parametrize("interrupted", [False, True], ids=["commit", "interrupt"])
def test_instruction_cas_excludes_workspace_write(
        fresh_home, tmp_path, monkeypatch, kind, transport, interrupted):
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event, get_ident

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from ms_agent.project.workspace import Workspace
    from ms_agent.prompting import workspace_files as wf
    from ms_agent.skill.management import usage

    from app.api.instructions import router as instruction_router
    from app.api.workspace import router as workspace_router
    from app.backends.errors import Conflict
    from app.backends.ms_agent.common import pm
    from app.core.envelope import register_exception_handlers

    monkeypatch.setattr(usage, "_admission_directory",
                        lambda: tmp_path / "admission")
    root = fresh_home if kind == "global" else tmp_path / "project"
    root.mkdir(exist_ok=True)
    project = pm().open_folder(str(root))
    scope = "global" if kind == "global" else f"project:{project.id}"
    relative = "AGENTS.md" if kind == "global" else ".ms_agent/AGENTS.md"
    sdk = Workspace(root)
    instructions.upsert_instruction(scope, InstructionUpsert(content="original"))
    path = root / relative
    initial_text = path.read_text(encoding="utf-8")
    external_text = (wf.set_free_region(initial_text, "external\n")
                     if kind == "global" else "external\n")
    draft_text = (wf.set_free_region(initial_text, "draft\n")
                  if kind == "global" else "draft\n")
    read, release, attempted, excluded, committed, aborted = (
        Event() for _ in range(6))
    reader_thread = []
    read_name = "_global_read" if kind == "global" else "_project_read"
    original_read = getattr(instructions, read_name)
    original_lock = usage.file_lock
    commit_owner = wf if kind == "global" else instructions
    commit_name = "write_home_file" if kind == "global" else "atomic_write_text"
    original_commit = getattr(commit_owner, commit_name)

    def paused_read(*args):
        value = original_read(*args)
        if not read.is_set():
            reader_thread.append(get_ident())
            read.set()
            assert release.wait(5)
            if interrupted:
                aborted.set()
                raise InterruptedError("interrupted before CAS commit")
        return value

    def observed_commit(*args, **kwargs):
        result = original_commit(*args, **kwargs)
        committed.set()
        return result

    @contextmanager
    def observed_lock(resource, **kwargs):
        is_writer = (read.is_set() and not attempted.is_set()
                     and get_ident() != reader_thread[0]
                     and Path(resource).parent == usage._admission_directory())
        if is_writer:
            # Probe the actual lock, not just whether a future was submitted.
            try:
                with original_lock(resource, timeout=0):
                    pass
            except TimeoutError:
                excluded.set()
            attempted.set()
        with original_lock(resource, **kwargs):
            if is_writer:
                assert committed.is_set() or aborted.is_set()
            yield

    monkeypatch.setattr(instructions, read_name, paused_read)
    monkeypatch.setattr(commit_owner, commit_name, observed_commit)
    monkeypatch.setattr(usage, "file_lock", observed_lock)
    app = FastAPI()
    app.include_router(instruction_router)
    app.include_router(workspace_router)
    register_exception_handlers(app)
    with TestClient(app) as client:
        def save(content, expected):
            if transport == "sdk":
                return instructions.upsert_instruction(scope, InstructionUpsert(
                    content=content, expected_content=expected))
            return client.put("/api/instructions", params={"scope": scope}, json={
                "content": content, "expected_content": expected,
            })

        def external_write():
            if transport == "sdk":
                return sdk.write_file(relative, external_text)
            # The workspace version check remains enabled. This request waits
            # for CAS and compares against exactly the state CAS will leave.
            expected_text = initial_text if interrupted else draft_text
            response = client.put(
                f"/api/projects/{project.id}/workspace/files/{relative}", json={
                    "content": external_text,
                    "expected_version": hashlib.sha256(
                        expected_text.encode()).hexdigest(),
                })
            assert response.status_code == 200, response.text

        with ThreadPoolExecutor(max_workers=2) as pool:
            saving = pool.submit(save, "draft", "original")
            try:
                assert read.wait(5)
                external = pool.submit(external_write)
                assert attempted.wait(5)
                assert excluded.is_set()
                assert not external.done()
                assert path.read_text(encoding="utf-8") == initial_text
            finally:
                release.set()
            if interrupted:
                with pytest.raises(InterruptedError):
                    saving.result(timeout=5)
                assert not committed.is_set()
            else:
                result = saving.result(timeout=5)
                if transport == "http":
                    assert result.status_code == 200, result.text
                else:
                    assert result.content == "draft"
                assert committed.is_set()
            external.result(timeout=5)

        assert instructions.get_instruction(scope).content == "external"
        assert path.read_text(encoding="utf-8") == external_text
        for stale in ("original", "draft"):
            if transport == "sdk":
                with pytest.raises(Conflict):
                    save("retry", stale)
            else:
                assert save("retry", stale).status_code == 409
            assert path.read_text(encoding="utf-8") == external_text
        result = save("retry", "external")
        if transport == "http":
            assert result.status_code == 200, result.text
        assert instructions.get_instruction(scope).content == "retry"


@pytest.mark.parametrize("kind", ["global", "project"])
def test_instruction_admission_precedes_metadata_and_read_migration(
        fresh_home, tmp_path, monkeypatch, kind):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event

    from ms_agent.skill.management import usage
    from app.backends.ms_agent.common import pm

    scope = "global"
    if kind == "global":
        (fresh_home / "settings.json").write_text(json.dumps({
            "personalization": {"global_instruction": "legacy"},
        }), encoding="utf-8")
    else:
        root = tmp_path / "migration-project"
        root.mkdir()
        project = pm().open_folder(str(root))
        pm().update(project.id, instruction="legacy")
        scope = f"project:{project.id}"
    monkeypatch.setattr(usage, "_admission_directory",
                        lambda: tmp_path / "admission")
    attempted = Event()
    original_lock = usage.file_lock

    @contextmanager
    def observed_lock(resource, **kwargs):
        if Path(resource).parent == usage._admission_directory():
            attempted.set()
        with original_lock(resource, **kwargs):
            yield

    with ThreadPoolExecutor(max_workers=2) as pool:
        with usage.skill_admission():
            monkeypatch.setattr(usage, "file_lock", observed_lock)
            saving = pool.submit(instructions.upsert_instruction, scope,
                                InstructionUpsert(content="draft", expected_content="legacy"))
            assert attempted.wait(5)
            # CAS cannot hold metadata while waiting for admission. Read-side
            # migration and its inner SDK writes cannot wait for admission.
            result = pool.submit(instructions.get_instruction, scope).result(timeout=5)
            assert result.content == "legacy"
        assert saving.result(timeout=5).content == "draft"
    assert instructions.get_instruction(scope).content == "draft"


def test_global_migration_moves_settings_field_once(fresh_home):
    (fresh_home / "settings.json").write_text(json.dumps(
        {"personalization": {"global_instruction": "你的名字是小黑"}},
        ensure_ascii=False), encoding="utf-8")
    got = instructions.get_instruction("global")
    assert got.content == "你的名字是小黑"
    # moved into the file...
    assert "你的名字是小黑" in (fresh_home / "AGENTS.md").read_text("utf-8")
    # ...and cleared from settings.json
    data = json.loads((fresh_home / "settings.json").read_text("utf-8"))
    assert data["personalization"]["global_instruction"] == ""


def test_profile_fields_write_profile_md(fresh_home):
    profile.update_profile(
        ProfileUpsert(agent_calls_user="Alice", description="主要从事 Agent 相关工作"))
    text = (fresh_home / "PROFILE.md").read_text("utf-8")
    assert "- Call me: Alice" in text
    assert "主要从事 Agent 相关工作" in text

    got = profile.get_profile()
    assert got.agent_calls_user == "Alice"
    assert got.description == "主要从事 Agent 相关工作"

    # clearing the name removes the line, description stays
    profile.update_profile(ProfileUpsert(agent_calls_user=""))
    got = profile.get_profile()
    assert got.agent_calls_user == ""
    assert got.description == "主要从事 Agent 相关工作"


def test_profile_sidecar_migration_and_retirement(fresh_home):
    sidecar.put("profile", "agent_calls_user", "老韩")
    got = profile.get_profile()
    assert got.agent_calls_user == "老韩"
    assert "- Call me: 老韩" in (fresh_home / "PROFILE.md").read_text("utf-8")
    # the sidecar key is gone even if it held the boilerplate default
    assert sidecar.get("profile", "agent_calls_user", None) is None


def test_profile_sidecar_default_user_not_migrated(fresh_home):
    sidecar.put("profile", "agent_calls_user", "User")
    got = profile.get_profile()
    assert got.agent_calls_user == ""  # boilerplate dropped, not migrated
    assert sidecar.get("profile", "agent_calls_user", None) is None


def test_project_instruction_writes_private_slot_only(fresh_home, tmp_path):
    """The UI writes <project>/.ms_agent/AGENTS.md and must NEVER touch the
    repo-root AGENTS.md — AI-native repos commit that file for their own
    coding agents."""
    from app.backends.ms_agent.common import pm

    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    root_file = proj_dir / "AGENTS.md"
    root_file.write_text("Team rules, committed to git.\n", encoding="utf-8")
    project = pm().open_folder(str(proj_dir))
    scope = f"project:{project.id}"

    # the box shows the UI-owned slot (empty), not the team file
    assert instructions.get_instruction(scope).content == ""

    instructions.upsert_instruction(
        scope, InstructionUpsert(content="This project uses uv."))
    private = proj_dir / ".ms_agent" / "AGENTS.md"
    assert private.read_text("utf-8").strip() == "This project uses uv."
    assert instructions.get_instruction(scope).content == "This project uses uv."
    # the team file is byte-identical
    assert root_file.read_text("utf-8") == "Team rules, committed to git.\n"

    # and the SDK injects BOTH, root (shared) before private
    from ms_agent.prompting import workspace_files as wf

    block = wf.project_instructions_block(str(proj_dir))
    assert "Team rules" in block and "This project uses uv." in block
    assert block.index("Team rules") < block.index("This project uses uv.")


def test_project_legacy_field_migrates_to_private_slot(fresh_home, tmp_path):
    from app.backends.ms_agent.common import pm

    proj_dir = tmp_path / "proj2"
    proj_dir.mkdir()
    project = pm().open_folder(str(proj_dir))
    pm().update(project.id, instruction="老项目规矩")
    scope = f"project:{project.id}"

    got = instructions.get_instruction(scope)
    assert got.content == "老项目规矩"
    assert (proj_dir / ".ms_agent" / "AGENTS.md").read_text("utf-8").strip() \
        == "老项目规矩"
    assert not (proj_dir / "AGENTS.md").exists()  # root stays user-owned
    assert (pm().get(project.id).instruction or "") == ""
