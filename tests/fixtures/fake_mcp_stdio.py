"""Fixture 领英 MCP server：真实 JSON-RPC 分发，供 stdio 子进程与 HTTP 端点复用。

- stdio：直接 `python fake_mcp_stdio.py` 起进程，逐行收发。
- HTTP：测试文件 import 本模块的 `dispatch`，塞进本地 http.server。
工具返回把收到的 arguments 回显到 `received`，供测试断言调用形状。
"""
from __future__ import annotations

import json
import os
import sys

SERVER_VERSION = "9.9.9"

TOOLS = [
    {"name": "get_easy_apply_form", "inputSchema": {"type": "object"}},
    {"name": "submit_easy_apply", "inputSchema": {"type": "object"}},
    {"name": "get_saved_jobs", "inputSchema": {"type": "object"}},
]

FORM = {
    "job_id": "4252026496",
    "apply": {"type": "easy_apply"},
    "form": {
        "complete": True,
        "steps": [{"fields": [
            {"label": "Email address", "type": "text", "required": True},
            {"label": "Are you authorized?", "type": "radio",
             "required": True, "options": ["Yes", "No"]},
        ]}],
    },
}


def _ok(rid, structured):
    return {"jsonrpc": "2.0", "id": rid, "result": {
        "structuredContent": structured,
        "content": [{"type": "text", "text": json.dumps(structured)}],
        "isError": False,
    }}


def dispatch(message: dict, applied_job: str | None = None) -> dict | None:
    if applied_job is None:
        applied_job = os.environ.get("FAKE_APPLIED_JOB", "")
    method = message.get("method")
    rid = message.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake-linkedin", "version": SERVER_VERSION},
        }}
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "get_easy_apply_form":
            return _ok(rid, {**FORM, "received": args})
        if name == "submit_easy_apply":
            return _ok(rid, {"submitted": True, "section_errors": [],
                             "received": args})
        if name == "get_saved_jobs":
            jobs = [{"job_id": applied_job}] if (args.get("stage") == "applied"
                                                 and applied_job) else []
            return _ok(rid, {"stage": args.get("stage"), "jobs": jobs,
                             "received": args})
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": f"unknown_method:{method}"}}


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        response = dispatch(json.loads(line))
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
