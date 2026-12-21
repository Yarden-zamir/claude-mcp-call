import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "examples" / "skills"
RECIPES = ROOT / "examples" / "recipes"


def _frontmatter(path: Path) -> dict[str, str]:
    text = path.read_text()
    assert text.startswith("---\n"), f"{path}: missing YAML frontmatter"
    _, header, _ = text.split("---\n", 2)
    parsed: dict[str, str] = {}
    for line in header.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        assert sep == ":", f"{path}: invalid frontmatter line {line!r}"
        parsed[key.strip()] = value.strip().strip('"')
    return parsed


def _all_recipe_names() -> set[str]:
    names: set[str] = set()
    for file in sorted(RECIPES.glob("*.json")):
        if file.name.endswith(".example.json"):
            continue
        data = json.loads(file.read_text())
        if isinstance(data.get("recipes"), dict):
            names.update(data["recipes"])
    return names


def test_example_skills_are_minimal_valid_and_reference_real_recipes() -> None:
    skill_files = sorted(SKILLS.glob("*/SKILL.md"))
    expected = {"cmcp", "cmcp-slack", "cmcp-microsoft-365", "cmcp-jira", "cmcp-grafana", "cmcp-chrome", "cmcp-watch"}
    assert {p.parent.name for p in skill_files} == expected

    recipes = _all_recipe_names()
    for path in skill_files:
        fm = _frontmatter(path)
        assert fm.get("name") == path.parent.name, f"{path}: name must match folder"
        assert fm.get("description"), f"{path}: description required"
        assert fm.get("license") == "MIT", f"{path}: license must be MIT"
        lines = path.read_text().splitlines()
        assert len(lines) <= 25, f"{path}: keep example skills minimal (<= 25 lines, got {len(lines)})"
        for match in re.finditer(r"@([a-z0-9][a-z0-9-]+)", path.read_text()):
            ref = match.group(1)
            if ref in {"recipe", "file"}:
                continue
            assert ref in recipes, f"{path}: references unknown recipe @{ref}"
