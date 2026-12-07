"""执行器运行时：claim -> 校验 -> 白名单派发 -> 结果回传。

本切片实现 BOSS 单命令；领英段（section 5）接入后替换 `_execute_linkedin`。
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Callable

from . import adapters
from .cloud import CloudClient, CloudError
from .linkedin_mcp import McpAuthError, McpError, McpToolError

BACKOFF = (1, 2, 5, 10, 30)


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _result(intent: dict, outcome: str, error_code: str | None, *,
            evidence: str = "", source_tool: str = "", source_tool_version: str = "") -> dict:
    return {
        "outcome": outcome,
        "error_code": error_code,
        "evidence_hash": hashlib.sha256(evidence.encode("utf-8")).hexdigest() if evidence else None,
        "source_tool": source_tool,
        "source_tool_version": source_tool_version,
        "executed_at": datetime.now(timezone.utc).isoformat(),
        "lease_id": intent.get("lease_id"),
    }


def _boss_read(argv: list[str], runner: Callable[..., Any]) -> tuple[dict | None, str | None]:
    """只读 BOSS 命令 -> (信封, 错误码)。"""
    try:
        proc = runner(argv, capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        return None, "tool_not_installed"
    except subprocess.TimeoutExpired:
        return None, "TIMEOUT"
    try:
        return adapters.parse_envelope(proc.stdout), None
    except ValueError:
        return None, "UNPARSEABLE"


def _execute_boss(intent: dict, *, boss_bin: str, data_dir: str,
                  runner: Callable[..., Any]) -> dict:
    # §4.2 预检：先跑 boss status，鉴权/风险锁直接停，不开 apply。
    status, err = _boss_read(adapters.boss_status_argv(boss_bin, data_dir), runner)
    if err:
        return _result(intent, "failed", err, source_tool="boss")
    reason = adapters.map_boss_precheck(status)
    if reason:
        outcome = "blocked" if reason == "blocked_risk" else "failed"
        return _result(intent, outcome, reason, source_tool="boss")
    # §4.7 attempts>0 重排前查已投，命中则不再 apply。
    if (intent.get("attempts") or 0) > 0:
        delivered, err = _boss_read(adapters.boss_deliver_argv(boss_bin, data_dir), runner)
        if err:
            return _result(intent, "failed", err, source_tool="boss")
        if intent.get("job_id") in adapters.delivered_job_ids(delivered):
            return _result(intent, "already_applied", None, source_tool="boss")
    try:
        argv = adapters.build_boss_argv(
            boss_bin, data_dir, intent.get("security_id", ""), intent.get("job_id", ""))
    except ValueError as e:
        return _result(intent, "failed", str(e), source_tool="boss")
    try:
        proc = runner(argv, capture_output=True, text=True, timeout=120)
    except FileNotFoundError:
        return _result(intent, "failed", "tool_not_installed", source_tool="boss")
    except subprocess.TimeoutExpired:
        return _result(intent, "unknown", "TIMEOUT", source_tool="boss")
    try:
        envelope = adapters.parse_envelope(proc.stdout)
    except ValueError:
        return _result(intent, "unknown", "UNPARSEABLE", source_tool="boss")
    outcome, error_code = adapters.map_boss_outcome(envelope)
    version = str(envelope.get("schema_version", ""))
    return _result(intent, outcome, error_code,
                   evidence=json.dumps(envelope, sort_keys=True),
                   source_tool="boss", source_tool_version=version)


def _execute_linkedin(intent: dict, *, adapter: Any) -> dict:
    """领英：预览 + Easy Apply 提交。adapter 为 None 时保持未接线。"""
    if adapter is None:
        return _result(intent, "failed", "tool_not_implemented", source_tool="linkedin")
    answers = (intent.get("payload") or {}).get("answers")
    try:
        outcome, error_code, evidence = adapter.execute(
            intent.get("job_id", ""), answers)
    except FileNotFoundError:
        return _result(intent, "failed", "tool_not_installed", source_tool="linkedin")
    except McpAuthError:
        return _result(intent, "failed", "auth_required", source_tool="linkedin")
    except McpToolError as e:
        return _result(intent, "unknown", "tool_error", source_tool="linkedin",
                       source_tool_version=adapter.version)
    except McpError:
        return _result(intent, "unknown", "transport_error", source_tool="linkedin",
                       source_tool_version=adapter.version)
    return _result(intent, outcome, error_code, evidence=evidence,
                   source_tool="linkedin", source_tool_version=adapter.version)


def execute_intent(intent: dict, *, device_id: str, boss_bin: str = "boss",
                   data_dir: str = "", runner: Callable[..., Any] = subprocess.run,
                   linkedin_adapter: Any = None) -> dict:
    """校验并执行一个已确认意图。任何校验失败都回传结构化结果，不启动子进程。"""
    if intent.get("device_id") != device_id:
        return _result(intent, "failed", "device_mismatch")
    source = intent.get("source")
    if source not in adapters.ALLOWED:
        return _result(intent, "failed", "unsupported_source")
    if not intent.get("confirmation_token"):
        return _result(intent, "failed", "confirmation_invalid")
    if intent.get("payload") is not None and \
            payload_hash(intent["payload"]) != intent.get("payload_hash"):
        return _result(intent, "failed", "confirmation_invalid")
    if source == "boss":
        return _execute_boss(intent, boss_bin=boss_bin, data_dir=data_dir, runner=runner)
    if source == "linkedin":
        return _execute_linkedin(intent, adapter=linkedin_adapter)
    return _result(intent, "failed", "tool_not_implemented", source_tool=source)


def run(*, client: CloudClient, device_id: str, once: bool = False,
        cooldown: float = 60.0, boss_bin: str = "boss", data_dir: str = "",
        runner: Callable[..., Any] = subprocess.run,
        linkedin_adapter: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic) -> int:
    """返回退出码：0 正常停止（含云端关写/--once/空转退出），2 错误。"""
    last_used: dict[str, float] = {}
    idle = 0
    while True:
        try:
            intent = client.claim()
        except CloudError as e:
            return 0 if e.code == "write_disabled" else 2
        if intent is None:
            if once:
                return 0
            sleep(BACKOFF[min(idle, len(BACKOFF) - 1)])
            idle += 1
            continue
        idle = 0
        source = intent.get("source", "")
        wait = cooldown - (clock() - last_used.get(source, -10**9))
        if wait > 0:
            sleep(wait)
        result = execute_intent(intent, device_id=device_id, boss_bin=boss_bin,
                                data_dir=data_dir, runner=runner,
                                linkedin_adapter=linkedin_adapter)
        try:
            client.report(intent["intent_id"], result)
        except CloudError as e:
            return 2
        last_used[source] = clock()
        if once:
            return 0
