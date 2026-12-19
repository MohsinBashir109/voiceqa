"""Read-only database access. The only module that opens database connections."""

from __future__ import annotations

import datetime as dt
import ipaddress
import itertools
import math
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import pathname2url

from voiceqa.init import _ENV_LINE, _assignments, _engine, _subdirs
from voiceqa.profile import Database
from voiceqa.redact import REDACTED, is_secret_key, redact_text, redact_url

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection, Engine

    from voiceqa.doctor import Check

Dialect = Literal["postgres", "mysql", "sqlite"]

DEFAULT_MAX_ROWS = 500
DEFAULT_TIMEOUT_S = 10.0
CONNECT_TIMEOUT_S = 10

_ALLOWED_FIRST = frozenset({"select", "with", "explain", "show"})
# Words that write, lock, or reach outside the read-only transaction, wherever they appear.
_FORBIDDEN = frozenset(
    {
        "insert", "update", "delete", "merge", "upsert", "create", "alter", "drop",
        "truncate", "rename", "grant", "revoke", "copy", "call", "execute", "exec",
        "lock", "unlock", "vacuum", "reindex", "into", "outfile", "dumpfile",
        "nextval", "setval", "set_config", "pg_notify", "lo_import", "lo_export",
        "lo_unlink", "pg_read_file", "pg_read_binary_file", "pg_ls_dir",
        "pg_terminate_backend", "pg_cancel_backend", "pg_reload_conf", "load_file",
        "get_lock", "release_lock", "load_extension",
    }
)  # fmt: skip
_FORBIDDEN_PREFIXES = ("dblink", "pg_advisory", "pg_try_advisory")
_WORD = re.compile(r"[a-z_][a-z0-9_$]*")
_DOLLAR_TAG = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")
_URL_PASSWORD = re.compile(r"(\b[a-z][\w+.-]*://[^\s:/@]*:)[^\s@]*@", re.IGNORECASE)
_DRIVERS = {"postgres": "postgresql+psycopg", "mysql": "mysql+pymysql"}


class DatabaseError(Exception):
    """A database problem. The message never contains a password; `fix` says what to do."""

    def __init__(self, message: str, fix: str = "") -> None:
        super().__init__(message)
        self.fix = fix


class QueryRefused(DatabaseError):
    """voiceqa refused to send the statement: it is not a single read."""


class HostNotAllowed(DatabaseError):
    """The database is not local and the run did not choose a confirmed deployed database."""


class QueryResult(TypedDict):
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool
    elapsed_ms: float


def check_read_only(sql: str) -> None:
    """Refuse anything but one SELECT, WITH, EXPLAIN or SHOW; the transaction is the real guard."""
    if "/*!" in sql:
        raise QueryRefused("MySQL executable comments (/*! ... */) are not allowed")
    # Every quoting convention a server might use must agree that this is one read.
    for backslash, dollar in itertools.product((False, True), repeat=2):
        code = _code_only(sql, backslash=backslash, dollar=dollar)
        code = code.strip().lower().removesuffix(";")
        if ";" in code:
            raise QueryRefused("Only one statement per query.")
        words = _WORD.findall(code)
        first = words[0] if words else ""
        if first not in _ALLOWED_FIRST:
            raise QueryRefused(
                f"Only SELECT, WITH, EXPLAIN or SHOW can run; got {first.upper() or 'nothing'}."
            )
        bad = sorted(w for w in set(words) if w in _FORBIDDEN or w.startswith(_FORBIDDEN_PREFIXES))
        if bad:
            raise QueryRefused(f"{bad[0].upper()} is not allowed in a read-only query.")


