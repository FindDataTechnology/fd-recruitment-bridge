"""固定 allowlist 与 BOSS/领英结果映射（纯函数，无子进程、无网络）。"""
from __future__ import annotations

import json
import re
from typing import Any, Iterator

# source -> 唯一允许的写动作。未知 source 一律拒绝。
ALLOWED = {"boss": "apply", "linkedin": "submit_easy_apply"}

# security_id / job_id 注入闸：只允许 URL 安全字符。
# BOSS 的 securityId 是长 base64url（可含 ~），不能按 64 字符短 ID 限制。
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SECURITY_ID_RE = re.compile(r"^[A-Za-z0-9_~-]{1,256}$")

# BOSS --delay 允许区间（秒）。
DELAY_RANGE = (30, 60)

# 七键信封：解码结果必须是这 7 个键的子集。
ENVELOPE_KEYS = frozenset({"ok","schema_version","command","data","pagination","error","hints"})

BLOCKED_CODES = {"ACCOUNT_RISK", "ENVIRONMENT_RISK", "ENVIRONMENT_RISK_LOCKED", "RATE_LIMITED"}

# 领英：只允许一个写工具，其余写动作一律拒绝（读工具如 get_saved_jobs 不受限）。
LINKEDIN_WRITE_TOOL = "submit_easy_apply"
LINKEDIN_ALLOWED_WRITE_TOOLS = frozenset({LINKEDIN_WRITE_TOOL})
LINKEDIN_FORBIDDEN_WRITE_TOOLS = frozenset({
    "save_job", "dismiss_job", "connect_with_person",
    "send_message", "reply_to_conversation", "archive_conversation",
})
LINKEDIN_REQUIRED_TOOLS = ("get_easy_apply_form", "submit_easy_apply", "get_saved_jobs")


class ToolNotAllowed(Exception):
    """试图调用白名单外的领英写工具。"""


def assert_linkedin_write_allowed(name: str) -> None:
    """写工具白名单闸：非 submit_easy_apply 一律抛错，绝不发请求。"""
    if name not in LINKEDIN_ALLOWED_WRITE_TOOLS:
        raise ToolNotAllowed(name)


def linkedin_form_view(form: dict[str, Any]) -> dict[str, Any]:
    """`get_easy_apply_form` 返回 -> 确认页字段视图。

    读 apply.type + form.steps[].fields[] + complete；只做映射，不推断取值。"""
    apply_ = form.get("apply") or {}
    formb = form.get("form") or {}
    complete = formb.get("complete", form.get("complete"))
    fields: list[dict[str, Any]] = []
    for step in formb.get("steps") or []:
        for f in step.get("fields") or []:
            fields.append({
                "label": f.get("label"),
                "type": f.get("type"),
                "required": bool(f.get("required")),
                "options": f.get("options") or [],
            })
    return {"apply_type": apply_.get("type") or "unknown",
            "fields": fields, "complete": complete is True}


def map_linkedin_preview(form: dict[str, Any]) -> tuple[str, str | None]:
    """创建意图时的表单预览 -> (outcome, error_code)。

    `ready` 表示可以进入确认并提交；其余是直接终态，不创建确认意图。"""
    view = linkedin_form_view(form)
    kind = view["apply_type"]
    if kind == "applied":
        return "already_applied", None
    if kind == "closed":
        return "closed", None
    if kind == "external":
        return "external_apply_not_supported", None
    if kind == "easy_apply" and view["complete"]:
        return "ready", None
    if not view["complete"]:
        return "needs_manual_review", "form_incomplete"
    return "needs_manual_review", "unknown_apply_type"


def map_linkedin_outcome(result: dict[str, Any]) -> tuple[str, str | None]:
    """`submit_easy_apply`（或表单）返回 -> (outcome, error_code)。

    submitted=true→submitted；submitted=false/section_errors→failed；
    apply.type=external→external_apply_not_supported；applied/closed→
    already_applied/closed；form.complete=false→needs_manual_review。"""
    if result.get("section_errors"):
        return "failed", "section_errors"
    kind = (result.get("apply") or {}).get("type")
    if kind == "external":
        return "external_apply_not_supported", None
    if kind == "applied":
        return "already_applied", None
    if kind == "closed":
        return "closed", None
    if result.get("submitted") is True:
        return "submitted", None
    form = result.get("form") or {}
    complete = form.get("complete", result.get("complete"))
    if complete is False:
        return "needs_manual_review", "form_incomplete"
    if result.get("submitted") is False:
        return "failed", "not_submitted"
    if kind == "unknown":
        return "needs_manual_review", "unknown_apply_type"
    return "unknown", "unrecognized_result"


def iter_saved_jobs(result: dict[str, Any] | list) -> Iterator[dict[str, Any]]:
    """`get_saved_jobs` 返回 -> 逐条岗位记录（容忍几种容器键）。"""
    if isinstance(result, list):
        items = result
    elif isinstance(result, dict):
        items = next((result[k] for k in ("jobs", "entries", "items", "saved_jobs")
                      if isinstance(result.get(k), list)), [])
    else:
        items = []
    for item in items:
        if isinstance(item, dict):
            yield item


def build_boss_argv(boss_bin: str, data_dir: str, security_id: str, job_id: str,
                    *, delay: int | None = None) -> list[str]:
    """argv 数组，绝不经过 shell。非法 id 抛 ValueError（不启动子进程）。"""
    # securityId 是长 base64url（可含 ~），job_id 仍是短 ID；两者都只放行
    # URL 安全字符。fullmatch 而非 match：$ 在 match 下允许尾部换行混入 argv。
    if not security_id or not SECURITY_ID_RE.fullmatch(security_id):
        raise ValueError("invalid_security_id")
    if not job_id or not ID_RE.fullmatch(job_id):
        raise ValueError("invalid_job_id")
    argv = [boss_bin, "--json", "--data-dir", data_dir]
    if delay is not None:
        if not DELAY_RANGE[0] <= delay <= DELAY_RANGE[1]:
            raise ValueError("invalid_delay")
        argv += ["--delay", str(delay)]
    return argv + ["apply", security_id, job_id]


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

