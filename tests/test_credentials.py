import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from voiceqa import credentials
from voiceqa.credentials import CredentialsError, keychain_get, keychain_set, resolve
from voiceqa.profile import Credentials

TRICKY = [
    "plain",
    "with space",
    'dou"ble',
    "sin'gle",
    "back\\slash",
    'trailing\\"',
    "\\\\",
    "-w",
    "tab\there",
    "$(x) `y` ; # *",
    "unicodé ✓",
]


def no_keychain(service: str, account: str) -> str | None:
    return None


def creds(*env: str, file: str | None = None) -> Credentials:
    return Credentials(env=list(env), file=file)


def test_env_wins_over_keychain_over_file(tmp_path: Path) -> None:
    (tmp_path / "creds.toml").write_text('A = "file-a"\nB = "file-b"\nC = "file-c"\n')
    asked: list[tuple[str, str]] = []

    def keychain(service: str, account: str) -> str | None:
        asked.append((service, account))
        return {"A": "kc-a", "B": "kc-b"}.get(account)

    found = resolve(
        creds("A", "B", "C", "D", file="creds.toml"),
        tmp_path,
        "shop",
        environ={"A": "env-a", "D": ""},
        keychain=keychain,
    )
    assert found.values == {"A": "env-a", "B": "kc-b", "C": "file-c"}
    assert found.sources == {
        "A": "env",
        "B": "keychain",
        "C": f"file:{tmp_path / 'creds.toml'}",
        "D": "missing",
    }
    assert found.missing == ["D"]
    # The Keychain is asked only for names the environment does not hold; an empty value is unset.
    assert asked == [("voiceqa:shop", "B"), ("voiceqa:shop", "C"), ("voiceqa:shop", "D")]


def test_file_is_not_read_when_everything_is_found(tmp_path: Path) -> None:
    (tmp_path / "creds.json").write_text("not json")
    found = resolve(creds("A", file="creds.json"), tmp_path, "shop", {"A": "x"}, no_keychain)
    assert found.missing == []


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (".env.e2e", '# comment\nexport USER_EMAIL="a@b.test"\nUSER_PW=p w # note\nOTHER=1\n'),
        ("e2e.env", "USER_EMAIL='a@b.test'\nUSER_PW=p w\n"),
        ("creds.toml", 'USER_EMAIL = "a@b.test"\nUSER_PW = "p w"\n[nested]\nUSER_X = "no"\n'),
        ("creds.json", json.dumps({"USER_EMAIL": "a@b.test", "USER_PW": "p w", "n": {"x": 1}})),
    ],
)
def test_keys_from_env_toml_and_json_files(tmp_path: Path, name: str, text: str) -> None:
    (tmp_path / name).write_text(text)
    found = resolve(creds("USER_EMAIL", "USER_PW", file=name), tmp_path, "shop", {}, no_keychain)
    assert found.values == {"USER_EMAIL": "a@b.test", "USER_PW": "p w"}
    assert set(found.sources.values()) == {f"file:{tmp_path / name}"}


def test_broken_files_are_reported_without_their_content(tmp_path: Path) -> None:
    (tmp_path / "creds.json").write_text('{"PW": "s3cret-value",}')
    with pytest.raises(CredentialsError, match="not valid JSON at line 1") as exc:
        resolve(creds("PW", file="creds.json"), tmp_path, "shop", {}, no_keychain)
    assert "s3cret" not in str(exc.value)
    (tmp_path / "creds.toml").write_text('PW = "s3cret-value\n')
    with pytest.raises(CredentialsError, match="not valid TOML") as exc:
        resolve(creds("PW", file="creds.toml"), tmp_path, "shop", {}, no_keychain)
    assert "s3cret" not in str(exc.value)
    (tmp_path / "creds.json").write_bytes(b'{"PW": "\xff\xfe"}')
    with pytest.raises(CredentialsError, match="not UTF-8 text"):
        resolve(creds("PW", file="creds.json"), tmp_path, "shop", {}, no_keychain)
    with pytest.raises(CredentialsError, match=r"only \.env, \.toml and \.json"):
        credentials.read_keys(tmp_path / "creds.py")


