import os

import pytest

from edastack.skill_registry import SkillError, SkillRegistry


def write_skill(root, name, body="Use evidence.", extra=""):
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "SKILL.md"
    path.write_text(f"---\nname: {name}\ndescription: Run {name}\n{extra}---\n\n{body}\n")
    return path


def test_lazy_body_and_hash_invalidation_despite_unchanged_mtime(tmp_path):
    path = write_skill(tmp_path, "inspect", body="Old method.")
    registry = SkillRegistry([tmp_path])
    assert "body" not in registry.catalog()["skills"][0]
    assert registry.load("inspect")[0]["body"].strip() == "Old method."
    old_stat = path.stat()
    write_skill(tmp_path, "inspect", body="New method.")
    os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    assert registry.load("inspect")[0]["body"].strip() == "New method."
    assert registry.generation == 2
    write_skill(tmp_path, "simulate")
    registry.refresh()
    assert len(registry.catalog()["skills"]) == 2


def test_composition_is_dependency_first_and_cannot_grant_tools(tmp_path):
    write_skill(tmp_path, "prepare")
    write_skill(tmp_path, "simulate", extra="depends_on: [prepare]\nrequired_tools: [spectre_run]\n")
    registry = SkillRegistry([tmp_path])
    with pytest.raises(SkillError, match="not granted"):
        registry.load("simulate", allowed_tools=[])
    result = registry.load(["simulate", "prepare"], allowed_tools=["spectre_run"])
    assert [item["name"] for item in result] == ["prepare", "simulate"]


def test_failed_refresh_does_not_replace_last_valid_catalog(tmp_path):
    write_skill(tmp_path, "prepare")
    registry = SkillRegistry([tmp_path])
    before = registry.catalog()
    write_skill(tmp_path, "simulate", extra="depends_on: [prepare]\n")
    write_skill(tmp_path, "prepare", extra="depends_on: [simulate]\n")
    with pytest.raises(SkillError, match="Cyclic"):
        registry.refresh()
    assert registry.catalog(refresh=False) == before


def test_duplicate_unknown_dependency_and_symlink_rejected(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    write_skill(first, "same")
    write_skill(second, "same")
    with pytest.raises(SkillError, match="Duplicate"):
        SkillRegistry([first, second])
    write_skill(first, "missing", extra="depends_on: [absent]\n")
    with pytest.raises(SkillError, match="Missing"):
        SkillRegistry([first])
    root = tmp_path / "links"
    root.mkdir()
    (root / "same").symlink_to(second / "same", target_is_directory=True)
    with pytest.raises(SkillError, match="Symlink"):
        SkillRegistry([root])
