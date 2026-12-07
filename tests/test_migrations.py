"""迁移自检：migrations/001_application_intent.sql 满足 tasks.md §2.1。

验证面：DDL 契约（runner check）+ sqlite3 逐语句执行（up）、down 回滚、
非终态同键重复插入被拒（CHECK/partial unique index 语义）。
"""
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "migrations" / "001_application_intent.sql"
DOWN = ROOT / "migrations" / "001_application_intent.down.sql"
RUNNER = ROOT / "migrations" / "runner.py"

REQUIRED_COLUMNS = {
    "id", "user_id", "device_id", "source", "job_id", "resume_ref_hash",
    "answers_hash", "payload_hash", "state", "confirmation_jti", "lease_id",
    "lease_expires_at", "attempts", "outcome", "evidence_hash", "error_code",
    "created_at", "confirmed_at", "claimed_at", "finished_at",
}

KEY = ("u1", "boss", "job-1", "resume-hash-1")


def _db():
    return sqlite3.connect(":memory:")


def test_migration_sql_exists():
    assert SQL.is_file() and SQL.stat().st_size > 0
    assert DOWN.is_file() and DOWN.stat().st_size > 0


def test_required_columns():
    sql = SQL.read_text(encoding="utf-8")
    cols = set(line.split()[0] for line in sql.splitlines()
               if line.startswith("    ") and line.split())
    missing = REQUIRED_COLUMNS - cols
    assert not missing, f"缺列 {sorted(missing)}"


def test_partial_unique_index():
    sql = SQL.read_text(encoding="utf-8")
    assert "CREATE UNIQUE INDEX" in sql
    assert "WHERE state NOT IN" in sql


def _insert(conn, key=KEY, state="queued"):
    conn.execute(
        "INSERT INTO application_intent "
        "(id, user_id, source, job_id, resume_ref_hash, answers_hash, "
        "payload_hash, state, created_at) VALUES (?,?,?,?,?,?,?,?, datetime('now'))",
        (f"id-{conn.total_changes}",) + key + ("ah", "ph", state),
    )


def test_up_creates_table():
    conn = _db()
    try:
        conn.executescript(SQL.read_text(encoding="utf-8"))
        names = {r[1] for r in conn.execute(
            "PRAGMA table_info(application_intent)")}
        assert REQUIRED_COLUMNS <= names
    finally:
        conn.close()


def test_down_drops_table():
    conn = _db()
    try:
        conn.executescript(SQL.read_text(encoding="utf-8"))
        assert conn.execute(
            "SELECT count(*) FROM application_intent").fetchone()[0] == 0
        conn.executescript(DOWN.read_text(encoding="utf-8"))
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE name='application_intent'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_duplicate_non_terminal_rejected():
    conn = _db()
    try:
        conn.executescript(SQL.read_text(encoding="utf-8"))
        _insert(conn, state="queued")
        try:
            _insert(conn, state="queued")
            raise AssertionError("同键非终态重复插入未被拒")
        except sqlite3.IntegrityError:
            pass  # partial unique index 生效
    finally:
        conn.close()


def test_duplicate_after_terminal_allowed():
    conn = _db()
    try:
        conn.executescript(SQL.read_text(encoding="utf-8"))
        _insert(conn, state="succeeded")
        _insert(conn, state="queued")  # 终态后同键可再开新意图
    finally:
        conn.close()


def test_distinct_key_allowed():
    conn = _db()
    try:
        conn.executescript(SQL.read_text(encoding="utf-8"))
        _insert(conn, key=("u1", "boss", "job-1", "resume-hash-1"), state="queued")
        _insert(conn, key=("u1", "boss", "job-2", "resume-hash-2"), state="queued")
    finally:
        conn.close()


def test_runner_check_passes():
    r = subprocess.run([sys.executable, str(RUNNER), "check"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "ok 001_application_intent.sql" in r.stdout


def test_runner_up_down_roundtrip(tmp_path):
    db = tmp_path / "mig.db"
    r = subprocess.run(
        [sys.executable, str(RUNNER), "up", "--db", str(db)],
        capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "up 001_application_intent.sql" in r.stdout
    conn = sqlite3.connect(db)
    try:
        assert {n for (n,) in conn.execute(
            "SELECT name FROM _migrations")} == {"001_application_intent.sql"}
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master "
            "WHERE name='application_intent'").fetchone()[0] == 1
    finally:
        conn.close()
    # 幂等：重复 up 不报错、不重复登记
    r = subprocess.run(
        [sys.executable, str(RUNNER), "up", "--db", str(db)],
        capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    conn = sqlite3.connect(db)
    try:
        assert {n for (n,) in conn.execute(
            "SELECT name FROM _migrations")} == {"001_application_intent.sql"}
    finally:
        conn.close()
    # down 回滚并清账
    r = subprocess.run(
        [sys.executable, str(RUNNER), "down", "--db", str(db)],
        capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master "
            "WHERE name='application_intent'").fetchone()[0] == 0
        assert {n for (n,) in conn.execute(
            "SELECT name FROM _migrations")} == set()
    finally:
        conn.close()