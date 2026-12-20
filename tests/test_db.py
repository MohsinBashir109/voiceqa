import datetime as dt
import os
import sqlite3
import sys
import uuid
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from voiceqa import db as dbmod
from voiceqa.db import (
    DatabaseError,
    HostNotAllowed,
    QueryRefused,
    ReadOnlyDatabase,
    check_database,
    check_host,
    check_read_only,
    resolve_url,
    scrub,
)
from voiceqa.profile import Database
from voiceqa.redact import REDACTED

PASSWORD = "hunter2pw"


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    path = tmp_path / "shop.db"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, price NUMERIC, api_token TEXT)"
    )
    con.executemany(
        "INSERT INTO products VALUES (?, ?, ?, ?)",
        [(i, f"item {i}", i * 1.5, "tok") for i in range(1, 11)],
    )
    con.commit()
    con.close()
    return path


@pytest.fixture
def db(shop: Path) -> ReadOnlyDatabase:
    return ReadOnlyDatabase(f"sqlite:///{shop}")


def _count(shop: Path) -> int:
    con = sqlite3.connect(shop)
    try:
        return int(con.execute("SELECT count(*) FROM products").fetchone()[0])
    finally:
        con.close()


# Parser


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "  select * from products;  ",
        "SELECT 1; -- done",
        "(SELECT 1)",
        "WITH t AS (SELECT 1 AS x) SELECT x FROM t",
        "EXPLAIN SELECT * FROM products",
        "EXPLAIN ANALYZE SELECT 1",
        "SHOW search_path",
        "SELECT 'a; DELETE FROM t' AS s",
        'SELECT "update", "drop" FROM t',
        "SELECT `delete` FROM t",
        "SELECT 1 -- ; DROP TABLE t",
        "SELECT /* ; drop */ 1",
        "SELECT $$abc$$",
        "SELECT 'it''s'",
        "SELECT x::int FROM t WHERE y = $1",
        "SELECT user_update, replace(name, 'a', 'b') FROM t",
    ],
)
def test_parser_allows_single_reads(sql: str) -> None:
    check_read_only(sql)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("INSERT INTO t VALUES (1)", "got INSERT"),
        ("UPDATE t SET x = 1", "got UPDATE"),
        ("DELETE FROM t", "got DELETE"),
        ("CREATE TABLE t (x int)", "got CREATE"),
        ("ALTER TABLE t ADD y int", "got ALTER"),
        ("DROP TABLE t", "got DROP"),
        ("TRUNCATE t", "got TRUNCATE"),
        ("", "got nothing"),
        ("-- only a comment", "got nothing"),
        ("PRAGMA writable_schema = 1", "got PRAGMA"),
        ("SELECT 1; DROP TABLE t", "one statement"),
        ("SELECT 1; SELECT 2", "one statement"),
        ("WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d", "DELETE"),
        ("SELECT * INTO copy_t FROM t", "INTO"),
        ("EXPLAIN ANALYZE DELETE FROM t", "DELETE"),
        ("SELECT * FROM t FOR UPDATE", "UPDATE"),
        ("SELECT nextval('s')", "NEXTVAL"),
        ("SELECT dblink_exec('x', 'drop table t')", "DBLINK_EXEC"),
        ("SELECT pg_advisory_lock(1)", "PG_ADVISORY_LOCK"),
        ("SELECT * FROM t INTO OUTFILE '/tmp/x'", "INTO"),
        ("SELECT 1 /*! ; DROP TABLE t */", "executable comments"),
        ("SELECT 1--1; DROP TABLE t", "one statement"),
        # MySQL reads the backslash as an escape; Postgres does not; both readings are checked.
        (r"SELECT 'a\'; DROP TABLE t; --'", "one statement|quoted string"),
        (r"SELECT E'\'', 1; DROP TABLE t; --'", "one statement|quoted string"),
        ("SELECT $$; DROP TABLE t; $$", "one statement"),
        ("SELECT 'open", "quoted string"),
        ("SELECT /* open", "comment"),
        ("SELECT $x$ open", "dollar-quoted"),
    ],
)
def test_parser_refuses(sql: str, reason: str) -> None:
    with pytest.raises(QueryRefused, match=reason):
        check_read_only(sql)


# SQLite reads and limits