def _code_only(sql: str, *, backslash: bool, dollar: bool) -> str:
    """`sql` with comments, strings and quoted identifiers blanked out."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        # Unnested on purpose: where a server nests, it hides less than this reads.
        if sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            if end < 0:
                raise QueryRefused("Unterminated /* comment.")
            i = end + 2
        # MySQL reads `--x` as two minus signs, so only `-- ` is a comment everywhere.
        elif sql.startswith("--", i) and (i + 2 == n or sql[i + 2].isspace()):
            end = sql.find("\n", i)
            i = n if end < 0 else end
        elif dollar and ch == "$" and (m := _dollar_tag(sql, i)):
            end = sql.find(m, i + len(m))
            if end < 0:
                raise QueryRefused("Unterminated dollar-quoted string.")
            i = end + len(m)
        # Backticks quote in MySQL and SQLite; Postgres rejects the whole string at parse time.
        elif ch in "'\"`":
            i = _after_quoted(sql, i, backslash=backslash and ch != "`")
        else:
            out.append(ch)
            i += 1
            continue
        out.append(" ")
    return "".join(out)


def _dollar_tag(sql: str, i: int) -> str | None:
    if i and (sql[i - 1].isalnum() or sql[i - 1] == "_"):
        return None
    match = _DOLLAR_TAG.match(sql, i)
    return match[0] if match else None


def _after_quoted(sql: str, start: int, *, backslash: bool) -> int:
    quote, i, n = sql[start], start + 1, len(sql)
    while i < n:
        if backslash and sql[i] == "\\":
            i += 2
        elif sql[i] != quote:
            i += 1
        elif i + 1 < n and sql[i + 1] == quote:
            i += 2
        else:
            return i + 1
    raise QueryRefused(
        "Cannot tell where a quoted string ends (check for a backslash before a quote)."
    )


def dialect_of(url: str) -> Dialect:
    engine = _engine(url)
    if engine not in ("postgres", "mysql", "sqlite"):
        scheme = url.split(":", 1)[0] if ":" in url else "(none)"
        raise DatabaseError(
            f"Unsupported database URL scheme {scheme!r}: voiceqa reads Postgres, MySQL and SQLite."
        )
    return engine  # type: ignore[return-value]


def check_host(
    url: str, *, deployed_confirmed: bool = False, environ: Mapping[str, str] = os.environ
) -> None:
    """Allow only loopback hosts and unix sockets, unless a deployed database was confirmed."""
    dialect = dialect_of(url)
    if dialect == "sqlite" or deployed_confirmed:
        return
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    if dialect == "postgres" and ("service" in query or environ.get("PGSERVICE")):
        raise HostNotAllowed(
            "A libpq service names the host, so voiceqa cannot tell it is local.",
            "Put the host in the URL instead of a service.",
        )
    hosts = list(_netloc_hosts(parts.netloc))
    for key in ("host", "hostaddr", "unix_socket"):
        hosts += [h for value in query.get(key, []) for h in value.split(",")]
    hosts = [h for h in hosts if h]
    if dialect == "postgres" and not hosts:
        # libpq falls back to these when the URL names no host.
        hosts = [
            h for var in ("PGHOST", "PGHOSTADDR") for h in environ.get(var, "").split(",") if h
        ]
    for host in hosts:
        if not _is_local(host):
            raise HostNotAllowed(
                f"{host} is not a local database host. voiceqa reads a deployed database only "
                "when the run chose it and you confirmed.",
                "Use the local database, or choose the deployed one when the run asks.",
            )


def _netloc_hosts(netloc: str) -> Iterator[str]:
    for entry in netloc.rpartition("@")[2].split(","):
        host = entry[1 : entry.find("]")] if entry.startswith("[") else entry.partition(":")[0]
        yield unquote(host)


def _is_local(host: str) -> bool:
    if host.startswith(("/", "@")) or host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_url(entry: Database, project_dir: Path, environ: Mapping[str, str] = os.environ) -> str:
    """The entry's `url`, or `url_env` from the environment, then from the .env files."""
    if entry.url is not None:
        return entry.url
    name = entry.url_env or ""
    if environ.get(name):
        return environ[name]
    root = project_dir.resolve()
    for folder in [root, *_subdirs(root)]:
        for path in (folder / ".env.local", folder / ".env"):
            values = [value for var, value in _assignments(path, _ENV_LINE) if var == name]
            if values and values[-1]:
                return values[-1]
    raise DatabaseError(
        f"{name} is not set in the environment, nor in a .env.local or .env file in {root} "
        "or one folder down.",
        f"Set {name}, or point url_env in .voiceqa/profile.toml at the variable with the URL.",
    )


def scrub(message: str, url: str) -> str:
    """Remove the URL's password, and any other URL password or token, from `message`."""
    password = urlsplit(url).password
    for secret in {password, unquote(password or "")} - {None, ""}:
        message = message.replace(str(secret), REDACTED)
    message = _URL_PASSWORD.sub(rf"\1{REDACTED}@", message)
    return redact_text(message)


