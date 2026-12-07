"""执行器运行时：claim -> 校验 -> 白名单派发 -> 结果回传。

本切片实现 BOSS 单命令；领英段（section 5）接入后替换 `_execute_linkedin`。
"""
from __future__ import annotations

import hashlib
import json
import signal
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Callable

from . import adapters
from .cloud import CloudClient, CloudError

BACKOFF = (1, 2, 5, 10, 30)
POLL_TIMEOUT = 25.0
REQUIRED_INTENT_FIELDS = ("intent_id", "device_id", "source", "confirmation_token",
                          "payload_hash", "lease_id")


def valid_intent(intent: object) -> bool:
    """结构校验：必填字段齐备且为字符串；与 pairing 一致，纯判定不碰 I/O。"""
    return isinstance(intent, dict) and all(
        isinstance(intent.get(key), str) for key in REQUIRED_INTENT_FIELDS
    ) and ("payload" not in intent or isinstance(intent["payload"], dict))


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


def execute_intent(intent: dict, *, device_id: str, boss_bin: str = "boss",
                   data_dir: str = "", runner: Callable[..., Any] = subprocess.run) -> dict:
    """校验并执行一个已确认意图。任何校验失败都回传结构化结果，不启动子进程。"""
    if not valid_intent(intent):
        return _result(intent, "failed", "invalid_intent")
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
    return _result(intent, "failed", "tool_not_implemented", source_tool=source)


class _StopFlag:
    """SIGINT/SIGTERM 只置位，不在系统调用中打断当前轮。"""

    def __init__(self) -> None:
        self.stopping = False

    def __call__(self, _signum: int, _frame: object) -> None:
        self.stopping = True


def run(*, client: CloudClient, device_id: str, once: bool = False,
        cooldown: float = 60.0, boss_bin: str = "boss", data_dir: str = "",
        runner: Callable[..., Any] = subprocess.run,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic) -> int:
    """返回退出码：0 正常停止（含信号/关写/--once/空转退出），2 错误。"""
    last_used: dict[str, float] = {}
    idle = 0
    stop = _StopFlag()
    previous: dict[int, Any] = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[sig] = signal.signal(sig, stop)
        except ValueError:  # 非主线程无法装信号处理器
            pass
    try:
        while not stop.stopping:
            try:
                intent = client.claim(timeout=POLL_TIMEOUT)
            except CloudError as e:
                return 0 if e.code == "write_disabled" else 2
            if intent is None:
                if once or stop.stopping:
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
                                    data_dir=data_dir, runner=runner)
            try:
                client.report(intent.get("intent_id", ""), result)
            except CloudError as e:
                return 2
            last_used[source] = clock()
            if once:
                return 0
        return 0
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