def test_sqlite_reads_with_params_and_redacts_secret_columns(db: ReadOnlyDatabase) -> None:
    result = db.query("SELECT id, name, price, api_token FROM products WHERE id = :id", {"id": 2})
    assert result["columns"] == ["id", "name", "price", "api_token"]
    assert result["rows"] == [[2, "item 2", 3, REDACTED]]
    assert result["truncated"] is False
    assert result["elapsed_ms"] >= 0


def test_row_limit_sets_truncated(shop: Path) -> None:
    limited = ReadOnlyDatabase(f"sqlite:///{shop}", max_rows=3)
    result = limited.query("SELECT id FROM products ORDER BY id")
    assert result["rows"] == [[1], [2], [3]]
    assert result["truncated"] is True
    exact = ReadOnlyDatabase(f"sqlite:///{shop}", max_rows=10).query("SELECT id FROM products")
    assert len(exact["rows"]) == 10
    assert exact["truncated"] is False


def test_sqlite_time_limit(shop: Path) -> None:
    slow = ReadOnlyDatabase(f"sqlite:///{shop}", timeout_s=0.05)
    forever = (
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c"
    )
    with pytest.raises(DatabaseError, match=r"0\.05 s time limit"):
        slow.query(forever)
    assert slow.query("SELECT 1")["rows"] == [[1]]


def test_ping_and_close(db: ReadOnlyDatabase) -> None:
    assert db.ping() >= 0
    db.close()
    db.close()
    assert db.ping() >= 0


def test_limits_must_be_positive(shop: Path) -> None:
    with pytest.raises(ValueError, match="positive"):
        ReadOnlyDatabase(f"sqlite:///{shop}", max_rows=0)
    with pytest.raises(ValueError, match="positive"):
        ReadOnlyDatabase(f"sqlite:///{shop}", timeout_s=0)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO products (name) VALUES ('x')",
        "UPDATE products SET name = 'x'",
        "DELETE FROM products",
        "CREATE TABLE extra (x int)",
        "DROP TABLE products",
        "SELECT 1; DELETE FROM products",
    ],
)
def test_sqlite_refuses_writes_without_the_parser(
    db: ReadOnlyDatabase, shop: Path, sql: str
) -> None:
    with pytest.raises(DatabaseError):
        db._execute(sql, None)
    assert _count(shop) == 10


def test_mode_ro_alone_refuses_writes(
    db: ReadOnlyDatabase, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "_setup_statements", list)
    with pytest.raises(DatabaseError, match="readonly"):
        db._execute("DELETE FROM products", None)
    assert _count(shop) == 10


def test_sqlite_paths(shop: Path, tmp_path: Path) -> None:
    relative = ReadOnlyDatabase("sqlite:///shop.db", base_dir=tmp_path)
    assert relative.query("SELECT count(*) FROM products")["rows"] == [[10]]
    prisma = ReadOnlyDatabase("file:./shop.db", base_dir=tmp_path)
    assert prisma.query("SELECT 1")["rows"] == [[1]]
    with pytest.raises(DatabaseError, match="in-memory"):
        ReadOnlyDatabase("sqlite://").query("SELECT 1")
    with pytest.raises(DatabaseError, match="not found"):
        ReadOnlyDatabase("sqlite:///missing.db", base_dir=tmp_path).query("SELECT 1")


def test_json_safe_values() -> None:
    safe = dbmod._json_safe
    assert safe(Decimal("10.50")) == 10.5
    assert safe(Decimal("3.00")) == 3
    assert safe(Decimal("12345678901234567.89")) == "12345678901234567.89"
    assert safe(Decimal("NaN")) == "NaN"
    assert safe(float("inf")) == "inf"
    assert safe(1.25) == 1.25
    assert safe(True) is True
    assert safe(None) is None
    assert safe(dt.date(2026, 1, 2)) == "2026-01-02"
    assert safe(dt.datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02T03:04:05"
    assert safe(dt.time(3, 4)) == "03:04:00"
    assert safe(dt.timedelta(minutes=1)) == 60.0
    assert safe(b"\x00\xff") == "\\x00ff"
    assert safe(memoryview(b"\x01")) == "\\x01"
    assert safe(uuid.UUID(int=1)) == "00000000-0000-0000-0000-000000000001"
    assert safe({"a": [1, (2, 3)], "password": "x"}) == {"a": [1, [2, 3]], "password": REDACTED}
    assert safe("Bearer abcdefghijkl") == f"Bearer {REDACTED}"
    assert safe(object()).startswith("<object")


# Host allow-list, schema, URL scheme


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://app@localhost/shop",
        "postgresql://app@127.0.0.1:5432/shop",
        "postgresql://app@[::1]:5432/shop",
        "postgresql:///shop?host=/var/run/postgresql",
        "postgresql://app@/shop",
        "postgresql://app@localhost:5432,127.0.0.2:5433/shop",
        "mysql://app@localhost/shop?unix_socket=/tmp/mysql.sock",
        "sqlite:////anywhere/shop.db",
    ],
)
def test_local_hosts_allowed(url: str) -> None:
    check_host(url, environ={})