def test_python_file_goes_on_pythonpath_and_is_never_executed(tmp_path: Path) -> None:
    marker = tmp_path / "imported"
    e2e = tmp_path / "e2e"
    e2e.mkdir()
    (e2e / "credentials.py").write_text(f"open({str(marker)!r}, 'w').write('x')\nPW = 'v'\n")
    found = resolve(
        creds("EMAIL", "PW", file="e2e/credentials.py"),
        tmp_path,
        "shop",
        {"EMAIL": "a@b.test"},
        no_keychain,
    )
    assert not marker.exists()
    assert found.pythonpath == [str(e2e)]
    assert found.missing == []
    assert found.sources == {
        "EMAIL": "env",
        "PW": f"provided by {e2e / 'credentials.py'} (not read)",
    }
    assert found.values == {"EMAIL": "a@b.test"}


def test_missing_file_leaves_names_missing(tmp_path: Path) -> None:
    found = resolve(creds("PW", file="e2e/credentials.py"), tmp_path, "shop", {}, no_keychain)
    assert found.missing == ["PW"]
    assert found.pythonpath == []
    assert found.public()["file"] == "e2e/credentials.py (not found)"


@pytest.mark.parametrize("file", ["../creds.toml", "/etc/creds.toml", "a/../../creds.env"])
def test_paths_outside_the_project_are_refused(file: str) -> None:
    with pytest.raises(ValidationError):
        creds("PW", file=file)


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t.test", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def test_file_found_in_the_main_checkout_is_read_in_place(tmp_path: Path) -> None:
    main = tmp_path / "main"
    (main / "app").mkdir(parents=True)
    _git("init", "-q", cwd=main)
    (main / "app" / "README").write_text("app\n")
    _git("add", "app/README", cwd=main)
    _git("commit", "-q", "-m", "init", cwd=main)
    # Untracked, as a gitignored credentials file would be: it exists only in the main checkout.
    (main / "app" / ".env.e2e").write_text("PW=from-main\n")
    _git("worktree", "add", "-q", str(tmp_path / "wt"), cwd=main)
    project = tmp_path / "wt" / "app"
    before = sorted(p.name for p in project.iterdir())

    assert credentials.main_checkout(project) == (main / "app").resolve()
    found = resolve(creds("PW", file=".env.e2e"), project, "shop", {}, no_keychain)
    assert found.values == {"PW": "from-main"}
    assert found.sources["PW"] == f"file:{(main / 'app' / '.env.e2e').resolve()}"
    assert sorted(p.name for p in project.iterdir()) == before

    assert credentials.main_checkout(main / "app") is None
    (project / ".env.e2e").write_text("PW=from-worktree\n")
    here = resolve(creds("PW", file=".env.e2e"), project, "shop", {}, no_keychain)
    assert here.values == {"PW": "from-worktree"}


def test_outside_git_only_this_checkout_is_looked_at(tmp_path: Path) -> None:
    assert credentials.main_checkout(tmp_path) is None
    found = resolve(creds("PW", file=".env"), tmp_path, "shop", {}, no_keychain)
    assert found.missing == ["PW"]


def test_repr_str_and_public_never_show_values(tmp_path: Path) -> None:
    found = resolve(creds("PW", "TOKEN"), tmp_path, "shop", {"PW": "hunter2"}, no_keychain)
    assert found.values == {"PW": "hunter2"}
    shown = [repr(found), str(found), json.dumps(found.public()), found.render(), found.fix()]
    assert not any("hunter2" in text for text in shown)
    assert found.public() == {
        "names": ["PW", "TOKEN"],
        "sources": {"PW": "env", "TOKEN": "missing"},
        "missing": ["TOKEN"],
    }
    assert "voiceqa:shop" in found.fix()
    assert "never ask for the value in chat" in found.fix()


