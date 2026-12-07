"""领英本地 MCP 客户端：stdio 与 streamable HTTP 两种 transport + 适配器。

只连本机 `linkedin-mcp-server`，只做两件事：读 `get_easy_apply_form`、
写 `submit_easy_apply`（外加只读 `get_saved_jobs` 核对已投）。写工具白名单在
`adapters.py` 里，本模块的调用路径绝不碰白名单外的写工具。

协议：JSON-RPC 2.0 over MCP。stdio 用换行分隔的 JSON；streamable HTTP 用 POST，
响应可能是 `application/json` 或 `text/event-stream`（SSE）。仅用标准库。
"""
from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Protocol

from . import __version__, adapters

PROTOCOL_VERSION = "2025-03-26"
CLIENT_NAME = "fd-recruitment-bridge"


class McpError(Exception):
    """传输层或 JSON-RPC 层失败。"""

    def __init__(self, code: Any, message: str = "", data: Any = None):
        super().__init__(message or str(code))
        self.code = code
        self.message = message
        self.data = data


class McpAuthError(McpError):
    """HTTP 401/403 或工具返回认证错误 -> auth_required。"""

    def __init__(self, message: str = "auth_required"):
        super().__init__("auth_required", message)


class McpToolError(McpError):
    """tools/call 返回 isError=true。"""


class Transport(Protocol):
    def exchange(self, message: dict) -> dict | None: ...
    def close(self) -> None: ...


def _sse_response(raw: bytes, request_id: Any) -> dict | None:
    """从 SSE 流里取与请求 id 对应的 JSON-RPC 响应（可能夹带通知）。"""
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.startswith("data:"):
            continue
        chunk = line[5:].strip()
        if not chunk:
            continue
        try:
            obj = json.loads(chunk)
        except ValueError:
            continue
        if "id" not in obj or obj.get("id") == request_id:
            return obj
    return None


class StdioTransport:
    """bridge 启动 `mcp-server-linkedin` 子进程，按行收发 JSON-RPC。"""

    def __init__(self, argv: list[str]):
        self.argv = list(argv)
        self._proc: subprocess.Popen | None = None

    def _start(self) -> None:
        self._proc = subprocess.Popen(
            self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1)

    def exchange(self, message: dict) -> dict | None:
        if self._proc is None:
            self._start()
        assert self._proc and self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(json.dumps(message) + "\n")
        self._proc.stdin.flush()
        if "id" not in message:      # 通知无需响应
            return None
        want = message["id"]
        # shortcut: 只等匹配 id 的响应，不处理服务器主动请求；本机单工具场景够用。
        while True:
            line = self._proc.stdout.readline()
            if not line:
                raise McpError("server_closed", "stdio server closed")
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("id") == want:
                return obj

    def close(self) -> None:
        if not self._proc:
            return
        for stream in (self._proc.stdin, self._proc.stdout):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
        self._proc.terminate()
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()