@pytest.mark.parametrize(
    ("url", "environ"),
    [
        ("postgresql://app@db.example.com/shop", {}),
        ("postgresql://app@localhost,db.example.com/shop", {}),
        ("postgresql://app@localhost.example.com/shop", {}),
        ("postgresql:///shop?host=10.0.0.5", {}),
        ("postgresql://app@0.0.0.0/shop", {}),
        ("mysql://app@192.168.1.10/shop", {}),
        ("postgresql://app@/shop", {"PGHOST": "db.example.com"}),
        ("postgresql:///shop?service=prod", {}),
        ("postgresql://app@localhost/shop", {"PGSERVICE": "prod"}),
    ],
)
def test_other_hosts_refused(url: str, environ: dict[str, str]) -> None:
    with pytest.raises(HostNotAllowed) as refused:
        check_host(url, environ=environ)
    assert refused.value.fix


def test_deployed_host_refused_even_when_confirmed() -> None:
    with pytest.raises(TypeError):
        check_host("postgresql://app@db.example.com/shop", deployed_confirmed=True)  # type: ignore[call-arg]
    with pytest.raises(HostNotAllowed):
        check_host("postgresql://app@db.example.com/shop")


def test_pghost_ignored_when_url_names_host() -> None:
    check_host("postgresql://app@localhost/shop", environ={"PGHOST": "db.example.com"})


def test_constructor_refuses_remote_before_connecting() -> None:
    with pytest.raises(HostNotAllowed, match=r"db\.example\.com"):
        ReadOnlyDatabase(f"postgresql://app:{PASSWORD}@db.example.com/shop", environ={})


@pytest.mark.parametrize("url", ["mongodb://localhost/shop", "localhost/shop"])
def test_unsupported_scheme(url: str) -> None:
    with pytest.raises(DatabaseError, match="Unsupported"):
        ReadOnlyDatabase(url)


@pytest.mark.parametrize("schema", ["public", "tenant_1", "_x"])
def test_valid_schema(schema: str) -> None:
    pg = ReadOnlyDatabase("postgresql://app@localhost/shop", schema=schema, environ={})
    assert f'SET LOCAL search_path TO "{schema}"' in pg._setup_statements()


@pytest.mark.parametrize("schema", ["public; DROP TABLE t", '"x"', "1abc", "a" * 64, ""])
def test_invalid_schema(schema: str) -> None:
    with pytest.raises(DatabaseError, match="identifier"):
        ReadOnlyDatabase("postgresql://app@localhost/shop", schema=schema, environ={})


def test_schema_is_postgres_only(shop: Path) -> None:
    with pytest.raises(DatabaseError, match="Postgres only"):
        ReadOnlyDatabase(f"sqlite:///{shop}", schema="main")


# Postgres and MySQL with a fake engine: the SQL voiceqa sends, in order


class FakeResult:
    returns_rows = True

    def keys(self) -> list[str]:
        return ["n"]

    def fetchmany(self, size: int) -> list[tuple[int]]:
        return [(1,)]


class FakeConn:
    def __init__(self, log: list[str], fail: bool) -> None:
        self.log = log
        self.fail = fail

    def __enter__(self) -> "FakeConn":
        return self

    def __exit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        return None

    def exec_driver_sql(self, sql: str) -> None:
        self.log.append(sql)

    def execute(self, clause: Any, params: dict[str, Any]) -> FakeResult:
        self.log.append(str(clause))
        if self.fail:
            orig = Exception(
                f"connection to postgresql://app:{PASSWORD}@localhost/shop failed: "
                f"password {PASSWORD} rejected"
            )
            raise OperationalError("SELECT 1", {}, orig)
        return FakeResult()

    def rollback(self) -> None:
        self.log.append("ROLLBACK")


