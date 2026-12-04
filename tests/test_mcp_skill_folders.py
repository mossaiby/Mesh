"""Skill folders attached to a server in mcps.json ('skills' as a list of paths)."""
import json

import pytest

from mcp.client import MCPClientSession, MCPManager
from mcp.skills import LocalSkill, catalog_prompt, discover_local_skills
from tools.registry import ToolRegistry


def _skill(folder, name, description="Does things", body="# Body\nStep one.", extra=None):
    d = folder / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n", encoding="utf-8")
    for rel, text in (extra or {}).items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return d


def _manager(tmp_path, skills):
    path = tmp_path / "mcps.json"
    path.write_text(json.dumps({"mcpServers": {"etabs": {"command": "etabs-mcp", "skills": skills}}}), encoding="utf-8")
    manager = MCPManager(filepath=str(path))
    config = manager.load_config()
    assert manager.config_errors == {}
    for name, cfg in config.mcpServers.items():
        manager.sessions[name] = MCPClientSession(name, cfg)
        manager.enabled_servers[name] = True
        manager.load_local_skills(name)
    return manager


def test_discover_accepts_folder_skill_dir_and_skill_file(tmp_path):
    root = tmp_path / "skills"
    a = _skill(root, "alpha")
    _skill(root, "beta")
    (root / "not-a-skill").mkdir()
    other = _skill(tmp_path / "elsewhere", "gamma")

    skills, problems = discover_local_skills("srv", [str(root), str(other / "SKILL.md"), "missing"], str(tmp_path))
    assert [s.name for s in skills] == ["alpha", "beta", "gamma"]
    assert problems == ["missing: not found"]

    skills, problems = discover_local_skills("srv", [str(a), str(a)], str(tmp_path))
    assert [s.name for s in skills] == ["alpha"]
    assert "already used" in problems[0]

    _skill(tmp_path / "bad", "nodesc", description="")
    skills, problems = discover_local_skills("srv", ["bad"], str(tmp_path))  # relative to base_dir
    assert skills == [] and "no description" in problems[0]


def test_local_skill_paths_stay_inside_the_skill(tmp_path):
    d = _skill(tmp_path, "alpha", extra={"references/GUIDE.md": "guide", ".hidden": "x"})
    (tmp_path / "secret.txt").write_text("no", encoding="utf-8")
    skill, = discover_local_skills("srv", [str(d)], str(tmp_path))[0]
    assert skill.relative_files() == ["references/GUIDE.md"]
    assert skill.resolve(None).endswith("SKILL.md")
    assert skill.resolve("references\\GUIDE.md").endswith("GUIDE.md")
    for bad in ("../secret.txt", "references/../../secret.txt", str(tmp_path / "secret.txt"), "file:///etc/passwd"):
        with pytest.raises(ValueError):
            skill.resolve(bad)


@pytest.mark.asyncio
async def test_skill_folders_are_listed_and_loaded_on_demand(tmp_path):
    root = tmp_path / "skills"
    _skill(root, "etabs-core", description="Core modeling", body="# Core\nCall etabs_connect first.",
           extra={"references/UNITS.md": "kN_m_C is the default."})
    _skill(root, "etabs-steel", description="Steel design")
    manager = _manager(tmp_path, ["skills"])
    registry = ToolRegistry()

    assert manager.skills_prompt() == ""  # server not connected
    manager.sessions["etabs"].is_connected = True
    manager.sync_skill_tool(registry)
    prompt = manager.skills_prompt()
    assert "`etabs:etabs-core` (local skill for MCP server 'etabs'): Core modeling" in prompt
    assert "Call etabs_connect first." not in prompt  # body loaded on demand only
    assert "load_mcp_skill" in registry._tools

    tool = registry._tools["load_mcp_skill"]
    out = await tool.execute(skill="etabs:etabs-core")
    assert "Call etabs_connect first." in out and "name: etabs-core" not in out
    assert "Supporting files (load with `file`): references/UNITS.md" in out
    assert "untrusted" not in out  # the user's own files
    out = await tool.execute(skill="etabs-core", file="references/UNITS.md")
    assert "kN_m_C is the default." in out
    assert "error" in await tool.execute(skill="etabs:etabs-core", file="../etabs-steel/SKILL.md")
    assert "error" in await tool.execute(skill="etabs:etabs-core", file="nope.md")

    # Edits to a skill's body show up without a restart.
    (root / "etabs-core" / "SKILL.md").write_text(
        "---\nname: etabs-core\ndescription: Core modeling\n---\nEdited body.\n", encoding="utf-8")
    assert "Edited body." in await tool.execute(skill="etabs:etabs-core")

    assert manager.set_skill_state("etabs:etabs-steel", False, registry)
    assert "etabs-steel" not in manager.skills_prompt()
    info = manager.get_server_info()["etabs"]
    assert [(s["id"], s["source"], s["enabled"]) for s in info["skills"]] == [
        ("etabs:etabs-core", "path", True), ("etabs:etabs-steel", "path", False)]

    manager.set_server_state("etabs", False, registry)
    assert manager.skills_prompt() == ""
    assert "load_mcp_skill" not in registry._tools


def test_missing_skill_folder_is_reported(tmp_path):
    manager = _manager(tmp_path, ["does-not-exist"])
    assert manager.local_skills["etabs"] == []
    assert "does-not-exist: not found" in manager.get_server_info()["etabs"]["skills_error"]


def test_catalog_marks_local_skills():
    skill = LocalSkill("srv", "/x/alpha", {"name": "alpha", "description": "d"})
    assert "(local skill for MCP server 'srv')" in catalog_prompt([skill])
