"""固定 allowlist 与 BOSS 七键信封映射（纯函数，无子进程）。"""
from __future__ import annotations

import json
import re
from typing import Any

# source -> 唯一允许的写动作。未知 source 一律拒绝。
ALLOWED = {"boss": "apply", "linkedin": "submit_easy_apply"}

# security_id / job_id 注入闸：只允许 URL 安全字符。
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

BLOCKED_CODES = {"ACCOUNT_RISK", "ENVIRONMENT_RISK", "ENVIRONMENT_RISK_LOCKED", "RATE_LIMITED"}

# BOSS 七键信封；--delay 由本机配置决定，默认不传（用工具自身默认）。
ENVELOPE_KEYS = frozenset({"ok", "schema_version", "command", "data", "pagination", "error", "hints"})
DELAY_RANGE = (30, 60)


def build_boss_argv(boss_bin: str, data_dir: str, security_id: str, job_id: str,
                    *, delay: int | None = None) -> list[str]:
    """argv 数组，绝不经过 shell。非法 id 抛 ValueError（不启动子进程）。"""
    for value in (security_id, job_id):
        # fullmatch 而非 match：$ 在 match 下允许尾部换行混入 argv。
        if not ID_RE.fullmatch(value or ""):
            raise ValueError("invalid_job_id")
    argv = [boss_bin, "--json", "--data-dir", data_dir]
    if delay is not None:
        if not DELAY_RANGE[0] <= delay <= DELAY_RANGE[1]:
            raise ValueError("invalid_delay")
        argv += ["--delay", str(delay)]
    return argv + ["apply", security_id, job_id]


def boss_status_argv(boss_bin: str, data_dir: str) -> list[str]:
    """§4.2 本地预检命令；只读。"""
    return [boss_bin, "--json", "--data-dir", data_dir, "status"]


def boss_deliver_argv(boss_bin: str, data_dir: str) -> list[str]:
    """§4.7 重排前查已投；只读。"""
    return [boss_bin, "--json", "--data-dir", data_dir, "me", "--section", "deliver"]


def parse_envelope(raw: str | dict[str, Any]) -> dict[str, Any]:
    """§4.3 七键信封校验；缺键或坏 JSON 抛 ValueError，不返回半截结果。"""
    env = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(env, dict) or not ENVELOPE_KEYS.issubset(env):
        raise ValueError("invalid_envelope")
    return env


def map_boss_precheck(env: dict[str, Any]) -> str | None:
    """§4.2 status 信封 -> 停止原因（auth_required/blocked_risk），可继续返回 None。"""
    error = env.get("error") or {}
    code = error.get("code")
    if code in ("AUTH_REQUIRED", "AUTH_EXPIRED"):
        return "auth_required"
    if code == "ENVIRONMENT_RISK_LOCKED":
        return "blocked_risk"
    return None


def delivered_job_ids(env: dict[str, Any]) -> set[str]:
    """§4.7 从 deliver 信封取已投 job_id 集合。"""
    data = env.get("data") or {}
    items = data.get("delivered") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return set()
    return {str(i.get("job_id")) for i in items if isinstance(i, dict) and i.get("job_id")}


def map_boss_outcome(envelope: dict[str, Any]) -> tuple[str, str | None]:
    """七键信封 -> (outcome, error_code)。outcome 属于
    submitted/already_applied/blocked/unknown/failed。"""
    error = envelope.get("error") or {}
    code = error.get("code")
    data = envelope.get("data") or {}
    details = error.get("details") or {}
    if envelope.get("ok") is True:
        return "submitted", None
    if code == "ALREADY_APPLIED" or data.get("status") == "ALREADY_APPLIED":
        return "already_applied", None
    if code in BLOCKED_CODES:
        return "blocked", code
    if code == "ACTION_UNCONFIRMED" or details.get("replay_safe") is False:
        return "unknown", code or "ACTION_UNCONFIRMED"
    if code == "INVALID_PARAM":
        return "failed", code
    if code in ("AUTH_REQUIRED", "AUTH_EXPIRED"):
        return "failed", "auth_required"
    return "unknown", code or "UNKNOWN"
