"""执行器运行时：claim -> 校验 -> 白名单派发 -> 结果回传。

本切片实现 BOSS 单命令；领英段（section 5）接入后替换 `_execute_linkedin`。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import signal
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from . import adapters
from .cloud import CloudClient, CloudError
from .logging import get_logger, setup_logging

BACKOFF = (1, 2, 5, 10, 30)


@contextlib.contextmanager
def signal_stop() -> Iterator[Callable[[], bool]]:
    """SIGINT/SIGTERM -> 置位停止标志，供 claim loop 干净退出；退出时恢复原 handler。"""
    flag = {"stop": False}

    def _on_signal(signum, _frame):
        flag["stop"] = True

    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    for sig in saved:
        signal.signal(sig, _on_signal)
    try:
        yield lambda: flag["stop"]
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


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


def _execute_boss(intent: dict, *, boss_bin: str, data_dir: str,
                  runner: Callable[..., Any]) -> dict:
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
        envelope = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return _result(intent, "unknown", "UNPARSEABLE", source_tool="boss")
    outcome, error_code = adapters.map_boss_outcome(envelope)
    version = str(envelope.get("schema_version", ""))
    return _result(intent, outcome, error_code,
                   evidence=json.dumps(envelope, sort_keys=True),
                   source_tool="boss", source_tool_version=version)


def validate_intent(intent: dict, *, device_id: str,
                    token_gate: Callable[[], bool] | None = None) -> str | None:
    """校验意图合法性。通过返回 None，失败返回错误码字符串。"""
    if intent.get("device_id") != device_id:
        return "device_mismatch"
    if token_gate is not None and not token_gate():
        return "device_revoked"
    source = intent.get("source")
    if source not in adapters.ALLOWED:
        return "unsupported_source"
    if not intent.get("confirmation_token"):
        return "confirmation_invalid"
    if intent.get("payload") is not None and \
            payload_hash(intent["payload"]) != intent.get("payload_hash"):
        return "confirmation_invalid"
    return None


def execute_intent(intent: dict, *, device_id: str, boss_bin: str = "boss",
                   data_dir: str = "", runner: Callable[..., Any] = subprocess.run,
                   token_gate: Callable[[], bool] | None = None) -> dict:
    """校验并执行一个已确认意图。任何校验失败都回传结构化结果，不启动子进程。"""
    err = validate_intent(intent, device_id=device_id, token_gate=token_gate)
    if err:
        return _result(intent, "failed", err)
    if intent.get("source") == "boss":
        return _execute_boss(intent, boss_bin=boss_bin, data_dir=data_dir, runner=runner)
    return _result(intent, "failed", "tool_not_implemented", source_tool=intent.get("source"))


def run(*, client: CloudClient, device_id: str, once: bool = False,
        cooldown: float = 60.0, boss_bin: str = "boss", data_dir: str = "",
        runner: Callable[..., Any] = subprocess.run,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        stop: Callable[[], bool] | None = None,
        token_gate: Callable[[], bool] | None = None) -> int:
    """返回退出码：0 正常停止（含云端关写/--once/空转退出/SIGINT），2 错误。"""
    # 初始化日志
    logger = setup_logging(data_dir)
    logger.info("bridge_start", extra={"device_id": device_id, "once": once})
    last_used: dict[str, float] = {}
    idle = 0
    while True:
        if stop and stop():
            logger.info("bridge_stop_signal")
            return 0
        try:
            intent = client.claim()
        except CloudError as e:
            logger.warning("claim_error", extra={"code": e.code, "status": e.status})
            return 0 if e.code == "write_disabled" else 2
        if intent is None:
            logger.debug("claim_idle", extra={"idle_count": idle})
            if once:
                logger.info("bridge_stop_once")
                return 0
            sleep(BACKOFF[min(idle, len(BACKOFF) - 1)])
            idle += 1
            continue
        idle = 0
        logger.info("claim_received", extra={"intent_id": intent.get("intent_id"), "source": intent.get("source")})
        source = intent.get("source", "")
        wait = cooldown - (clock() - last_used.get(source, -10**9))
        if wait > 0:
            logger.debug("cooldown_wait", extra={"source": source, "wait_seconds": wait})
            sleep(wait)
        result = execute_intent(intent, device_id=device_id, boss_bin=boss_bin,
                                data_dir=data_dir, runner=runner, token_gate=token_gate)
        logger.info("intent_executed", extra={"intent_id": intent.get("intent_id"),
                                               "outcome": result.get("outcome"),
                                               "error_code": result.get("error_code")})
        try:
            client.report(intent["intent_id"], result)
        except CloudError as e:
            logger.error("report_failed", extra={"intent_id": intent.get("intent_id"),
                                                  "code": e.code, "status": e.status})
            return 2
        logger.debug("report_success", extra={"intent_id": intent.get("intent_id")})
        last_used[source] = clock()
        if once:
            logger.info("bridge_stop_once")
            return 0
