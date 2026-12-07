"""§5.5/§5.6 领英写工具 allowlist + 频率/幂等守卫单测。

覆盖：四类写工具阻断（save_job/dismiss_job/connect_with_person/send_message),
60s 冷却, 同 job 幂等去重, get_saved_jobs(stage="applied") 核对。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))

import fake_mcp_stdio  # noqa: E402

from fd_recruitment_bridge import adapters  # noqa: E402
from fd_recruitment_bridge.linkedin_mcp import LinkedInAdapter, McpClient  # noqa: E402


class FakeTransport:
    """内存 transport：复用 fixture dispatch，记录所有出站调用。"""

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


class WriteToolAllowlist(unittest.TestCase):
    """§5.5：只允许 submit_easy_apply；其余四类写工具全部阻断。"""

    FORBIDDEN = [
        "save_job", "dismiss_job", "connect_with_person", "send_message",
        "reply_to_conversation", "archive_conversation",
    ]

    def test_submit_easy_apply_is_allowed(self):
        adapters.assert_linkedin_write_allowed("submit_easy_apply")

    def test_four_write_tools_blocked(self):
        for name in self.FORBIDDEN:
            with self.subTest(tool=name):
                with self.assertRaises(adapters.ToolNotAllowed):
                    adapters.assert_linkedin_write_allowed(name)

    def test_adapter_never_calls_forbidden_tools(self):
        transport = FakeTransport()
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: 0.0)
        outcome, code, evidence = adapter.execute(
            "4252026496", {"Email address": "me@x.com"})
        self.assertEqual((outcome, code), ("submitted", None))
        forbidden_calls = [n for n in transport.tool_names_called()
                           if n in self.FORBIDDEN]
        self.assertEqual(forbidden_calls, [])

    def test_unknown_tool_blocked(self):
        with self.assertRaises(adapters.ToolNotAllowed):
            adapters.assert_linkedin_write_allowed("read_email")


class CooldownAndIdempotency(unittest.TestCase):
    """§5.6：60 秒冷却；同一 job 不重复提交；get_saved_jobs 核对。"""

    def test_cooldown_blocks_within_60s(self):
        now = [0.0]
        transport = FakeTransport()
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: now[0])
        first = adapter.execute("111", {"Email address": "me@x.com"})
        self.assertEqual(first[0], "submitted")
        # 30s 后第二次提交被冷却挡回
        now[0] = 30.0
        second = adapter.execute("222", {"Email address": "me@x.com"})
        self.assertEqual(second[:2], ("failed", "rate_limited"))
        self.assertEqual(transport.tool_names_called(),
                         ["get_easy_apply_form", "submit_easy_apply"])

    def test_cooldown_expires_after_60s(self):
        now = [0.0]
        transport = FakeTransport()
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: now[0])
        adapter.execute("111", {"Email address": "me@x.com"})
        now[0] = 61.0
        outcome = adapter.execute("333", {"Email address": "me@x.com"})
        self.assertEqual(outcome[0], "submitted")

    def test_same_job_idempotent(self):
        now = [0.0]
        transport = FakeTransport()
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: now[0])
        self.assertEqual(
            adapter.execute("999", {"Email address": "me@x.com"})[0], "submitted")
        # 越过冷却，同一 job 不再重复提交
        now[0] = 120.0
        self.assertEqual(
            adapter.execute("999", {"Email address": "me@x.com"})[0], "already_applied")
        self.assertEqual(transport.tool_names_called().count("submit_easy_apply"), 1)

    def test_different_jobs_not_blocked_by_cooldown(self):
        now = [0.0]
        transport = FakeTransport()
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: now[0])
        adapter.execute("111", {"Email address": "me@x.com"})
        now[0] = 10.0
        # 不同 job 但冷却未过，仍被 60s 冷却挡回（冷却是全局的）
        outcome = adapter.execute("222", {"Email address": "me@x.com"})
        self.assertEqual(outcome[:2], ("failed", "rate_limited"))


class GetSavedJobsVerification(unittest.TestCase):
    """§5.6：get_saved_jobs(stage="applied") 核对已投。"""

    def test_applied_job_detected_via_get_saved_jobs(self):
        transport = FakeTransport(applied_job="777")
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: 0.0)
        self.assertTrue(adapter.is_applied("777"))

    def test_unapplied_job_not_detected(self):
        transport = FakeTransport(applied_job="")
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: 0.0)
        self.assertFalse(adapter.is_applied("888"))

    def test_verification_uses_stage_applied(self):
        transport = FakeTransport(applied_job="555")
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: 0.0)
        adapter.is_applied("555")
        self.assertEqual(
            transport.tool_args("get_saved_jobs")["stage"], "applied")

    def test_verify_applied_skips_submit(self):
        """verify_applied=True 且 is_applied 返回 True → already_applied，不发 submit。"""
        now = [0.0]
        transport = FakeTransport(applied_job="666")
        adapter = LinkedInAdapter(McpClient(transport), clock=lambda: now[0])
        outcome, code, _ = adapter.execute(
            "666", {"Email address": "me@x.com"}, verify_applied=True)
        self.assertEqual(outcome, "already_applied")
        self.assertEqual(transport.tool_names_called().count("submit_easy_apply"), 0)


if __name__ == "__main__":
    unittest.main()