class FakeEngine:
    def __init__(self, fail: bool = False) -> None:
        self.log: list[str] = []
        self.fail = fail

    def connect(self) -> FakeConn:
        return FakeConn(self.log, self.fail)

    def dispose(self) -> None:
        pass


def _faked(url: str, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> FakeEngine:
    database = ReadOnlyDatabase(url, environ={}, **kwargs)
    engine = FakeEngine()
    monkeypatch.setattr(database, "_engine", engine)
    assert database.query("SELECT 1")["rows"] == [[1]]
    return engine


def test_postgres_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _faked("postgresql://app@localhost/shop", monkeypatch, schema="public", timeout_s=2)
    assert engine.log == [
        "SET TRANSACTION READ ONLY",
        "SET LOCAL statement_timeout = 2000",
        'SET LOCAL search_path TO "public"',
        "SELECT 1",
        "ROLLBACK",
    ]


def test_mysql_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _faked("mysql://app@localhost/shop", monkeypatch)
    assert engine.log == [
        "SET SESSION max_execution_time = 10000",
        "START TRANSACTION READ ONLY",
        "SELECT 1",
        "ROLLBACK",
    ]
    mariadb = _faked("mariadb://app@localhost/shop", monkeypatch, timeout_s=2.5)
    assert mariadb.log[0] == "SET SESSION max_statement_time = 2.5"


def test_rollback_and_redaction_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    database = ReadOnlyDatabase(f"postgresql://app:{PASSWORD}@localhost/shop", environ={})
    engine = FakeEngine(fail=True)
    monkeypatch.setattr(database, "_engine", engine)
    with pytest.raises(DatabaseError) as failed:
        database.query("SELECT 1")
    assert engine.log[-1] == "ROLLBACK"
    assert PASSWORD not in str(failed.value)
    assert REDACTED in str(failed.value)
    assert PASSWORD not in database.display_url


def _capture_create_engine(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake_create_engine(url: Any, **kwargs: Any) -> str:
        seen.update(kwargs, url=url)
        return "engine"

    monkeypatch.setattr("sqlalchemy.create_engine", fake_create_engine)
    return seen


@pytest.mark.parametrize(
    ("url", "driver"),
    [
        ("postgres://app@localhost/shop", "postgresql+psycopg"),
        ("postgresql+asyncpg://app@localhost/shop", "postgresql+psycopg"),
        ("mysql://app@localhost/shop", "mysql+pymysql"),
        ("mariadb://app@localhost/shop", "mariadb+pymysql"),
    ],
)
def test_engine_driver_and_connect_args(
    url: str, driver: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture_create_engine(monkeypatch)
    ReadOnlyDatabase(url, environ={})._engine_for()
    assert seen["url"].drivername == driver
    assert seen["poolclass"] is NullPool
    args = seen["connect_args"]
    if driver.startswith("postgresql"):
        assert "default_transaction_read_only=on" in args["options"]
        assert "statement_timeout=10000" in args["options"]
    else:
        assert args["init_command"] == "SET SESSION TRANSACTION READ ONLY"


def test_missing_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_driver(url: Any, **kwargs: Any) -> None:
        raise ImportError("No module named 'psycopg'")

    monkeypatch.setattr("sqlalchemy.create_engine", no_driver)
    with pytest.raises(DatabaseError) as missing:
        ReadOnlyDatabase("postgresql://app@localhost/shop", environ={})._engine_for()
    assert missing.value.fix == "pip install 'voiceqa[postgres]'"


def test_missing_sqlalchemy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sqlalchemy", None)
    with pytest.raises(DatabaseError) as missing:
        ReadOnlyDatabase("postgresql://app@localhost/shop", environ={})._engine_for()
    assert missing.value.fix == "pip install 'voiceqa[sql]'"


def test_invalid_url_is_redacted() -> None:
    bad = ReadOnlyDatabase(f"postgresql://app:{PASSWORD}@localhost:notaport/shop", environ={})
    with pytest.raises(DatabaseError, match="Invalid database URL") as failed:
        bad._engine_for()
    assert PASSWORD not in str(failed.value)


def test_scrub() -> None:
    url = "postgresql://app:p%40ss@localhost/shop"
    message = (
        "p%40ss and p@ss leaked; mysql://root:other@db/x also; Authorization: Bearer abcdefghijkl"
    )
    cleaned = scrub(message, url)
    assert "p@ss" not in cleaned
    assert "p%40ss" not in cleaned
    assert "other" not in cleaned
    assert "abcdefghijkl" not in cleaned
    assert scrub("plain", "postgresql://app@localhost/shop") == "plain"


# URL from the profile


def test_resolve_url_sources(tmp_path: Path) -> None:
    entry = Database(url_env="SHOP_DB_URL")
    assert resolve_url(Database(url="sqlite:///x.db"), tmp_path, {}) == "sqlite:///x.db"
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / ".env").write_text("SHOP_DB_URL=postgresql://app@localhost/sub\n")
    assert resolve_url(entry, tmp_path, {}) == "postgresql://app@localhost/sub"
    (tmp_path / ".env").write_text('SHOP_DB_URL="postgresql://app@localhost/a"\nSHOP_DB_URL=b\n')
    assert resolve_url(entry, tmp_path, {}) == "b"
    (tmp_path / ".env.local").write_text("export SHOP_DB_URL=postgresql://app@localhost/local\n")
    assert resolve_url(entry, tmp_path, {}) == "postgresql://app@localhost/local"
    assert resolve_url(entry, tmp_path, {"SHOP_DB_URL": "from-env"}) == "from-env"


def test_resolve_url_missing(tmp_path: Path) -> None:
    with pytest.raises(DatabaseError, match="SHOP_DB_URL is not set") as missing:
        resolve_url(Database(url_env="SHOP_DB_URL"), tmp_path, {})
    assert "url_env" in missing.value.fix


def test_from_profile(shop: Path, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SHOP_DB_URL=sqlite:///shop.db\n")
    database = ReadOnlyDatabase.from_profile(Database(url_env="SHOP_DB_URL"), tmp_path, environ={})
    assert database.query("SELECT count(*) AS n FROM products")["rows"] == [[10]]


# Doctor check


def _profile(root: Path, body: str) -> None:
    (root / ".voiceqa").mkdir(exist_ok=True)
    (root / ".voiceqa" / "profile.toml").write_text(f'[project]\nname = "shop"\n{body}')


def test_check_database(shop: Path, tmp_path: Path) -> None:
    assert check_database(tmp_path, {}) == []
    _profile(tmp_path, '[database.local]\nurl_env = "SHOP_DB_URL"\n')
    missing = check_database(tmp_path, {})
    assert [(c.name, c.status) for c in missing] == [("Database local", "fail")]
    assert missing[0].fix

    ok = check_database(tmp_path, {"SHOP_DB_URL": "sqlite:///shop.db"})
    assert ok[0].status == "ok"
    assert "answered read-only" in ok[0].detail

    remote = check_database(
        tmp_path, {"SHOP_DB_URL": f"postgresql://a:{PASSWORD}@db.example.com/x"}
    )
    assert remote[0].status == "warn"
    assert "not contacted" in remote[0].detail

    gone = check_database(tmp_path, {"SHOP_DB_URL": "sqlite:///gone.db"})
    assert gone[0].status == "fail"
    assert "SHOP_DB_URL" in gone[0].fix


def test_check_database_skips_broken_profile(tmp_path: Path) -> None:
    _profile(tmp_path, "[database.local]\nnope = 1\n")
    assert check_database(tmp_path, {}) == []


# Live: a real Postgres, only when VOICEQA_TEST_PG_URL is set


@pytest.mark.live
@pytest.mark.skipif(not os.environ.get("VOICEQA_TEST_PG_URL"), reason="VOICEQA_TEST_PG_URL unset")
def test_postgres_live_read_only() -> None:
    database = ReadOnlyDatabase(os.environ["VOICEQA_TEST_PG_URL"])
    try:
        assert database.query("SELECT 1 AS one")["rows"] == [[1]]
        with pytest.raises(DatabaseError, match="read-only transaction"):
            database._execute("CREATE TEMP TABLE voiceqa_probe (x int)", None)
    finally:
        database.close()
