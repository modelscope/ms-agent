# Copyright (c) ModelScope Contributors. All rights reserved.
"""Tests for the Skill module.

Covers:
  - SkillSource / parse_skill_source
  - SkillCatalog (load, filter, cache, hot-reload)
  - SkillPromptInjector
  - SkillToolSet (skills_list, skill_view, skill_manage)
  - LLMAgent integration (prepare_skills, create_messages)
  - SkillLoader
  - SkillSchema parsing / validation
  - End-to-end pipeline

Fixture skills: examples/skills/claude_skills (docx, pdf)
"""
import asyncio
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from omegaconf import DictConfig, OmegaConf

CLAUDE_SKILLS_DIR = (
    Path(__file__).resolve().parent.parent.parent
    / "examples" / "skills" / "claude_skills"
)


def _make_skill_dir(base: Path, skill_id: str, name: str, desc: str,
                    *, always: bool = False, tags=None,
                    requires=None, extra_body: str = "") -> Path:
    """Create a minimal skill directory with SKILL.md."""
    d = base / skill_id
    d.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"name: {name}",
        f'description: "{desc}"',
    ]
    if always:
        lines.append("always: true")
    if tags:
        lines.append(f"tags: {tags}")
    if requires:
        lines.append("requires:")
        if "tools" in requires:
            lines.append(f"  tools: {requires['tools']}")
        if "env" in requires:
            lines.append(f"  env: {requires['env']}")
    lines.append("---")
    lines.append("")
    lines.append(f"# {name}")
    lines.append("")
    lines.append(f"Instructions for {name}.")
    if extra_body:
        lines.append(extra_body)
    (d / "SKILL.md").write_text("\n".join(lines), encoding="utf-8")
    return d


# ============================================================
# 1. SkillSource / parse_skill_source
# ============================================================

