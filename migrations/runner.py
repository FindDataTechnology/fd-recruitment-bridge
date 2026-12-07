#!/usr/bin/env python3
"""迁移 runner：发现、应用、回滚 migrations/*.sql。

up/down 用 sqlite3（标准库）执行——DDL 方言中立（IF NOT EXISTS / CHECK /
partial unique index / CURRENT_TIMESTAMP 均兼容），本 change 的 PG 执行面
随云端服务 change 接入（psycopg），届时只需换连接层。

用法：
    python3 migrations/runner.py check          # 校验 DDL 契约 + up/down 成对
    python3 migrations/runner.py up   --db PATH # 顺序应用未执行过的迁移
    python3 migrations/runner.py down --db PATH # 逆序回滚已应用的迁移
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent

# application_intent 必须有的列（tasks.md §2.1）
REQUIRED_COLUMNS = {
    "id", "user_id", "device_id", "source", "job_id", "resume_ref_hash",
    "answers_hash", "payload_hash", "state", "confirmation_jti", "lease_id",
    "lease_expires_at", "attempts", "outcome", "evidence_hash", "error_code",
    "created_at", "confirmed_at", "claimed_at", "finished_at",
}

LEDGER_DDL = (
    "CREATE TABLE IF NOT EXISTS _migrations (\n"
    "    name TEXT PRIMARY KEY,\n"
    "    applied_at TEXT NOT NULL DEFAULT (CURRENT_TIMESTAMP)\n"
    ")"
)


def discover_up() -> list[Path]:
    return sorted(p for p in MIGRATIONS_DIR.glob("*.sql")
                  if not p.name.endswith(".down.sql"))


def discover_down() -> dict[str, Path]:
    return {p.name[: -len(".down.sql")]: p
            for p in MIGRATIONS_DIR.glob("*.down.sql")}


def _column_names(sql: str) -> set[str]:
    # 列在 CREATE TABLE 体里以 4 空格缩进、行首列名起
    return set(re.findall(r"^\s{4}([A-Za-z_]\w*)\s+", sql, re.M))


def check_sql(path: Path) -> None:
    sql = path.read_text(encoding="utf-8")
    if "CREATE TABLE" not in sql.upper():
        raise AssertionError(f"{path.name}: 缺 CREATE TABLE")
    cols = _column_names(sql)
    missing = REQUIRED_COLUMNS - cols
    if missing:
        raise AssertionError(f"{path.name}: 缺列 {sorted(missing)}")
    if not re.search(r"WHERE\s+state\s+NOT\s+IN", sql, re.I):
        raise AssertionError(f"{path.name}: 缺非终态唯一约束")
    if sql.count("(") != sql.count(")"):
        raise AssertionError(f"{path.name}: 括号不配平")


def _apply(conn: sqlite3.Connection, sql: str, label: str) -> None:
    try:
        conn.executescript(sql)
    except sqlite3.Error as e:
        raise SystemExit(f"{label}: {e}") from e


def up(conn: sqlite3.Connection) -> None:
    _apply(conn, LEDGER_DDL, "ledger")
    applied = {r[0] for r in conn.execute("SELECT name FROM _migrations")}
    for p in discover_up():
        if p.name in applied:
            continue
        _apply(conn, p.read_text(encoding="utf-8"), p.name)
        conn.execute("INSERT INTO _migrations (name) VALUES (?)", (p.name,))
        conn.commit()
        print(f"up {p.name}")


def down(conn: sqlite3.Connection) -> None:
    applied = list(reversed(list(conn.execute(
        "SELECT name FROM _migrations ORDER BY name"))))
    downs = discover_down()
    for (name,) in applied:
        path = downs.get(name[: -len(".sql")])
        if path is None:
            raise SystemExit(f"{name}: 无对应 down 迁移")
        _apply(conn, path.read_text(encoding="utf-8"), name)
        conn.execute("DELETE FROM _migrations WHERE name = ?", (name,))
        conn.commit()
        print(f"down {name}")


def main() -> int:
    ap = argparse.ArgumentParser(description="迁移 runner（发现/校验/执行）")
    ap.add_argument("mode", choices=["check", "up", "down"])
    ap.add_argument("--db", default=":memory:",
                    help="sqlite 库路径（PG 执行面随云端服务 change 接入）")
    args = ap.parse_args()

    if args.mode == "check":
        ups = discover_up()
        if not ups:
            print("无迁移文件")
            return 0
        downs = discover_down()
        for p in ups:
            check_sql(p)
            if p.name[: -len(".sql")] not in downs:
                raise SystemExit(f"{p.name}: 缺对应 down 迁移")
            print(f"ok {p.name}")
        return 0

    conn = sqlite3.connect(args.db)
    try:
        if args.mode == "up":
            up(conn)
        else:
            down(conn)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())