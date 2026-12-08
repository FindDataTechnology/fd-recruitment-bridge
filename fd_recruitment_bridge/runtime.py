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
from .lease import LeaseGuard
from .linkedin_mcp import McpError
from .logging import get_logger, setup_logging

BACKOFF = (1, 2, 5, 10, 30)

# §8.5 intake 拒付：凭据 / 原始简历文件类键名不得进入意图；仅允许 `resume_ref` 别名。
FORBIDDEN_INTAKE_FIELDS = frozenset({
    "cookie", "cookies", "session_token", "access_token", "refresh_token",
    "auth_token", "password", "passwd", "secret", "resume_file",
    "resume_path", "resume_content", "file_path", "upload",
})


def _forbidden_intake_field(container: Any) -> str | None:
    """返回容器内首个违禁键名（只判键名、不判值）；非 dict 或无违禁返回 None。"""
    if not isinstance(container, dict):
        return None
    for key in container:
        if isinstance(key, str) and key.lower() in FORBIDDEN_INTAKE_FIELDS:
            return key
    return None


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


def _execute_linkedin(intent: dict, *, linkedin_client_factory: Callable,
                      sleep: Callable[[float], None],
                      clock: Callable[[], float],
                      last_used: dict[str, float]) -> dict:
    """执行领英投递意图。

    流程：
    1. 创建 MCP 客户端（支持 stdio/HTTP）
    2. 获取工具版本（serverInfo.version）
    3. 调用 get_easy_apply_form 获取表单
    4. 根据表单和 saved_job 判断是否可提交（apply.type=external/applied/closed/incomplete）
    5. 若可提交，调用 submit_easy_apply（answers 按 label、follow_company=false、confirm_submit=true）
    6. 映射结果并返回
    """
    import asyncio

    job_id = intent.get("job_id", "")
    if not job_id:
        return _result(intent, "failed", "invalid_job_id", source_tool="linkedin")

    # 领英频率冷却（§5.6）：同一来源 60 秒冷却
    wait = 60.0 - (clock() - last_used.get("linkedin", -10**9))
    if wait > 0:
        sleep(wait)

    # 从 intent payload 获取 MCP 配置
    payload = intent.get("payload") or {}
    mcp_config = payload.get("linkedin_mcp") or {}
    transport = mcp_config.get("transport", "http")  # "stdio" 或 "http"
    endpoint = mcp_config.get("endpoint", "http://127.0.0.1:8000/mcp")
    token_file = mcp_config.get("token_file")

    async def _run():
        async with linkedin_client_factory(transport, endpoint, token_file) as client:
            # 获取版本
            init_result = await client.initialize()
            version = str(init_result.get("serverInfo", {}).get("version", ""))

            # 获取表单
            form_response = await client.get_easy_apply_form(job_id)
            form_info = adapters.map_get_easy_apply_form(form_response)

            # 核对 saved_job（§5.6）
            saved_jobs = await client.get_saved_jobs(stage="applied")
            saved_job = None
            for j in saved_jobs:
                if j.get("job_id") == job_id or j.get("source_job_id") == job_id:
                    saved_job = j
                    break

            # 判断是否可提交
            precheck_outcome, precheck_error = adapters.map_linkedin_form_outcome(form_info, saved_job)
            if precheck_outcome != "ok":
                return _result(intent, precheck_outcome, precheck_error,
                               source_tool="linkedin-mcp-server", source_tool_version=version)

            # 构造提交参数（answers 按 label，已由前端组装）
            user_answers = payload.get("answers") or {}
            submit_args = adapters.build_submit_easy_apply_args(job_id, user_answers)

            # 写工具白名单校验（§5.5）
            adapters.assert_linkedin_write_allowed("submit_easy_apply")

            # 提交
            submit_response = await client.submit_easy_apply(**submit_args)
            outcome, error_code = adapters.map_linkedin_submit_outcome(submit_response)
            evidence = json.dumps(submit_response, sort_keys=True, ensure_ascii=False)
            return _result(intent, outcome, error_code,
                           evidence=evidence,
                           source_tool="linkedin-mcp-server", source_tool_version=version)

    try:
        return asyncio.run(_run())
    except FileNotFoundError:
        return _result(intent, "failed", "tool_not_installed", source_tool="linkedin")
    except PermissionError as e:
        return _result(intent, "failed", f"token_file_error: {e}", source_tool="linkedin")
    except McpError as e:
        # §8.5 领英 MCP 错误码直通（McpAuthError 子类 code=auth_required）
        return _result(intent, "failed", str(e.code), source_tool="linkedin")
    except RuntimeError as e:
        return _result(intent, "failed", f"mcp_error: {e}", source_tool="linkedin")
    except Exception as e:
        return _result(intent, "unknown", f"EXCEPTION: {type(e).__name__}", source_tool="linkedin")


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
    forbidden = _forbidden_intake_field(intent)
    if forbidden:
        return "forbidden_intake_field"
    payload = intent.get("payload")
    if isinstance(payload, dict):
        forbidden = _forbidden_intake_field(payload)
        if forbidden:
            return "forbidden_intake_field"
        answers = payload.get("answers")
        if isinstance(answers, dict):
            forbidden = _forbidden_intake_field(answers)
            if forbidden:
                return "forbidden_intake_field"
    if not intent.get("confirmation_token"):
        return "confirmation_invalid"
    if intent.get("payload") is not None and \
            payload_hash(intent["payload"]) != intent.get("payload_hash"):
        return "confirmation_invalid"
    return None


