"""固定 allowlist 与 BOSS 七键信封映射（纯函数，无子进程）。"""
from __future__ import annotations

import re
from typing import Any

# source -> 唯一允许的写动作。未知 source 一律拒绝。
ALLOWED = {"boss": "apply", "linkedin": "submit_easy_apply"}

# security_id / job_id 注入闸：只允许 URL 安全字符。
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

BLOCKED_CODES = {"ACCOUNT_RISK", "ENVIRONMENT_RISK", "ENVIRONMENT_RISK_LOCKED", "RATE_LIMITED"}


def build_boss_argv(boss_bin: str, data_dir: str, security_id: str, job_id: str) -> list[str]:
    """argv 数组，绝不经过 shell。非法 id 抛 ValueError（不启动子进程）。"""
    for value in (security_id, job_id):
        if not ID_RE.match(value or ""):
            raise ValueError("invalid_job_id")
    return [boss_bin, "--json", "--data-dir", data_dir, "apply", security_id, job_id]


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
