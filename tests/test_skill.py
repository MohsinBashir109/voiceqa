"""The plugin skill and the project skill template: frontmatter, and every tool call they show."""

import ast
import re
from importlib.resources import files
from pathlib import Path
from string import Template
from typing import Any

import pytest

from voiceqa.mcp_server import build

PLUGIN_SKILL = Path(__file__).parent.parent / "plugin" / "skills" / "voiceqa" / "SKILL.md"
TOOL_LIKE = re.compile(
    r"\b(browser_\w+|run_\w+|check_\w+|db_query|report_bug|credentials_request|doctor|ping)\b"
)
FENCE = re.compile(r"^[ \t]*```.*?^[ \t]*```", re.MULTILINE | re.DOTALL)


def _split(text: str) -> tuple[dict[str, str], str]:
    assert text.startswith("---\n"), "a skill starts with YAML frontmatter"
    head, found, body = text[4:].partition("\n---\n")
    assert found, "the frontmatter is closed by ---"
    meta = {}
    for line in head.splitlines():
        key, sep, value = line.partition(": ")
        assert sep, f"not a key: value line: {line!r}"
        meta[key] = value
    return meta, body


def _spans(body: str) -> list[str]:
    """Inline code spans outside fenced blocks, with line breaks folded to spaces."""
    return [" ".join(s.split()) for s in re.findall(r"`([^`]+)`", FENCE.sub("", body))]


def _enum(prop: dict[str, Any]) -> set[Any] | None:
    for choice in [prop, *prop.get("anyOf", [])]:
        if "enum" in choice:
            return set(choice["enum"])
    return None


@pytest.fixture
async def tools() -> dict[str, dict[str, Any]]:
    return {t.name: t.inputSchema for t in await build().list_tools()}


def test_plugin_skill_frontmatter() -> None:
    meta, body = _split(PLUGIN_SKILL.read_text("utf-8"))
    assert set(meta) == {"name", "description"}
    assert meta["name"] == "voiceqa"
    for trigger in ("/voiceqa", "test this page", "watch me", "is the screen matching the API"):
        assert trigger in meta["description"]
    assert body.lstrip().startswith("# voiceqa")


def test_project_skill_template_renders() -> None:
    template = files("voiceqa").joinpath("templates/project-skill.md").read_text("utf-8")
    meta, body = _split(Template(template).substitute(project="shop"))
    assert meta["name"] == "voiceqa"
    assert meta["description"]
    assert "# voiceqa in shop" in body
    assert "/voiceqa watch" in body
    assert ".voiceqa/profile.toml" in body


@pytest.mark.parametrize(
    "text",
    [
        PLUGIN_SKILL.read_text("utf-8"),
        files("voiceqa").joinpath("templates/project-skill.md").read_text("utf-8"),
    ],
    ids=["plugin", "project"],
)
def test_skills_use_plain_dashes(text: str) -> None:
    assert "\u2014" not in text
    assert "\u2013" not in text


def test_setup_rules() -> None:
    text = " ".join(PLUGIN_SKILL.read_text("utf-8").split())
    for phrase in (
        "Ask ONE question per message and wait for its answer before the next",
        'A "yes" approves only the single decision that message asked about',
        "never treat one yes as approval for several defaults",
        "read the file and line init names. Tell the user where each value came from",
        "Never use `DATABASE_URL` or any other database variable unless the user names it",
        "Only local databases: loopback host, unix socket or sqlite file",
        'a deployed environment is `database = "none"`',
        "Never ask the user to paste a password, token or other credential into chat",
        "Never copy a credentials file between worktrees or folders",
        "Never type a password, token or card number",
        "Never answer a confirmation",
        "Observe-only",
    ):
        assert phrase in text, phrase
    assert "at most 5 questions" not in text
    assert "deployed read-only" not in text
    assert "read-only user" not in text
    template = files("voiceqa").joinpath("templates/project-skill.md").read_text("utf-8")
    assert 'database = "ask"' not in template


def test_plugin_skill_stays_short() -> None:
    assert len(PLUGIN_SKILL.read_text("utf-8").splitlines()) <= 220


async def test_every_tool_named_is_registered(tools: dict[str, dict[str, Any]]) -> None:
    _, body = _split(PLUGIN_SKILL.read_text("utf-8"))
    named = {name for span in _spans(body) for name in TOOL_LIKE.findall(span)}
    assert named, "the skill names no tools"
    assert named - set(tools) == set()
    # Every tool but ping has a place in a flow.
    assert set(tools) - named == {"ping"}


async def test_every_example_call_matches_its_signature(tools: dict[str, dict[str, Any]]) -> None:
    _, body = _split(PLUGIN_SKILL.read_text("utf-8"))
    calls = 0
    for span in _spans(body):
        if not re.search(TOOL_LIKE.pattern + r"\(", span):
            continue
        tree = ast.parse(span, mode="eval")
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            calls += 1
            name = node.func.id
            assert name in tools, f"{name} is not a tool: {span}"
            props = tools[name].get("properties", {})
            given = {k.arg for k in node.keywords}
            assert given <= set(props), f"{span}: no argument {given - set(props)} on {name}"
            # `...` as the first argument stands for "as above", so required ones may be left out.
            elided = any(isinstance(a, ast.Constant) and a.value is ... for a in node.args)
            assert not node.args or elided, f"{span}: give arguments by name"
            if not elided:
                missing = set(tools[name].get("required", [])) - given
                assert not missing, f"{span}: {name} needs {missing}"
            for keyword in node.keywords:
                allowed = _enum(props[keyword.arg])
                value = keyword.value
                if allowed and isinstance(value, ast.Constant) and value.value != "...":
                    assert value.value in allowed, f"{span}: {keyword.arg} is one of {allowed}"
    assert calls >= 20
