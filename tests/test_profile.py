from pathlib import Path

import pytest

from voiceqa.profile import Profile, ProfileError, dump, file_kind, load, loads

SAMPLE = """
[project]
name = "shop"
stack = ["react", "node"]

[environments.dev]
url = "http://localhost:5173"
database = "local"
writes = "allow"

[environments.prod]
url = "https://shop.example.com"
database = "ask"
writes = "observe"

[database.local]
url_env = "DATABASE_URL"
schema = "public"

[database.fixtures]
url = "sqlite:///./fixtures.db"

[e2e]
command = "npx playwright test"
tests_dir = "e2e"
results = "junit"
junit_path = "test-results/junit.xml"
example_test = "e2e/cart.spec.ts"

[bugs]
sinks = ["markdown", "github", "command"]
command = "my-tracker create --title {title} --body-file {report}"
labels = ["bug", "voiceqa"]
"""


def _problems(text: str) -> list[str]:
    with pytest.raises(ProfileError) as exc:
        loads(text)
    return exc.value.problems


def test_sample_loads_and_round_trips(tmp_path: Path) -> None:
    profile = loads(SAMPLE)
    assert profile.database["local"].db_schema == "public"
    assert profile.environments["prod"].writes == "observe"
    assert profile.bugs.labels == ["bug", "voiceqa"]
    text = dump(profile)
    assert loads(text) == profile
    assert dump(loads(text)) == text
    path = tmp_path / "profile.toml"
    path.write_text(text)
    assert load(path) == profile


def test_defaults() -> None:
    profile = loads('[project]\nname = "x"\n')
    assert profile == Profile.model_validate({"project": {"name": "x"}})
    assert profile.bugs.sinks == ["markdown"]
    assert profile.bugs.labels == []
    assert profile.e2e is None


def test_every_problem_is_listed_with_its_key_path() -> None:
    problems = _problems(
        """
        surprise = 1
        [project]
        name = "x"
        colour = "red"
        [environments.dev]
        url = "http://localhost:3000"
        writes = "sometimes"
        [bugs]
        sinks = ["markdown", "jira"]
        """
    )
    joined = "\n".join(problems)
    assert len(problems) == 4
    assert "surprise: Extra inputs are not permitted" in joined
    assert "project.colour: Extra inputs are not permitted" in joined
    assert "environments.dev.writes:" in joined
    assert "bugs.sinks[1]:" in joined


def test_missing_project_is_reported() -> None:
    assert _problems("") == ["profile.toml: project: Field required"]


@pytest.mark.parametrize(
    "table",
    [
        '[database.local]\nurl = "postgres://app:hunter2pw@localhost/shop"',
        '[environments.dev]\nurl = "https://admin:hunter2pw@shop.example.com"',
    ],
)
def test_url_with_password_is_refused_without_echoing_it(table: str) -> None:
    problems = _problems(f'[project]\nname = "x"\n{table}\n')
    assert len(problems) == 1
    assert "url_env" in problems[0]
    assert "hunter2pw" not in problems[0]


def test_url_without_password_is_allowed() -> None:
    profile = loads('[project]\nname = "x"\n[database.ro]\nurl = "postgres://reader@db/shop"\n')
    assert profile.database["ro"].url == "postgres://reader@db/shop"


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ('[database.a]\nschema = "public"', "database.a: Value error, set exactly one"),
        ('[database.a]\nurl_env = "X"\nurl = "sqlite:///a.db"', "set exactly one"),
        ('[database.a]\nurl_env = "postgres://h/db"', "database.a.url_env:"),
        ('[e2e]\ncommand = "x"\nresults = "junit"', "needs junit_path"),
        ('[e2e]\ncommand = "x"\npass_pattern = "("', "e2e.pass_pattern:"),
        ('[bugs]\nsinks = ["command"]', "bugs: Value error, sink"),
    ],
)
def test_cross_field_rules(table: str, expected: str) -> None:
    problems = _problems(f'[project]\nname = "x"\n{table}\n')
    assert any(expected in p for p in problems), problems


def test_toml_syntax_error_gives_the_line(tmp_path: Path) -> None:
    path = tmp_path / "profile.toml"
    path.write_text('[project]\nname = "x"\n[environments.dev\n')
    with pytest.raises(ProfileError) as exc:
        load(path)
    assert "line 3" in str(exc.value)
    assert str(path) in str(exc.value)


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match="cannot read"):
        load(tmp_path / "nope.toml")


def test_credentials_are_optional_and_round_trip() -> None:
    assert loads('[project]\nname = "x"\n').credentials is None
    profile = loads(
        '[project]\nname = "x"\n[credentials]\nenv = ["E2E_EMAIL", "E2E_PASSWORD"]\n'
        'file = "e2e/credentials.py"\n'
    )
    assert profile.credentials is not None
    assert profile.credentials.env == ["E2E_EMAIL", "E2E_PASSWORD"]
    assert loads(dump(profile)) == profile


@pytest.mark.parametrize(
    ("file", "expected"),
    [
        ("/etc/creds.toml", "not an absolute path"),
        ("~/creds.toml", "not an absolute path"),
        ("../other/.env", "without .."),
        ("e2e/../../.env", "without .."),
        ("creds.yaml", "must be a .env, .toml, .json or .py file"),
    ],
)
def test_credentials_file_must_stay_in_the_project(file: str, expected: str) -> None:
    problems = _problems(f'[project]\nname = "x"\n[credentials]\nfile = "{file}"\n')
    assert any(p.startswith("profile.toml: credentials.file:") and expected in p for p in problems)


@pytest.mark.parametrize(
    ("file", "kind"),
    [
        (".env", "env"),
        ("e2e/.env.e2e", "env"),
        ("local.env", "env"),
        ("creds.toml", "toml"),
        (".env.json", "json"),
        ("e2e/credentials.py", "py"),
        ("creds.yaml", None),
    ],
)
def test_file_kind(file: str, kind: str | None) -> None:
    assert file_kind(file) == kind


def test_credentials_env_names_are_checked() -> None:
    problems = _problems('[project]\nname = "x"\n[credentials]\nenv = ["OK", "not a name"]\n')
    assert any("credentials.env:" in p and "'not a name'" in p for p in problems)