class StreamableHttpTransport:
    """POST 到 `127.0.0.1:8000/mcp`，带 Bearer token 与 Mcp-Session-Id。"""

    def __init__(self, url: str, token: str = "", timeout: float = 60.0):
        self.url = url
        self.token = token
        self.timeout = timeout
        self.session_id: str | None = None
        self.protocol_version: str | None = None

    def exchange(self, message: dict) -> dict | None:
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        req = urllib.request.Request(
            self.url, data=json.dumps(message).encode("utf-8"),
            headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid
                ctype = resp.headers.get("Content-Type", "")
                raw = resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise McpAuthError(f"http_{e.code}")
            raise McpError(e.code, f"http_status_{e.code}")
        except urllib.error.URLError as e:
            raise McpError("unreachable", str(e.reason))
        if not raw:                          # 202 通知确认，无 body
            return None
        if "text/event-stream" in ctype:
            return _sse_response(raw, message.get("id"))
        return json.loads(raw)

    def close(self) -> None:
        pass


class McpClient:
    """JSON-RPC 会话：initialize → tools/list → tools/call。"""

    def __init__(self, transport: Transport):
        self._transport = transport
        self._next_id = 0
        self.server_info: dict[str, Any] = {}
        self.protocol_version = ""

    def _request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        rid = self._next_id
        resp = self._transport.exchange(
            {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        if resp is None:
            raise McpError("no_response", method)
        if resp.get("error"):
            err = resp["error"]
            raise McpError(err.get("code"), err.get("message", ""), err.get("data"))
        return resp.get("result") or {}

    def _notify(self, method: str, params: dict | None = None) -> None:
        self._transport.exchange(
            {"jsonrpc": "2.0", "method": method, "params": params or {}})

    def initialize(self) -> dict[str, Any]:
        result = self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": __version__},
        })
        self.server_info = result.get("serverInfo") or {}
        self.protocol_version = result.get("protocolVersion", "")
        self._notify("notifications/initialized")
        return self.server_info

    @property
    def version(self) -> str:
        return str(self.server_info.get("version", ""))

    def list_tools(self) -> list[dict[str, Any]]:
        return self._request("tools/list", {}).get("tools", [])

    def call_tool(self, name: str, arguments: dict | None = None) -> dict[str, Any]:
        result = self._request(
            "tools/call", {"name": name, "arguments": arguments or {}})
        if result.get("isError"):
            raise McpToolError("tool_error", _tool_error_text(result))
        return _structured(result)

    def close(self) -> None:
        self._transport.close()


def _tool_error_text(result: dict) -> str:
    return " ".join(
        item.get("text", "") for item in result.get("content") or []
        if item.get("type") == "text")


def _structured(result: dict) -> dict[str, Any]:
    """工具结果 -> 结构化 dict：优先 structuredContent，其次解析首个 text 块。"""
    sc = result.get("structuredContent")
    if isinstance(sc, dict):
        return sc
    for item in result.get("content") or []:
        if item.get("type") == "text":
            try:
                parsed = json.loads(item.get("text", ""))
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                return {"text": item.get("text", "")}
    return {}


def read_bearer_token(path: str) -> str:
    """读 Bearer token 文件，要求 0600（组/其他人任何权限位都不合格）。"""
    if stat.S_IMODE(os.stat(path).st_mode) & 0o077:
        raise PermissionError("bridge_permission_denied")
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


class LinkedInAdapter:
    """领英写路径：预览 → 提交 → 映射；频率/去重 + 已投核对。"""

    def __init__(self, client: McpClient, *, clock: Callable[[], float] = None,
                 cooldown: float = 60.0):
        self.client = client
        self._clock = clock or time.monotonic
        self._cooldown = cooldown
        self._last: float | None = None
        self._submitted: set[str] = set()
        self._ready = False

    @property
    def version(self) -> str:
        return self.client.version

    def _ensure(self) -> None:
        if not self._ready:
            self.client.initialize()
            self._ready = True

    def list_tools(self) -> list[dict[str, Any]]:
        self._ensure()
        return self.client.list_tools()

    def is_applied(self, job_id: str) -> bool:
        """`get_saved_jobs(stage="applied")` 核对是否已投（只读工具）。"""
        self._ensure()
        result = self.client.call_tool("get_saved_jobs", {"stage": "applied"})
        return any(str(item.get("job_id")) == str(job_id)
                   for item in adapters.iter_saved_jobs(result))

    def execute(self, job_id: str, answers: dict | None, *,
                verify_applied: bool = False) -> tuple[str, str | None, str]:
        """预览并提交一次 Easy Apply。返回 (outcome, error_code, evidence_json)。"""
        now = self._clock()
        if self._last is not None and now - self._last < self._cooldown:
            return "failed", "rate_limited", ""
        # shortcut: 进程内去重，重启即清；权威核对仍靠 get_saved_jobs。
        if job_id in self._submitted:
            return "already_applied", None, ""
        self._ensure()
        if verify_applied and self.is_applied(job_id):
            self._submitted.add(job_id)
            return "already_applied", None, ""
        form = self.client.call_tool("get_easy_apply_form", {"job_id": job_id})
        preview_out, preview_code = adapters.map_linkedin_preview(form)
        if preview_out != "ready":
            self._last = self._clock()
            return preview_out, preview_code, json.dumps(form, sort_keys=True)
        adapters.assert_linkedin_write_allowed(adapters.LINKEDIN_WRITE_TOOL)
        payload = self.client.call_tool("submit_easy_apply", {
            "job_id": job_id,
            "answers": answers or {},
            "follow_company": False,
            "confirm_submit": True,
        })
        outcome, code = adapters.map_linkedin_outcome(payload)
        if outcome == "submitted":
            self._submitted.add(job_id)
        self._last = self._clock()
        return outcome, code, json.dumps(payload, sort_keys=True)


def build_adapter_from_env(env: dict | None = None) -> LinkedInAdapter | None:
    """按环境变量构造适配器；未配置返回 None（领英源保持 tool_not_implemented）。"""
    env = os.environ if env is None else env
    transport = env.get("FD_LINKEDIN_MCP_TRANSPORT", "").lower()
    if transport == "stdio":
        argv = shlex.split(env.get("FD_LINKEDIN_MCP_COMMAND", "mcp-server-linkedin"))
        return LinkedInAdapter(McpClient(StdioTransport(argv)))
    if transport == "http":
        url = env.get("FD_LINKEDIN_MCP_URL", "http://127.0.0.1:8000/mcp")
        token = ""
        token_file = env.get("FD_LINKEDIN_TOKEN_FILE", "")
        if token_file:
            token = read_bearer_token(token_file)
        return LinkedInAdapter(McpClient(StreamableHttpTransport(url, token)))
    return None
