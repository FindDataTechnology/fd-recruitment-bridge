"""§5 领英 MCP 适配器单测（单文件，无外网、无真实领英）。

覆盖：stdio 与 streamable HTTP 两种 transport 的 fixture server；tool 发现与
调用形状；表单预览映射；提交流程与五态结果映射；写工具白名单负例；
60 秒冷却 / 同岗去重 / get_saved_jobs 已投核对。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures"
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))

import fake_mcp_stdio  # noqa: E402  同目录 fixture server

from fd_recruitment_bridge import adapters  # noqa: E402
from fd_recruitment_bridge.linkedin_mcp import (  # noqa: E402
    LinkedInAdapter, McpClient, StdioTransport, StreamableHttpTransport,
    read_bearer_token,
)

STDIO_SERVER = str(Path(__file__).resolve().parent / "fixtures" / "fake_mcp_stdio.py")


class FakeTransport:
    """内存 transport：复用 fixture 的 dispatch，记录每条出站消息。"""

    def __init__(self, applied_job: str = ""):
        self.applied_job = applied_job
        self.calls: list[dict] = []

    def exchange(self, message):
        self.calls.append(message)
        return fake_mcp_stdio.dispatch(message, applied_job=self.applied_job)

    def close(self):
        pass

    def tool_names_called(self) -> list[str]:
        return [m["params"]["name"] for m in self.calls
                if m.get("method") == "tools/call"]

    def tool_args(self, name: str) -> dict:
        for m in self.calls:
            if m.get("method") == "tools/call" and m["params"]["name"] == name:
                return m["params"]["arguments"]
        raise AssertionError(f"{name} 未被调用")


class HttpFixture:
    """本地 streamable HTTP 端点桩：校验 Bearer，返回 JSON 或 SSE。"""

    def __init__(self, token: str = "", applied_job: str = "", sse: bool = False):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):  # 静默
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                message = json.loads(self.rfile.read(length))
                if fixture.token and \
                        self.headers.get("Authorization") != f"Bearer {fixture.token}":
                    self.send_response(401)
                    self.end_headers()
                    return
                response = fake_mcp_stdio.dispatch(message, applied_job=fixture.applied_job)
                if response is None:
                    self.send_response(202)
                    self.end_headers()
                    return
                payload = json.dumps(response).encode("utf-8")
                if fixture.sse:
                    body = b"data: " + payload + b"\n\n"
                    ctype = "text/event-stream"
                else:
                    body = payload
                    ctype = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                if message.get("method") == "initialize":
                    self.send_header("Mcp-Session-Id", "sess-123")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.token = token
        self.applied_job = applied_job
        self.sse = sse
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        host, port = self._server.server_address
        self.url = f"http://{host}:{port}/mcp"
        return self

    def __exit__(self, *_exc):
        self._server.shutdown()
        self._server.server_close()


class Transports(unittest.TestCase):
    """5.1：两种 transport 的 fixture server + serverInfo.version。"""

    def test_stdio_transport_discovers_tools_and_version(self):
        client = McpClient(StdioTransport([sys.executable, STDIO_SERVER]))
        try:
            info = client.initialize()
            self.assertEqual(client.version, fake_mcp_stdio.SERVER_VERSION)
            self.assertEqual(info["name"], "fake-linkedin")
            names = {t["name"] for t in client.list_tools()}
            self.assertEqual(names, set(adapters.LINKEDIN_REQUIRED_TOOLS))
        finally:
            client.close()

    def test_streamable_http_json(self):
        with HttpFixture(token="secret") as fx:
            client = McpClient(StreamableHttpTransport(fx.url, token="secret"))
            client.initialize()
            self.assertEqual(client.version, fake_mcp_stdio.SERVER_VERSION)
            self.assertIn("submit_easy_apply",
                          {t["name"] for t in client.list_tools()})

    def test_streamable_http_sse(self):
        with HttpFixture(sse=True) as fx:
            client = McpClient(StreamableHttpTransport(fx.url))
            client.initialize()
            self.assertEqual(client.version, fake_mcp_stdio.SERVER_VERSION)

    def test_streamable_http_requires_bearer(self):
        with HttpFixture(token="secret") as fx:
            client = McpClient(StreamableHttpTransport(fx.url, token="wrong"))
            with self.assertRaises(Exception) as ctx:
                client.initialize()
            self.assertEqual(getattr(ctx.exception, "code", None), "auth_required")

    def test_bearer_token_file_mode(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("secret")
            path = f.name
        try:
            os.chmod(path, 0o644)
            with self.assertRaises(PermissionError):
                read_bearer_token(path)
            os.chmod(path, 0o600)
            self.assertEqual(read_bearer_token(path), "secret")
        finally:
            os.remove(path)


class FormPreview(unittest.TestCase):
    """5.2：get_easy_apply_form -> 确认页字段。"""

    def test_fixture_form_is_ready_and_maps_fields(self):
        form = json.loads((FIXTURES / "easy-apply-form.json").read_text(encoding="utf-8"))
        self.assertEqual(adapters.map_linkedin_preview(form), ("ready", None))
        view = adapters.linkedin_form_view(form)
        self.assertEqual(view["apply_type"], "easy_apply")
        self.assertTrue(view["complete"])
        labels = [f["label"] for f in view["fields"]]
        self.assertIn("Email address", labels)
        self.assertTrue(view["fields"][1]["required"])

    def test_preview_blocks_non_easy_apply(self):
        cases = [
            ({"apply": {"type": "applied"}}, "already_applied"),
            ({"apply": {"type": "closed"}}, "closed"),
            ({"apply": {"type": "external"}}, "external_apply_not_supported"),
            ({"apply": {"type": "unknown"}}, "needs_manual_review"),
        ]
        for form, want in cases:
            with self.subTest(form=form):
                self.assertEqual(adapters.map_linkedin_preview(form)[0], want)


class Submit(unittest.TestCase):
    """5.3 + 5.4：提交参数形状与结果映射。"""

    def _adapter(self, transport):
        return LinkedInAdapter(McpClient(transport), clock=lambda: 0.0)

    def test_submit_passes_label_answers_and_fixed_flags(self):
        transport = FakeTransport()
        adapter = self._adapter(transport)
        outcome, code, evidence = adapter.execute(
            "4252026496", {"Email address": "me@x.com", "Are you authorized?": "Yes"})
        self.assertEqual((outcome, code), ("submitted", None))
        self.assertTrue(evidence)
        args = transport.tool_args("submit_easy_apply")
        self.assertEqual(args["job_id"], "4252026496")
        self.assertEqual(args["answers"]["Email address"], "me@x.com")
        self.assertIs(args["follow_company"], False)
        self.assertIs(args["confirm_submit"], True)
        # 预览先读表，再提交；调用顺序固定
        self.assertEqual(transport.tool_names_called(),
                         ["get_easy_apply_form", "submit_easy_apply"])

    def test_submit_fixture_is_submitted(self):
        payload = json.loads((FIXTURES / "submit-easy-apply.json").read_text(encoding="utf-8"))
        self.assertEqual(adapters.map_linkedin_outcome(payload), ("submitted", None))

    def test_five_state_result_mapping(self):
        cases = [
            ({"submitted": True}, ("submitted", None)),
            ({"submitted": False}, ("failed", "not_submitted")),
            ({"submitted": False, "section_errors": ["missing"]},
             ("failed", "section_errors")),
            ({"apply": {"type": "external"}},
             ("external_apply_not_supported", None)),
            ({"apply": {"type": "applied"}}, ("already_applied", None)),
            ({"apply": {"type": "closed"}}, ("closed", None)),
            ({"form": {"complete": False}},
             ("needs_manual_review", "form_incomplete")),
        ]
        for result, want in cases:
            with self.subTest(result=result):
                self.assertEqual(adapters.map_linkedin_outcome(result), want)


class WriteAllowlist(unittest.TestCase):
    """5.5：只允许 submit_easy_apply，其余写工具全拒。"""

    def test_only_submit_is_allowed(self):
        adapters.assert_linkedin_write_allowed("submit_easy_apply")
        for name in adapters.LINKEDIN_FORBIDDEN_WRITE_TOOLS:
            with self.subTest(tool=name):
                with self.assertRaises(adapters.ToolNotAllowed):
                    adapters.assert_linkedin_write_allowed(name)

    def test_adapter_never_calls_forbidden_tools(self):
        transport = FakeTransport()
        LinkedInAdapter(McpClient(transport), clock=lambda: 0.0).execute(
            "4252026496", {"Email address": "me@x.com"})
        write_calls = [n for n in transport.tool_names_called()
                       if n in adapters.LINKEDIN_FORBIDDEN_WRITE_TOOLS]
        self.assertEqual(write_calls, [])


class FrequencyAndDedup(unittest.TestCase):
    """5.6：60 秒冷却、同岗不重复提交、get_saved_jobs 核对。"""

    def test_cooldown_blocks_second_submit(self):
        now = [0.0]
        transport = FakeTransport()
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: now[0])
        first = adapter.execute("111", {"Email address": "me@x.com"})
        self.assertEqual(first[0], "submitted")
        now[0] = 30.0
        second = adapter.execute("222", {"Email address": "me@x.com"})
        self.assertEqual(second[:2], ("failed", "rate_limited"))
        self.assertEqual(transport.tool_names_called(),
                         ["get_easy_apply_form", "submit_easy_apply"])

    def test_same_job_not_resubmitted(self):
        now = [0.0]
        transport = FakeTransport()
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: now[0])
        self.assertEqual(adapter.execute("111", {"Email address": "me@x.com"})[0],
                         "submitted")
        now[0] = 120.0  # 越过冷却，只剩去重
        self.assertEqual(adapter.execute("111", {"Email address": "me@x.com"})[0],
                         "already_applied")
        self.assertEqual(transport.tool_names_called().count("submit_easy_apply"), 1)

    def test_get_saved_jobs_check(self):
        transport = FakeTransport(applied_job="999")
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: 0.0)
        self.assertTrue(adapter.is_applied("999"))
        self.assertFalse(adapter.is_applied("888"))
        # 只读核对用的是 stage="applied"
        self.assertEqual(transport.tool_args("get_saved_jobs")["stage"], "applied")


if __name__ == "__main__":
    unittest.main()