def test_for_project_reads_the_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert credentials.for_project(tmp_path) is None
    profile = tmp_path / ".voiceqa" / "profile.toml"
    profile.parent.mkdir()
    profile.write_text('[project]\nname = "shop"\n')
    assert credentials.for_project(tmp_path) is None
    profile.write_text('[project]\nname = "shop"\n[credentials]\nenv = ["SHOP_PW"]\n')
    monkeypatch.delenv("SHOP_PW", raising=False)
    found = credentials.for_project(tmp_path, keychain=lambda s, a: "kc" if s else None)
    assert found is not None
    assert found.sources == {"SHOP_PW": "keychain"}


class FakeSecurity:
    def __init__(self, code: int = 0, out: str = "") -> None:
        self.calls: list[tuple[list[str], str | None]] = []
        self.code, self.out = code, out

    def __call__(self, argv: list[str], stdin: str | None) -> tuple[int, str]:
        self.calls.append((argv, stdin))
        return self.code, self.out


def test_keychain_get(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    found = FakeSecurity(0, "pass word\n")
    assert keychain_get("voiceqa:shop", "PW", run=found) == "pass word"
    assert found.calls == [
        (
            ["/usr/bin/security", "find-generic-password", "-s", "voiceqa:shop", "-a", "PW", "-w"],
            None,
        )
    ]
    assert keychain_get("voiceqa:shop", "PW", run=FakeSecurity(44)) is None
    monkeypatch.setattr(sys, "platform", "linux")
    assert keychain_get("voiceqa:shop", "PW", run=FakeSecurity(0, "x\n")) is None


@pytest.mark.parametrize("value", TRICKY)
def test_keychain_set_sends_the_value_on_stdin_only(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    fake = FakeSecurity()
    keychain_set("voiceqa:shop", "PW", value, run=fake)
    [(argv, stdin)] = fake.calls
    assert argv == ["/usr/bin/security", "-i"]
    assert stdin is not None
    assert stdin.startswith('add-generic-password -U -s "voiceqa:shop" -a "PW" -w "')
    assert stdin.endswith('"\n')
    assert stdin.count("\n") == 1


@pytest.mark.parametrize("value", ["", "two\nlines", "cr\rhere", "nul\x00", "bell\x07"])
def test_keychain_set_refuses_what_cannot_be_quoted(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    fake = FakeSecurity()
    with pytest.raises(CredentialsError) as exc:
        keychain_set("voiceqa:shop", "PW", value, run=fake)
    assert fake.calls == []
    assert value not in str(exc.value) or not value


def test_keychain_set_failure_does_not_echo_the_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(CredentialsError, match=r"could not save PW .*exit 45") as exc:
        keychain_set("voiceqa:shop", "PW", "hunter2", run=FakeSecurity(45, "hunter2"))
    assert "hunter2" not in str(exc.value)
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(CredentialsError, match="only available on macOS"):
        keychain_set("voiceqa:shop", "PW", "hunter2", run=FakeSecurity())


@pytest.mark.skipif(sys.platform != "darwin", reason="needs /usr/bin/security")
def test_quoting_round_trips_through_securitys_own_parser() -> None:
    # show-keychain-info on a missing path echoes the parsed argument and touches no Keychain.
    paths = [f"/nonexistent/voiceqa-test/{value}" for value in TRICKY]
    script = "".join(f"show-keychain-info {credentials._quote(p)}\n" for p in paths)
    done = subprocess.run(
        ["/usr/bin/security", "-i"], input=script, capture_output=True, text=True, check=False
    )
    echoed = [
        line.removeprefix("security: SecKeychainCopySettings ").removesuffix(
            ": The specified keychain could not be found."
        )
        for line in done.stderr.splitlines()
        if line.startswith("security: SecKeychainCopySettings ")
    ]
    assert echoed == paths
