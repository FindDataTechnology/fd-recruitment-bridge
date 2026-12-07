"""§8.6 限流/开关五条：60 秒第二次 / 当天第 21 次 / 批量 / write_enabled=false / 设备撤销。

全部本地：SQLite 临时库，无网络。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fd_recruitment_mcp import intents, store


def _job(job_id="j1", source="boss"):
    return {"job_id": job_id, "source": source, "source_job_id": None,
            "raw_hash": f"abc-{job_id}", "title": "Engineer",
            "company_display_name": "ACME",
            "created_at": "2026-12-06T00:00:00Z"}


def _ctx(**over):
    ctx = {"user_id": "u1", "device_id": "d1", "device_online": True,
           "write_enabled": True, "sources_enabled": ["boss", "linkedin"]}
    ctx.update(over)
    return ctx


def test_60s_second(tmp_path):
    """60 秒内第二次 → rate_limited。"""
    c = store.connect(str(tmp_path / "t.db"))
    store.upsert_job(c, _job())
    assert intents.create(c, "j1", "r", ctx=_ctx())["status"] == "ok"
    store.upsert_job(c, _job("j2"))
    got = intents.create(c, "j2", "r", ctx=_ctx())
    assert got["code"] == "rate_limited"


def test_21st_daily(tmp_path):
    """第 21 个新岗位（当天）→ daily_limit_reached。"""
    c = store.connect(str(tmp_path / "t.db"))
    old = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
    for i in range(20):
        store.upsert_job(c, _job(f"j{i}"))
        store.insert_intent(c, {
            "id": f"intent-{i}", "user_id": "u1", "device_id": "d1",
            "source": "boss", "job_id": f"j{i}", "resume_ref_hash": f"hash-{i}",
            "answers_hash": "a", "payload_hash": "p",
            "state": "awaiting_confirmation",
            "preview": json.dumps({"job_id": f"j{i}"}),
            "error_code": None, "result": None, "created_at": old})
    store.upsert_job(c, _job("j20"))
    got = intents.create(c, "j20", "r", ctx=_ctx())
    assert got["code"] == "daily_limit_reached"


def test_bulk(tmp_path):
    """批量创建多个岗位：同一用户 60 秒内只允许 1 个新意图。"""
    c = store.connect(str(tmp_path / "t.db"))
    store.upsert_job(c, _job("j0"))
    first = intents.create(c, "j0", "r", ctx=_ctx())
    assert first["status"] == "ok"
    store.upsert_job(c, _job("j1"))
    assert intents.create(c, "j1", "r", ctx=_ctx())["code"] == "rate_limited"


def test_write_disabled(tmp_path):
    """write_enabled=false → write_disabled，不消耗限流配额。"""
    c = store.connect(str(tmp_path / "t.db"))
    store.upsert_job(c, _job())
    got = intents.create(c, "j1", "r", ctx=_ctx(write_enabled=False))
    assert got["code"] == "write_disabled"


def test_device_revoked(tmp_path):
    """设备撤销（device_id=None）→ bridge_offline/device_not_paired。"""
    c = store.connect(str(tmp_path / "t.db"))
    store.upsert_job(c, _job())
    got = intents.create(c, "j1", "r", ctx=_ctx(device_id=None))
    assert got["code"] == "bridge_offline"
    assert got["detail"] == "device_not_paired"