class TestSkillSource(unittest.TestCase):

    def test_local_absolute_path(self):
        from ms_agent.skill.sources import parse_skill_source
        src = parse_skill_source(str(CLAUDE_SKILLS_DIR))
        self.assertEqual(src.type.value, "local")
        self.assertEqual(src.path, str(CLAUDE_SKILLS_DIR))

    def test_local_relative_dot_path(self):
        from ms_agent.skill.sources import parse_skill_source
        src = parse_skill_source("./skills")
        self.assertEqual(src.type.value, "local")
        self.assertTrue(os.path.isabs(src.path))

    def test_local_relative_dotdot_path(self):
        from ms_agent.skill.sources import parse_skill_source
        src = parse_skill_source("../some/path")
        self.assertEqual(src.type.value, "local")
        self.assertTrue(os.path.isabs(src.path))

    def test_local_tilde_path(self):
        from ms_agent.skill.sources import parse_skill_source
        src = parse_skill_source("~/my_skills")
        self.assertEqual(src.type.value, "local")
        self.assertNotIn("~", src.path)

    def test_modelscope_uri(self):
        from ms_agent.skill.sources import parse_skill_source
        src = parse_skill_source("modelscope://owner/repo@v1.0#subdir")
        self.assertEqual(src.type.value, "modelscope")
        self.assertEqual(src.repo_id, "owner/repo")
        self.assertEqual(src.revision, "v1.0")
        self.assertEqual(src.subdir, "subdir")

    def test_modelscope_skill_url(self):
        from ms_agent.skill.sources import parse_skill_source
        src = parse_skill_source(
            "https://modelscope.cn/skills/BaiduDrive/baidu-drive")
        self.assertEqual(src.type.value, "modelscope")
        self.assertEqual(src.repo_id, "BaiduDrive/baidu-drive")

    def test_modelscope_skill_url_with_files_suffix(self):
        from ms_agent.skill.sources import parse_skill_source
        src = parse_skill_source(
            "https://www.modelscope.cn/skills/BaiduDrive/baidu-drive/files")
        self.assertEqual(src.type.value, "modelscope")
        self.assertEqual(src.repo_id, "BaiduDrive/baidu-drive")

    def test_modelscope_skill_url_drops_query_and_fragment(self):
        from ms_agent.skill.sources import parse_skill_source
        cases = [
            "https://modelscope.cn/skills/BaiduDrive/baidu-drive?",
            "https://modelscope.cn/skills/BaiduDrive/baidu-drive?utm_source=share",
            "https://www.modelscope.cn/skills/BaiduDrive/baidu-drive/files?tab=files",
            "https://modelscope.cn/skills/BaiduDrive/baidu-drive#readme",
            "https://www.modelscope.cn/skills/BaiduDrive/baidu-drive/files#skills",
            "https://modelscope.ai/skills/BaiduDrive/baidu-drive?tab=readme#top",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                src = parse_skill_source(raw)
                self.assertEqual(src.type.value, "modelscope")
                self.assertEqual(src.repo_id, "BaiduDrive/baidu-drive")
                self.assertIsNone(src.revision)
                self.assertIsNone(src.subdir)

    def test_modelscope_skill_url_rejects_invalid_owner_or_repo(self):
        from ms_agent.skill.sources import parse_skill_source
        for raw in (
                "https://modelscope.cn/skills//baidu-drive",
                "https://modelscope.cn/skills/BaiduDrive/?q=1",
        ):
            with self.subTest(raw=raw):
                src = parse_skill_source(raw)
                self.assertEqual(src.type.value, "git")
                self.assertEqual(src.url, raw)

    def test_at_prefix_shorthand(self):
        from ms_agent.skill.sources import parse_skill_source
        src = parse_skill_source("@MiniMax-AI/minimax-pdf")
        self.assertEqual(src.type.value, "modelscope")
        self.assertEqual(src.repo_id, "MiniMax-AI/minimax-pdf")

    def test_modelscope_skill_url_with_empty_segment_falls_back_to_git(self):
        from ms_agent.skill.sources import parse_skill_source
        for raw in (
                "https://modelscope.cn/skills//owner/repo",
                "https://modelscope.cn/skills//owner/repo/files",
                "https://www.modelscope.cn/skills//owner/repo/files?tab=files",
                "https://modelscope.cn/skills/owner//files",
                "https://modelscope.ai/skills/owner//files#readme",
                "http://modelscope.cn/skills//",
        ):
            with self.subTest(raw=raw):
                src = parse_skill_source(raw)
                self.assertEqual(src.type.value, "git")
                self.assertIsNone(src.repo_id)
                self.assertEqual(src.url, raw)

    def test_git_url(self):
        from ms_agent.skill.sources import parse_skill_source
        src = parse_skill_source("https://github.com/user/repo.git")
        self.assertEqual(src.type.value, "git")
        self.assertEqual(src.url, "https://github.com/user/repo.git")

    def test_owner_repo_pattern(self):
        from ms_agent.skill.sources import parse_skill_source
        src = parse_skill_source("ms-agent/research_skills")
        self.assertEqual(src.type.value, "modelscope")
        self.assertEqual(src.repo_id, "ms-agent/research_skills")

    def test_nonexistent_abs_path_becomes_local(self):
        from ms_agent.skill.sources import parse_skill_source
        src = parse_skill_source("/nonexistent/path/to/skills")
        self.assertEqual(src.type.value, "local")
        self.assertEqual(src.path, "/nonexistent/path/to/skills")


# ============================================================
# 1b. Catalog download paths (ModelScope SDK / HTTP fallback / Git)
# ============================================================

class TestCatalogDownloadModelScopeSDK(unittest.TestCase):
    """_load_from_modelscope via the real SDK HubApi.download_skill."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sdk_download_produces_skill(self):
        """HubApi.download_skill → directory with SKILL.md → SkillLoader OK."""
        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.sources import SkillSource, SkillSourceType
        import ms_agent.skill.catalog as cat_mod
        orig = cat_mod.USER_SKILLS_DIR
        cat_mod.USER_SKILLS_DIR = self.tmp
        try:
            # A previous SDK may have extracted a Skill at the cache root.
            existing = self.tmp / 'installed' / 'SKILL.md'
            existing.parent.mkdir()
            existing.write_text('---\nname: existing\ndescription: Local\n---\nKeep')
            cat = SkillCatalog()
            cat.load_from_sources([
                SkillSource(type=SkillSourceType.MODELSCOPE,
                            repo_id="BaiduDrive/baidu-drive"),
            ])
            skills = cat.get_enabled_skills()
            self.assertEqual(len(skills), 1)
            skill = list(skills.values())[0]
            self.assertEqual(skill.name, "baidu-drive")
            self.assertTrue(len(skill.scripts) > 0)
            self.assertTrue(existing.read_text().endswith('Keep'))
            self.assertEqual(list(existing.parent.iterdir()), [existing])
        finally:
            cat_mod.USER_SKILLS_DIR = orig


class TestCatalogDownloadHTTPFallback(unittest.TestCase):
    """_download_skill_zip (pure-HTTP, no SDK dependency)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_http_fallback_downloads_and_extracts(self):
        from ms_agent.skill.catalog import _download_skill_zip
        path = _download_skill_zip("BaiduDrive/baidu-drive", str(self.tmp))
        self.assertEqual(os.path.basename(path), "baidu-drive")
        self.assertTrue(os.path.exists(os.path.join(path, "SKILL.md")))

    def test_http_fallback_naming_matches_sdk(self):
        """Fallback and SDK produce the same directory basename."""
        from ms_agent.skill.catalog import _download_skill_zip
        path = _download_skill_zip("BaiduDrive/baidu-drive", str(self.tmp))
        self.assertEqual(os.path.basename(path), "baidu-drive")

    def test_http_fallback_used_when_sdk_missing(self):
        """When HubApi import fails, we fall through to HTTP fallback."""
        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.sources import SkillSource, SkillSourceType
        import ms_agent.skill.catalog as cat_mod
        orig = cat_mod.USER_SKILLS_DIR
        cat_mod.USER_SKILLS_DIR = self.tmp

        real_import = __builtins__.__import__ if hasattr(
            __builtins__, '__import__') else __import__

        def mock_import(name, *args, **kwargs):
            if name == "modelscope.hub.api":
                raise ImportError("mocked SDK unavailable")
            return real_import(name, *args, **kwargs)

        try:
            cat = SkillCatalog()
            with patch("builtins.__import__", side_effect=mock_import):
                cat.load_from_sources([
                    SkillSource(type=SkillSourceType.MODELSCOPE,
                                repo_id="BaiduDrive/baidu-drive"),
                ])
            skills = cat.get_enabled_skills()
            self.assertEqual(len(skills), 1)
        finally:
            cat_mod.USER_SKILLS_DIR = orig

    def test_http_fallback_invalid_skill_id_raises(self):
        from ms_agent.skill.catalog import _download_skill_zip
        with self.assertRaises(Exception):
            _download_skill_zip("nonexistent/fake-skill-xyz",
                                str(self.tmp))


class TestCatalogDownloadGit(unittest.TestCase):
    """_load_from_git via real git clone."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.skill_dir = self.tmp / "repo"
        self.skill_dir.mkdir()
        _make_skill_dir(self.skill_dir, "test-skill", "TestSkill",
                        "A test skill")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_git_clone_loads_skills(self):
        """Mock git clone by providing a local path that mimics the flow."""
        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.sources import SkillSource, SkillSourceType

        cat = SkillCatalog()
        cat.load_from_sources([
            SkillSource(type=SkillSourceType.LOCAL_DIR,
                        path=str(self.skill_dir)),
        ])
        skills = cat.get_enabled_skills()
        self.assertIn("test-skill", skills)

    @patch("subprocess.run")
    def test_git_clone_invocation(self, mock_run):
        """Verify the git clone command is correctly constructed."""
        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.sources import SkillSource, SkillSourceType

        mock_run.return_value = MagicMock(returncode=0)

        skill_in_dest = None

        def side_effect(cmd, **kwargs):
            dest_path = cmd[-1]
            _make_skill_dir(Path(dest_path), "cloned", "Cloned",
                            "A cloned skill")
            return MagicMock(returncode=0)

        mock_run.side_effect = side_effect

        cat = SkillCatalog()
        cat.load_from_sources([
            SkillSource(type=SkillSourceType.GIT,
                        url="https://github.com/user/skills-repo.git",
                        revision="main"),
        ])

        call_args = mock_run.call_args[0][0]
        self.assertIn("git", call_args)
        self.assertIn("clone", call_args)
        self.assertIn("--depth", call_args)
        self.assertIn("--branch", call_args)
        self.assertIn("main", call_args)
        self.assertIn("https://github.com/user/skills-repo.git", call_args)

    @patch("subprocess.run")
    def test_git_clone_with_subdir(self, mock_run):
        """Git source with subdir only loads from subdirectory."""

        def side_effect(cmd, **kwargs):
            dest_path = Path(cmd[-1])
            sub = dest_path / "sub"
            _make_skill_dir(sub, "nested", "Nested", "Nested skill")
            _make_skill_dir(dest_path, "root-skill", "Root", "Root skill")
            return MagicMock(returncode=0)

        mock_run.side_effect = side_effect

        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.sources import SkillSource, SkillSourceType

        cat = SkillCatalog()
        cat.load_from_sources([
            SkillSource(type=SkillSourceType.GIT,
                        url="https://github.com/user/repo.git",
                        subdir="sub"),
        ])
        skills = cat.get_enabled_skills()
        self.assertIn("nested", skills)
        self.assertNotIn("root-skill", skills)


# ============================================================
# 2. SkillCatalog
# ============================================================

class TestSkillCatalog(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        _make_skill_dir(self.tmp, "alpha", "Alpha", "Skill alpha",
                        tags="[demo]")
        _make_skill_dir(self.tmp, "beta", "Beta", "Skill beta",
                        always=True, tags="[demo, test]")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_catalog(self, path=None):
        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.sources import SkillSource, SkillSourceType
        catalog = SkillCatalog()
        catalog.load_from_sources([
            SkillSource(type=SkillSourceType.LOCAL_DIR,
                        path=str(path or self.tmp))
        ])
        return catalog

    def test_load_local_skills(self):
        catalog = self._make_catalog()
        skills = catalog.get_enabled_skills()
        self.assertIn("alpha", skills)
        self.assertIn("beta", skills)
        self.assertEqual(skills["alpha"].name, "Alpha")

    def test_load_claude_skills(self):
        catalog = self._make_catalog(CLAUDE_SKILLS_DIR)
        skills = catalog.get_enabled_skills()
        self.assertIn("docx", skills)
        self.assertIn("pdf", skills)
        self.assertEqual(skills["docx"].name, "docx")

    def test_always_skills(self):
        catalog = self._make_catalog()
        always = catalog.get_always_skills()
        self.assertIn("beta", always)
        self.assertNotIn("alpha", always)

    def test_disable_skill(self):
        catalog = self._make_catalog()
        catalog.disable_skill("alpha")
        skills = catalog.get_enabled_skills()
        self.assertNotIn("alpha", skills)
        self.assertIn("beta", skills)

    def test_enable_after_disable(self):
        catalog = self._make_catalog()
        catalog.disable_skill("alpha")
        catalog.enable_skill("alpha")
        self.assertIn("alpha", catalog.get_enabled_skills())

    def test_whitelist_filters(self):
        catalog = self._make_catalog()
        catalog._whitelist = {"alpha"}
        skills = catalog.get_enabled_skills()
        self.assertIn("alpha", skills)
        self.assertNotIn("beta", skills)

    def test_whitelist_empty_disables_all(self):
        catalog = self._make_catalog()
        catalog._whitelist = set()
        self.assertEqual(len(catalog.get_enabled_skills()), 0)

    def test_whitelist_none_allows_all(self):
        catalog = self._make_catalog()
        catalog._whitelist = None
        self.assertEqual(len(catalog.get_enabled_skills()), 2)

    def test_get_skill_by_id(self):
        catalog = self._make_catalog()
        skill = catalog.get_skill("alpha")
        self.assertIsNotNone(skill)
        self.assertEqual(skill.name, "Alpha")

    def test_get_nonexistent_skill(self):
        catalog = self._make_catalog()
        self.assertIsNone(catalog.get_skill("nonexistent"))

    def test_remove_skill(self):
        catalog = self._make_catalog()
        self.assertTrue(catalog.remove_skill("alpha"))
        self.assertIsNone(catalog.get_skill("alpha"))

    def test_remove_nonexistent(self):
        catalog = self._make_catalog()
        self.assertFalse(catalog.remove_skill("nonexistent"))

    def test_add_skill_dynamically(self):
        _make_skill_dir(self.tmp, "gamma", "Gamma", "Skill gamma")
        catalog = self._make_catalog()
        catalog.remove_skill("gamma")
        self.assertIsNone(catalog.get_skill("gamma"))
        skill = catalog.add_skill(str(self.tmp / "gamma"))
        self.assertIsNotNone(skill)
        self.assertEqual(skill.name, "Gamma")

    def test_summary_cache(self):
        catalog = self._make_catalog()
        s1 = catalog.get_skills_summary()
        self.assertIn("Alpha", s1)
        self.assertIn("Beta", s1)
        s2 = catalog.get_skills_summary()
        self.assertIs(s1, s2)

    def test_summary_invalidated_on_change(self):
        catalog = self._make_catalog()
        s1 = catalog.get_skills_summary()
        catalog.disable_skill("alpha")
        s2 = catalog.get_skills_summary()
        self.assertNotEqual(s1, s2)
        self.assertNotIn("Alpha", s2)

    def test_later_source_overrides_earlier(self):
        tmp2 = Path(tempfile.mkdtemp())
        try:
            _make_skill_dir(tmp2, "alpha", "Alpha Override",
                            "Overridden description")
            from ms_agent.skill.catalog import SkillCatalog
            from ms_agent.skill.sources import SkillSource, SkillSourceType
            catalog = SkillCatalog()
            catalog.load_from_sources([
                SkillSource(type=SkillSourceType.LOCAL_DIR,
                            path=str(self.tmp)),
                SkillSource(type=SkillSourceType.LOCAL_DIR,
                            path=str(tmp2)),
            ])
            self.assertEqual(
                catalog.get_skill("alpha").name, "Alpha Override")
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)

    def test_reload(self):
        catalog = self._make_catalog()
        (self.tmp / "alpha" / "SKILL.md").write_text(
            '---\nname: Alpha\ndescription: "Updated"\n---\n# Alpha\n',
            encoding="utf-8")
        catalog.reload()
        self.assertEqual(catalog.get_skill("alpha").description, "Updated")

    def test_load_from_config_path_string(self):
        from ms_agent.skill.catalog import SkillCatalog
        cfg = OmegaConf.create({"path": str(self.tmp)})
        catalog = SkillCatalog(config=cfg)
        catalog.load_from_config(cfg)
        self.assertIn("alpha", catalog.get_enabled_skills())

    def test_load_from_config_path_list(self):
        from ms_agent.skill.catalog import SkillCatalog
        cfg = OmegaConf.create({"path": [str(self.tmp)]})
        catalog = SkillCatalog(config=cfg)
        catalog.load_from_config(cfg)
        self.assertIn("alpha", catalog.get_enabled_skills())

    def test_load_from_config_with_disabled(self):
        from ms_agent.skill.catalog import SkillCatalog
        cfg = OmegaConf.create({
            "path": [str(self.tmp)],
            "disabled": ["alpha"],
        })
        catalog = SkillCatalog(config=cfg)
        catalog.load_from_config(cfg)
        self.assertNotIn("alpha", catalog.get_enabled_skills())
        self.assertIn("beta", catalog.get_enabled_skills())


# ============================================================
# 3. SkillPromptInjector
# ============================================================

class TestSkillPromptInjector(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        _make_skill_dir(self.tmp, "always-skill", "AlwaysSkill",
                        "Always active", always=True)
        _make_skill_dir(self.tmp, "normal-skill", "NormalSkill",
                        "Normal skill")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_injector(self):
        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.prompt_injector import SkillPromptInjector
        from ms_agent.skill.sources import SkillSource, SkillSourceType
        catalog = SkillCatalog()
        catalog.load_from_sources([
            SkillSource(type=SkillSourceType.LOCAL_DIR,
                        path=str(self.tmp))
        ])
        return SkillPromptInjector(catalog)

    def test_build_with_always_and_normal(self):
        inj = self._make_injector()
        section = inj.build_skill_prompt_section()
        self.assertIn("Active Skills", section)
        self.assertIn("AlwaysSkill", section)
        self.assertIn("Available Skills", section)
        self.assertIn("NormalSkill", section)

    def test_always_skill_body_injected(self):
        inj = self._make_injector()
        section = inj.build_skill_prompt_section()
        self.assertIn("Instructions for AlwaysSkill", section)

    def test_frontmatter_stripped_from_always(self):
        inj = self._make_injector()
        section = inj.build_skill_prompt_section()
        self.assertNotIn("always: true", section)

    def test_empty_catalog_returns_empty(self):
        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.prompt_injector import SkillPromptInjector
        catalog = SkillCatalog()
        inj = SkillPromptInjector(catalog)
        self.assertEqual(inj.build_skill_prompt_section(), "")

    def test_strip_frontmatter_static(self):
        from ms_agent.skill.prompt_injector import SkillPromptInjector
        content = "---\nname: Test\n---\n\nBody text."
        result = SkillPromptInjector._strip_frontmatter(content)
        self.assertEqual(result, "Body text.")
        self.assertNotIn("---", result)

    def test_no_always_skills_omits_active_section(self):
        """When no skills are marked always, only the Available section appears."""
        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.prompt_injector import SkillPromptInjector
        from ms_agent.skill.sources import SkillSource, SkillSourceType
        catalog = SkillCatalog()
        catalog.load_from_sources([
            SkillSource(type=SkillSourceType.LOCAL_DIR,
                        path=str(CLAUDE_SKILLS_DIR))
        ])
        inj = SkillPromptInjector(catalog)
        section = inj.build_skill_prompt_section()
        self.assertNotIn("Active Skills", section)
        self.assertIn("Available Skills", section)
        self.assertIn("docx", section)
        self.assertIn("pdf", section)


# ============================================================
# 4. SkillToolSet
# ============================================================

class TestSkillToolSet(unittest.TestCase):

    def setUp(self):
        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.skill_tools import SkillToolSet
        from ms_agent.skill.sources import SkillSource, SkillSourceType

        self.tmp = Path(tempfile.mkdtemp())
        _make_skill_dir(self.tmp, "demo", "Demo Skill", "A demo skill",
                        tags="[demo, test]",
                        requires={"tools": "[web_search]",
                                  "env": "[NONEXISTENT_VAR]"})
        scripts_dir = self.tmp / "demo" / "scripts"
        scripts_dir.mkdir(exist_ok=True)
        (scripts_dir / "helper.py").write_text(
            "print('hello')", encoding="utf-8")

        self.catalog = SkillCatalog()
        self.catalog.load_from_sources([
            SkillSource(type=SkillSourceType.LOCAL_DIR,
                        path=str(self.tmp))
        ])

        config = DictConfig({})
        self.toolset = SkillToolSet(config, self.catalog, enable_manage=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_get_tools_includes_all(self):
        tools = asyncio.run(
            self.toolset._get_tools_inner())
        names = [t["tool_name"] for t in tools["skills"]]
        self.assertIn("skills_list", names)
        self.assertIn("skill_view", names)
        self.assertIn("skill_manage", names)

    def test_get_tools_without_manage(self):
        from ms_agent.skill.skill_tools import SkillToolSet
        ts = SkillToolSet(DictConfig({}), self.catalog, enable_manage=False)
        tools = asyncio.run(
            ts._get_tools_inner())
        names = [t["tool_name"] for t in tools["skills"]]
        self.assertNotIn("skill_manage", names)

    def test_skills_list(self):
        result = self.toolset._handle_skills_list({})
        data = json.loads(result)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["skills"][0]["skill_id"], "demo")
        self.assertEqual(data["skills"][0]["name"], "Demo Skill")

    def test_skills_list_with_tag_filter(self):
        result = self.toolset._handle_skills_list({"tag": "demo"})
        data = json.loads(result)
        self.assertEqual(data["total"], 1)

    def test_skills_list_with_nonexistent_tag(self):
        result = self.toolset._handle_skills_list(
            {"tag": "nonexistent"})
        self.assertEqual(result, "No skills available.")

    def test_skill_view_main_content(self):
        result = self.toolset._handle_skill_view({"skill_id": "demo"})
        data = json.loads(result)
        self.assertEqual(data["skill_id"], "demo")
        self.assertIn("Demo Skill", data["content"])
        self.assertIn("scripts", data["linked_files"])

    def test_skill_view_nonexistent(self):
        result = self.toolset._handle_skill_view(
            {"skill_id": "nonexistent"})
        data = json.loads(result)
        self.assertIn("error", data)

    def test_skill_view_file(self):
        result = self.toolset._handle_skill_view({
            "skill_id": "demo",
            "file_path": "scripts/helper.py",
        })
        data = json.loads(result)
        self.assertIn("print('hello')", data["content"])

    def test_skill_view_path_traversal_blocked(self):
        result = self.toolset._handle_skill_view({
            "skill_id": "demo",
            "file_path": "../../etc/passwd",
        })
        data = json.loads(result)
        self.assertIn("error", data)

    def test_skill_view_missing_file(self):
        result = self.toolset._handle_skill_view({
            "skill_id": "demo",
            "file_path": "scripts/nonexistent.py",
        })
        data = json.loads(result)
        self.assertIn("error", data)

    def test_skill_view_requirements_check(self):
        result = self.toolset._handle_skill_view({"skill_id": "demo"})
        data = json.loads(result)
        self.assertIn("requirements_status", data)
        status = data["requirements_status"]
        self.assertIn("NONEXISTENT_VAR", status["missing_env_vars"])

    def test_skill_manage_create_and_delete(self):
        content = (
            '---\nname: New Skill\ndescription: "A new skill"\n---\n'
            '# New Skill\n\nInstructions.')
        with patch.object(self.toolset, '_get_managed_skills_dir',
                          return_value=self.tmp / "_custom"):
            result = self.toolset._handle_skill_manage({
                "action": "create",
                "skill_id": "new-skill",
                "content": content,
            })
            data = json.loads(result)
            self.assertTrue(data.get("success"))

            self.assertIsNotNone(self.catalog.get_skill("new-skill"))

            result = self.toolset._handle_skill_manage({
                "action": "delete",
                "skill_id": "new-skill",
            })
            data = json.loads(result)
            self.assertTrue(data.get("success"))
            self.assertIsNone(self.catalog.get_skill("new-skill"))

    def test_skill_manage_create_duplicate(self):
        content = (
            '---\nname: Demo Dup\ndescription: "dup"\n---\n# Dup\n')
        with patch.object(self.toolset, '_get_managed_skills_dir',
                          return_value=self.tmp):
            result = self.toolset._handle_skill_manage({
                "action": "create",
                "skill_id": "demo",
                "content": content,
            })
            data = json.loads(result)
            self.assertIn("error", data)

    def test_skill_manage_create_invalid_frontmatter(self):
        with patch.object(self.toolset, '_get_managed_skills_dir',
                          return_value=self.tmp / "_custom2"):
            result = self.toolset._handle_skill_manage({
                "action": "create",
                "skill_id": "bad-skill",
                "content": "No frontmatter here.",
            })
            data = json.loads(result)
            self.assertIn("error", data)

    def test_skill_manage_edit(self):
        new_content = (
            '---\nname: Demo Skill\ndescription: "Updated desc"\n---\n'
            '# Demo Skill Updated\n')
        result = self.toolset._handle_skill_manage({
            "action": "edit",
            "skill_id": "demo",
            "content": new_content,
        })
        data = json.loads(result)
        self.assertTrue(data.get("success"))
        self.assertEqual(
            self.catalog.get_skill("demo").description, "Updated desc")

    def test_call_tool_dispatch(self):
        result = asyncio.run(
            self.toolset.call_tool(
                "skills", tool_name="skills_list", tool_args={}))
        self.assertIn("demo", result)

    def test_skill_view_claude_skills(self):
        """Verify skill_view works with real claude_skills fixtures."""
        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.skill_tools import SkillToolSet
        from ms_agent.skill.sources import SkillSource, SkillSourceType

        catalog = SkillCatalog()
        catalog.load_from_sources([
            SkillSource(type=SkillSourceType.LOCAL_DIR,
                        path=str(CLAUDE_SKILLS_DIR))
        ])
        ts = SkillToolSet(DictConfig({}), catalog, enable_manage=False)

        result = ts._handle_skill_view({"skill_id": "pdf"})
        data = json.loads(result)
        self.assertEqual(data["name"], "pdf")
        self.assertIn("PDF Processing Guide", data["content"])
        self.assertIn("scripts", data["linked_files"])

        result = ts._handle_skill_view({"skill_id": "docx"})
        data = json.loads(result)
        self.assertEqual(data["name"], "docx")
        self.assertIn("DOCX creation", data["content"])


# ============================================================
# 5. SkillLoader
# ============================================================

class TestSkillLoader(unittest.TestCase):

    def test_load_claude_skills(self):
        from ms_agent.skill.loader import SkillLoader
        loader = SkillLoader()
        skills = loader.load_skills(str(CLAUDE_SKILLS_DIR))
        ids = [s.skill_id for s in skills.values()]
        self.assertIn("docx", ids)
        self.assertIn("pdf", ids)

    def test_reload_skill(self):
        from ms_agent.skill.loader import SkillLoader
        loader = SkillLoader()
        loader.load_skills(str(CLAUDE_SKILLS_DIR))
        reloaded = loader.reload_skill(str(CLAUDE_SKILLS_DIR / "pdf"))
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.name, "pdf")

    def test_skill_has_scripts(self):
        from ms_agent.skill.loader import SkillLoader
        loader = SkillLoader()
        skills = loader.load_skills(str(CLAUDE_SKILLS_DIR))
        pdf_skill = skills.get("pdf") or skills.get("pdf@latest")
        self.assertIsNotNone(pdf_skill)
        script_names = [s.name for s in pdf_skill.scripts]
        self.assertTrue(
            len(script_names) > 0,
            "pdf skill should have scripts")

    def test_skill_has_references(self):
        from ms_agent.skill.loader import SkillLoader
        loader = SkillLoader()
        skills = loader.load_skills(str(CLAUDE_SKILLS_DIR))
        pdf_skill = skills.get("pdf") or skills.get("pdf@latest")
        self.assertIsNotNone(pdf_skill)
        ref_names = [r.name for r in pdf_skill.references]
        self.assertIn("reference.md", ref_names)
        self.assertIn("forms.md", ref_names)


# ============================================================
# 6. Integration: LLMAgent.prepare_skills + create_messages
# ============================================================

class TestLLMAgentSkillIntegration(unittest.TestCase):

    def _make_agent(self, skills_path):
        from ms_agent.agent.llm_agent import LLMAgent
        config = OmegaConf.create({
            "llm": {
                "model": "qwen-max",
                "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            },
            "skills": {
                "path": [str(skills_path)],
            },
            "prompt": {
                "system": "You are a test agent.",
            },
        })
        return LLMAgent(config=config, tag="test-agent")

    def test_prepare_skills_loads_catalog(self):
        agent = self._make_agent(CLAUDE_SKILLS_DIR)
        agent.tool_manager = MagicMock()
        agent.tool_manager.index_extra_tool = AsyncMock()
        asyncio.run(
            agent.prepare_skills())
        self.assertIsNotNone(agent._skill_catalog)
        self.assertIsNotNone(agent._skill_injector)
        agent.tool_manager.register_tool.assert_called_once()

    def test_prepare_skills_noop_without_config(self):
        from ms_agent.agent.llm_agent import LLMAgent
        config = OmegaConf.create({
            "llm": {
                "model": "qwen-max",
                "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            },
            "prompt": {"system": "Test"},
        })
        agent = LLMAgent(config=config, tag="no-skill-agent")
        asyncio.run(
            agent.prepare_skills())
        self.assertIsNone(agent._skill_catalog)
        self.assertIsNone(agent._skill_injector)

    def test_create_messages_injects_skill_section(self):
        agent = self._make_agent(CLAUDE_SKILLS_DIR)
        agent.tool_manager = MagicMock()
        agent.tool_manager.index_extra_tool = AsyncMock()
        asyncio.run(
            agent.prepare_skills())

        msgs = asyncio.run(
            agent.create_messages("Hello"))

        system_content = msgs[0].content
        self.assertIn("Available Skills", system_content)
        self.assertIn("docx", system_content)
        self.assertIn("pdf", system_content)
        self.assertIn("skill_view", system_content)

    def test_create_messages_no_injection_without_skills(self):
        from ms_agent.agent.llm_agent import LLMAgent
        config = OmegaConf.create({
            "llm": {
                "model": "qwen-max",
                "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            },
            "prompt": {"system": "You are a test agent."},
        })
        agent = LLMAgent(config=config, tag="no-skill")
        msgs = asyncio.run(
            agent.create_messages("Hello"))
        self.assertNotIn("Available Skills", msgs[0].content)

    def test_create_messages_with_always_skill(self):
        """Verify always-skill injection using an inline fixture."""
        from ms_agent.agent.llm_agent import LLMAgent
        tmp = Path(tempfile.mkdtemp())
        try:
            _make_skill_dir(tmp, "greeter", "Greeter",
                            "Auto-greet", always=True)
            _make_skill_dir(tmp, "helper", "Helper", "A helper")
            config = OmegaConf.create({
                "llm": {"model": "qwen-max"},
                "skills": {"path": [str(tmp)]},
                "prompt": {"system": "Test agent."},
            })
            agent = LLMAgent(config=config, tag="always-test")
            agent.tool_manager = MagicMock()
            agent.tool_manager.index_extra_tool = AsyncMock()
            asyncio.run(
                agent.prepare_skills())
            msgs = asyncio.run(
                agent.create_messages("Hi"))
            content = msgs[0].content
            self.assertIn("Active Skills", content)
            self.assertIn("Greeter", content)
            self.assertIn("Instructions for Greeter", content)
            self.assertIn("Available Skills", content)
            self.assertIn("helper", content)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ============================================================
# 7. Schema parsing and validation
# ============================================================

class TestSchemaPreserved(unittest.TestCase):

    def test_skill_schema_parser_works(self):
        from ms_agent.skill.schema import SkillSchemaParser
        skill = SkillSchemaParser.parse_skill_directory(
            CLAUDE_SKILLS_DIR / "pdf")
        self.assertIsNotNone(skill)
        self.assertEqual(skill.skill_id, "pdf")
        self.assertEqual(skill.name, "pdf")
        self.assertTrue(len(skill.scripts) > 0)

    def test_docx_skill_has_references(self):
        from ms_agent.skill.schema import SkillSchemaParser
        skill = SkillSchemaParser.parse_skill_directory(
            CLAUDE_SKILLS_DIR / "docx")
        self.assertIsNotNone(skill)
        self.assertEqual(skill.skill_id, "docx")
        ref_names = [r.name for r in skill.references]
        self.assertIn("docx-js.md", ref_names)
        self.assertIn("ooxml.md", ref_names)

    def test_frontmatter_parsing(self):
        from ms_agent.skill.schema import SkillSchemaParser
        content = '---\nname: Test\ndescription: "desc"\n---\nBody'
        fm = SkillSchemaParser.parse_yaml_frontmatter(content)
        self.assertEqual(fm["name"], "Test")

    def test_skill_schema_validation(self):
        from ms_agent.skill.schema import SkillSchemaParser
        skill = SkillSchemaParser.parse_skill_directory(
            CLAUDE_SKILLS_DIR / "pdf")
        errors = SkillSchemaParser.validate_skill_schema(skill)
        self.assertEqual(len(errors), 0)


# ============================================================
# 8. End-to-end pipeline
# ============================================================

class TestEndToEnd(unittest.TestCase):

    def test_full_pipeline_with_claude_skills(self):
        from ms_agent.skill.catalog import SkillCatalog
        from ms_agent.skill.prompt_injector import SkillPromptInjector
        from ms_agent.skill.skill_tools import SkillToolSet

        cfg = OmegaConf.create({"path": [str(CLAUDE_SKILLS_DIR)]})
        catalog = SkillCatalog(config=cfg)
        catalog.load_from_config(cfg)

        skills = catalog.get_enabled_skills()
        self.assertIn("docx", skills)
        self.assertIn("pdf", skills)

        injector = SkillPromptInjector(catalog)
        section = injector.build_skill_prompt_section()
        self.assertIn("Available Skills", section)
        self.assertIn("docx", section)
        self.assertIn("pdf", section)

        toolset = SkillToolSet(
            DictConfig({}), catalog, enable_manage=False)

        list_result = toolset._handle_skills_list({})
        data = json.loads(list_result)
        self.assertGreaterEqual(data["total"], 2)

        view_result = toolset._handle_skill_view(
            {"skill_id": "pdf"})
        view_data = json.loads(view_result)
        self.assertEqual(view_data["name"], "pdf")
        self.assertIn("scripts", view_data["linked_files"])


if __name__ == "__main__":
    unittest.main()