class ReadOnlyDatabase:
    """One database, read through read-only transactions with row and time limits."""

    def __init__(
        self,
        url: str,
        *,
        schema: str | None = None,
        deployed_confirmed: bool = False,
        max_rows: int = DEFAULT_MAX_ROWS,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        base_dir: Path | None = None,
        environ: Mapping[str, str] = os.environ,
    ) -> None:
        self.dialect = dialect_of(url)
        check_host(url, deployed_confirmed=deployed_confirmed, environ=environ)
        if schema is not None:
            if self.dialect != "postgres":
                raise DatabaseError(
                    "schema applies to Postgres only.",
                    "For MySQL name the database in the URL; for SQLite remove schema.",
                )
            if not _IDENTIFIER.fullmatch(schema):
                raise DatabaseError(
                    f"schema {schema!r} is not a plain identifier.",
                    "Use letters, digits and underscores, starting with a letter or underscore.",
                )
        if max_rows < 1 or timeout_s <= 0:
            raise ValueError("max_rows and timeout_s must be positive")
        self.schema = schema
        self.max_rows = max_rows
        self.timeout_ms = max(1, round(timeout_s * 1000))
        self.display_url = redact_url(url)
        self._url = url
        self._base_dir = base_dir or Path.cwd()
        self._engine: Engine | None = None

    @classmethod
    def from_profile(
        cls,
        entry: Database,
        project_dir: Path,
        *,
        deployed_confirmed: bool = False,
        environ: Mapping[str, str] = os.environ,
        max_rows: int = DEFAULT_MAX_ROWS,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> ReadOnlyDatabase:
        return cls(
            resolve_url(entry, project_dir, environ),
            schema=entry.db_schema,
            deployed_confirmed=deployed_confirmed,
            max_rows=max_rows,
            timeout_s=timeout_s,
            base_dir=project_dir,
            environ=environ,
        )

    def query(self, sql: str, params: Mapping[str, Any] | None = None) -> QueryResult:
        check_read_only(sql)
        return self._execute(sql, params)

    def ping(self) -> float:
        """Milliseconds for `SELECT 1`."""
        return self.query("SELECT 1")["elapsed_ms"]

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None

    def _connect_args(self) -> dict[str, Any]:
        if self.dialect == "postgres":
            return {
                "options": "-c default_transaction_read_only=on "
                f"-c statement_timeout={self.timeout_ms}",
                "connect_timeout": CONNECT_TIMEOUT_S,
            }
        if self.dialect == "mysql":
            return {
                "init_command": "SET SESSION TRANSACTION READ ONLY",
                "connect_timeout": CONNECT_TIMEOUT_S,
            }
        return {}

    def _setup_statements(self) -> list[str]:
        """Sent at the start of every transaction, before the query."""
        if self.dialect == "postgres":
            statements = [
                "SET TRANSACTION READ ONLY",
                f"SET LOCAL statement_timeout = {self.timeout_ms}",
            ]
            if self.schema:
                statements.append(f'SET LOCAL search_path TO "{self.schema}"')
            return statements
        if self.dialect == "mysql":
            if self._url.lower().startswith("mariadb"):
                timeout = f"SET SESSION max_statement_time = {self.timeout_ms / 1000}"
            else:
                timeout = f"SET SESSION max_execution_time = {self.timeout_ms}"
            return [timeout, "START TRANSACTION READ ONLY"]
        return ["PRAGMA query_only = ON"]

    def _engine_for(self) -> Engine:
        if self._engine is not None:
            return self._engine
        try:
            from sqlalchemy import create_engine
            from sqlalchemy.engine import make_url
            from sqlalchemy.exc import SQLAlchemyError
            from sqlalchemy.pool import NullPool
        except ImportError:
            raise DatabaseError(
                "Database access needs SQLAlchemy.", "pip install 'voiceqa[sql]'"
            ) from None
        if self.dialect == "sqlite":
            uri = f"file:{pathname2url(str(self._sqlite_path()))}?mode=ro"
            self._engine = create_engine(
                "sqlite://",
                creator=lambda: sqlite3.connect(uri, uri=True, check_same_thread=False),
                poolclass=NullPool,
            )
            return self._engine
        try:
            url = make_url(self._url)
            driver = "mariadb+pymysql" if url.drivername.startswith("mariadb") else None
            url = url.set(drivername=driver or _DRIVERS[self.dialect])
            self._engine = create_engine(url, poolclass=NullPool, connect_args=self._connect_args())
        except ImportError:
            extra = "postgres" if self.dialect == "postgres" else "mysql"
            raise DatabaseError(
                f"The {self.dialect} driver is not installed.", f"pip install 'voiceqa[{extra}]'"
            ) from None
        except (SQLAlchemyError, ValueError) as exc:
            raise DatabaseError(f"Invalid database URL: {scrub(str(exc), self._url)}") from None
        return self._engine

    def _sqlite_path(self) -> Path:
        scheme, _, rest = self._url.partition(":")
        rest = rest.split("?", 1)[0]
        if scheme.lower() == "file":
            raw = rest[2:] if rest.startswith("//") else rest
        else:
            raw = rest[3:] if rest.startswith("///") else ""
        if raw in ("", ":memory:"):
            raise DatabaseError("An in-memory SQLite database has nothing to read.")
        path = Path(unquote(raw))
        path = path if path.is_absolute() else self._base_dir / path
        if not path.is_file():
            raise DatabaseError(f"SQLite file not found: {path}")
        return path

    def _execute(self, sql: str, params: Mapping[str, Any] | None) -> QueryResult:
        """Run `sql` with no parser check; only `query` and tests call this."""
        from sqlalchemy import text
        from sqlalchemy.exc import SQLAlchemyError

        engine = self._engine_for()
        try:
            with engine.connect() as conn:
                try:
                    for statement in self._setup_statements():
                        conn.exec_driver_sql(statement)
                    start = time.perf_counter()
                    with self._sqlite_deadline(conn):
                        result = conn.execute(text(sql), dict(params or {}))
                        columns = list(result.keys()) if result.returns_rows else []
                        fetched = result.fetchmany(self.max_rows + 1) if columns else []
                    elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
                finally:
                    conn.rollback()
        except SQLAlchemyError as exc:
            raise DatabaseError(self._describe(exc)) from None
        secret = [is_secret_key(c) for c in columns]
        rows = [
            [REDACTED if hidden else _json_safe(v) for v, hidden in zip(row, secret, strict=True)]
            for row in fetched[: self.max_rows]
        ]
        return QueryResult(
            columns=columns,
            rows=rows,
            truncated=len(fetched) > self.max_rows,
            elapsed_ms=elapsed_ms,
        )

    @contextmanager
    def _sqlite_deadline(self, conn: Connection) -> Iterator[None]:
        # Postgres and MySQL enforce the limit on the server; SQLite needs a progress handler.
        if self.dialect != "sqlite":
            yield
            return
        raw: Any = conn.connection.driver_connection
        deadline = time.monotonic() + self.timeout_ms / 1000
        raw.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        try:
            yield
        finally:
            raw.set_progress_handler(None, 0)

    def _describe(self, exc: Exception) -> str:
        orig = getattr(exc, "orig", None)
        message = str(orig if orig is not None else exc).strip()
        if self.dialect == "sqlite" and message == "interrupted":
            message = f"Query stopped at the {self.timeout_ms / 1000:g} s time limit."
        return scrub(message, self._url)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | str):
        return redact_text(value) if isinstance(value, str) else value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            return str(value)
        if value == value.to_integral_value():
            return int(value)
        # A float only where it holds the value exactly; otherwise keep every digit.
        return float(value) if Decimal(repr(float(value))) == value else str(value)
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, bytes | bytearray | memoryview):
        return "\\x" + bytes(value).hex()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {
            str(k): REDACTED if is_secret_key(str(k)) else _json_safe(v) for k, v in value.items()
        }
    if isinstance(value, list | tuple | set | frozenset):
        return [_json_safe(v) for v in value]
    return str(value)


