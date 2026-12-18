"""SkillSearchEngine drops stale results when no skills remain enabled."""
from pathlib import Path

from ms_agent.skill.catalog import SkillCatalog
from ms_agent.skill.search import SkillSearchEngine
from ms_agent.skill.sources import SkillSource, SkillSourceType


def _make_skill(root: Path, skill_id: str, name: str) -> None:
    d = root / skill_id
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} lookup\n---\n{name} instructions\n",
        encoding="utf-8",
    )


def test_search_clears_index_when_all_skills_are_disabled(tmp_path):
    _make_skill(tmp_path, "alpha", "Alpha")
    catalog = SkillCatalog()
    catalog.load_from_sources(
        [SkillSource(type=SkillSourceType.LOCAL_DIR, path=str(tmp_path))]
    )
    engine = SkillSearchEngine(catalog)

    assert [sid for sid, _ in engine.search("alpha")] == ["alpha"]

    for skill_id in list(catalog.get_enabled_skills()):
        catalog.disable_skill(skill_id)

    assert engine.search("alpha") == []
