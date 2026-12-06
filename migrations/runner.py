#!/usr/bin/env python3
"""迁移 runner 骨架：只发现与校验 migrations/*.sql，不执行 DDL。

up/down 执行面留给后续 change（openspec recruitment-local-executor §2 的云端实现），
本版刻意不连库：把迁移文件与 DDL 契约先钉死，再谈执行。

用法：
    python3 migrations/runner.py check
"""
from __future__ import annotations

import argparse
import re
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


def discover() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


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


def main() -> int:
    ap = argparse.ArgumentParser(description="迁移 runner 骨架（只校验，不执行）")
    ap.add_argument("mode", choices=["check"], help="check=校验迁移 DDL 契约")
    args = ap.parse_args()
    paths = discover()
    if not paths:
        print("无迁移文件")
        return 0
    for p in paths:
        check_sql(p)
        print(f"ok {p.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())