def check_database(cwd: Path, environ: Mapping[str, str] = os.environ) -> list[Check]:
    """One doctor check per database in the project profile; deployed hosts are not contacted."""
    # doctor imports this module, so these come in at call time.
    from voiceqa.doctor import PROFILE_FILE, Check
    from voiceqa.profile import ProfileError, load

    path = cwd / PROFILE_FILE
    if not path.exists():
        return []
    try:
        profile = load(path)
    except ProfileError:
        return []  # check_profile reports it
    checks = []
    for name, entry in profile.database.items():
        label = f"Database {name}"
        try:
            db = ReadOnlyDatabase.from_profile(entry, cwd, environ=environ)
        except HostNotAllowed as e:
            checks.append(Check(label, "warn", f"not contacted: {e}"))
            continue
        except DatabaseError as e:
            checks.append(Check(label, "fail", str(e), e.fix))
            continue
        try:
            elapsed = db.ping()
        except DatabaseError as e:
            fix = e.fix or f"Start the database, or check the URL in {entry.url_env or 'url'}."
            checks.append(Check(label, "fail", f"{db.display_url}: {e}", fix))
            continue
        finally:
            db.close()
        checks.append(Check(label, "ok", f"{db.display_url} answered read-only in {elapsed:g} ms"))
    return checks
