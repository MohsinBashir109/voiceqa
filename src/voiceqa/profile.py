"""The project profile: `.voiceqa/profile.toml`, its models, loading and writing."""

import re
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal
from urllib.parse import urlsplit

import tomli_w
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

_ENV_VAR = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

FileKind = Literal["env", "toml", "json", "py"]


class ProfileError(Exception):
    """A profile that cannot be read; `problems` holds one line per problem."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


def _reject_password(url: str) -> str:
    # The value itself is never echoed: it may be a live credential.
    if urlsplit(url).password is not None:
        raise ValueError(
            "contains a password; put the URL in an environment variable and use url_env"
        )
    return url


def file_kind(path: str) -> FileKind | None:
    """How a credentials file is read: .env style, TOML, JSON, or a .py that is never read."""
    name = PurePosixPath(path).name
    suffix = PurePosixPath(name).suffix
    kinds: dict[str, FileKind] = {".toml": "toml", ".json": "json", ".py": "py", ".env": "env"}
    if suffix not in kinds and (name == ".env" or name.startswith(".env.")):
        return "env"
    return kinds.get(suffix)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Project(_Strict):
    name: str = Field(min_length=1)
    stack: list[str] = []


class Environment(_Strict):
    url: str = Field(min_length=1)
    database: Literal["local", "ask", "none"] = "none"
    writes: Literal["allow", "test-accounts", "observe"] = "observe"
    confirm: bool = True

    @field_validator("url")
    @classmethod
    def _no_password(cls, value: str) -> str:
        return _reject_password(value)


class Database(_Strict):
    url_env: str | None = None
    url: str | None = None
    db_schema: str | None = Field(default=None, alias="schema")

    @field_validator("url")
    @classmethod
    def _no_password(cls, value: str) -> str:
        return _reject_password(value)

    @field_validator("url_env")
    @classmethod
    def _env_var_name(cls, value: str) -> str:
        if not _ENV_VAR.match(value):
            raise ValueError("must be an environment variable name, not a URL")
        return value

    @model_validator(mode="after")
    def _one_source(self) -> "Database":
        if (self.url_env is None) == (self.url is None):
            raise ValueError("set exactly one of url_env or url")
        return self


class E2E(_Strict):
    command: str = Field(min_length=1)
    tests_dir: str | None = None
    results: Literal["junit", "command"] = "command"
    junit_path: str | None = None
    pass_pattern: str | None = None
    fail_pattern: str | None = None
    example_test: str | None = None

    @field_validator("pass_pattern", "fail_pattern")
    @classmethod
    def _regex(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"not a valid regular expression: {exc}") from None
        return value

    @model_validator(mode="after")
    def _junit_needs_path(self) -> "E2E":
        if self.results == "junit" and not self.junit_path and "{output}" not in self.command:
            raise ValueError('results = "junit" needs junit_path, or {output} in the command')
        return self


class Bugs(_Strict):
    sinks: list[Literal["markdown", "github", "command"]] = ["markdown"]
    command: str | None = None
    labels: list[str] = []

    @model_validator(mode="after")
    def _command_sink_needs_command(self) -> "Bugs":
        if "command" in self.sinks and not self.command:
            raise ValueError('sink "command" needs command, e.g. "tracker create --title {title}"')
        return self


class Credentials(_Strict):
    env: list[str] = []
    file: str | None = None

    @field_validator("env")
    @classmethod
    def _env_var_names(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _ENV_VAR.match(name):
                raise ValueError(f"{name!r} is not an environment variable name")
        return value

    @field_validator("file")
    @classmethod
    def _inside_project(cls, value: str | None) -> str | None:
        if value is None:
            return None
        path = PurePosixPath(value)
        if path.is_absolute() or PureWindowsPath(value).is_absolute() or value.startswith("~"):
            raise ValueError("must be a path inside the project, not an absolute path")
        if ".." in path.parts or ".." in PureWindowsPath(value).parts:
            raise ValueError("must be a path inside the project, without ..")
        if file_kind(value) is None:
            raise ValueError("must be a .env, .toml, .json or .py file")
        return value


class Profile(_Strict):
    project: Project
    environments: dict[str, Environment] = {}
    database: dict[str, Database] = {}
    e2e: E2E | None = None
    bugs: Bugs = Bugs()
    credentials: Credentials | None = None


def _key_path(loc: tuple[int | str, ...]) -> str:
    path = ""
    for part in loc:
        path += f"[{part}]" if isinstance(part, int) else f".{part}" if path else part
    return path or "(top level)"


def loads(text: str, source: str = "profile.toml") -> Profile:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        # The message carries "(at line N, column M)".
        raise ProfileError([f"{source}: {exc}"]) from None
    try:
        return Profile.model_validate(data)
    except ValidationError as exc:
        problems = [f"{source}: {_key_path(err['loc'])}: {err['msg']}" for err in exc.errors()]
        raise ProfileError(problems) from None


def load(path: Path) -> Profile:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ProfileError([f"{path}: cannot read: {exc.strerror}"]) from None
    return loads(text, str(path))


def dump(profile: Profile) -> str:
    return tomli_w.dumps(profile.model_dump(mode="json", by_alias=True, exclude_none=True))