def execute_intent(intent: dict, *, device_id: str, boss_bin: str = "boss",
                   data_dir: str = "", runner: Callable[..., Any] = subprocess.run,
                   token_gate: Callable[[], bool] | None = None,
                   linkedin_client_factory: Callable | None = None,
                   sleep: Callable[[float], None] = time.sleep,
                   clock: Callable[[], float] = time.monotonic,
                   last_used: dict[str, float] | None = None) -> dict:
    """校验并执行一个已确认意图。任何校验失败都回传结构化结果，不启动子进程。"""
    err = validate_intent(intent, device_id=device_id, token_gate=token_gate)
    if err:
        return _result(intent, "failed", err)
    if intent.get("source") == "boss":
        return _execute_boss(intent, boss_bin=boss_bin, data_dir=data_dir, runner=runner)
    if intent.get("source") == "linkedin":
        if linkedin_client_factory is None:
            return _result(intent, "failed", "linkedin_client_factory_required", source_tool="linkedin")
        return _execute_linkedin(
            intent,
            linkedin_client_factory=linkedin_client_factory,
            sleep=sleep,
            clock=clock,
            last_used=last_used or {})
    return _result(intent, "failed", "tool_not_implemented", source_tool=intent.get("source"))


def run(*, client: CloudClient, device_id: str, once: bool = False,
        cooldown: float = 60.0, boss_bin: str = "boss", data_dir: str = "",
        runner: Callable[..., Any] = subprocess.run,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        stop: Callable[[], bool] | None = None,
        token_gate: Callable[[], bool] | None = None,
        linkedin_client_factory: Callable | None = None) -> int:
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
        if stop and stop():
            logger.info("bridge_stop_signal")
            return 0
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

        # 启动租约心跳
        lease_id = intent.get("lease_id")
        guard = LeaseGuard(client.heartbeat) if lease_id else None
        if guard:
            guard.start(intent["intent_id"], lease_id)

        result = execute_intent(
            intent, device_id=device_id, boss_bin=boss_bin,
            data_dir=data_dir, runner=runner, token_gate=token_gate,
            linkedin_client_factory=linkedin_client_factory, sleep=sleep,
            clock=clock, last_used=last_used)

        # 停止租约心跳
        if guard:
            guard.stop()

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
