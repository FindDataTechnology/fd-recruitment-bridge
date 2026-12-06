"""迁移骨架自检：migrations/001_application_intent.sql 存在且 DDL 契约满足 tasks.md §2.1。

PG 语法本地无解析器，改两重校验：DDL 契约断言（runner check）+ sqlite3
逐语句执行（类型名被当作任意类型接受，只验语法/结构）。
"""
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "migrations" / "001_application_intent.sql"
RUNNER = ROOT / "migrations" / "runner.py"

REQUIRED_COLUMNS = {
    "id", "user_id", "device_id", "source", "job_id", "resume_ref_hash",
    "answers_hash", "payload_hash", "state", "confirmation_jti", "lease_id",
    "lease_expires_at", "attempts", "outcome", "evidence_hash", "error_code",
    "created_at", "confirmed_at", "claimed_at", "finished_at",
}


def test_migration_sql_exists():
    assert SQL.is_file() and SQL.stat().st_size > 0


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


def test_sql_parses_in_sqlite():
    # PG 的 uuid/timestamptz 被当作任意类型名；只验语句结构与 CHECK/partial index
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SQL.read_text(encoding="utf-8"))
    finally:
        conn.close()


def test_runner_check_passes():
    r = subprocess.run([sys.executable, str(RUNNER), "check"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "ok 001_application_intent.sql" in r.stdout