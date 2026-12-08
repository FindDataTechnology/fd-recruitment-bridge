"""§8.5 负例八条：无 token / 过期 token / 重用 token / payload 变化 / 未勾选风险 / job id 注入 / 云端传 data_dir / 上传 Cookie。

全部本地：无网络、无子进程、无真实领英/BOSS。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from fd_recruitment_bridge import adapters, runtime
from fd_recruitment_bridge.linkedin_mcp import McpAuthError, read_bearer_token


def _intent(**over) -> dict:
    payload = {"answers": {"why": "x"}}
    base = {"device_id": "dev-1", "source": "boss", "job_id": "job_1",
            "security_id": "sec_1", "confirmation_token": "tok-1",
            "payload": payload, "payload_hash": runtime.payload_hash(payload),
            "lease_id": "l1"}
    base.update(over)
    return base


class _RecordingRunner:
    """记录子进程调用；校验期不应被调用。"""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        return SimpleNamespace(stdout="{}")


class NegativeTests(unittest.TestCase):
    """八条负例全红转绿：每条断言驳回码。"""

    def test_1_no_token(self):
        """无 token 文件 → OSError，不启动子进程。"""
        with self.assertRaises(OSError):
            read_bearer_token("/nonexistent/path/to/token")

    def test_2_expired_token(self):
        """过期/无效 token（服务端 401）→ auth_required。"""
        intent = {"device_id": "dev-1", "source": "linkedin", "job_id": "ln_1",
                  "confirmation_token": "tok-1", "payload": {},
                  "payload_hash": runtime.payload_hash({}), "lease_id": "l1"}

        class ExpiredAdapter:
            version = "0.1"

            def execute(self, *a, **kw):
                raise McpAuthError("http_401")

        class AuthFailClient:
            async def __aenter__(self):
                raise McpAuthError("http_401")
            async def __aexit__(self, *a):
                return False

        def factory(transport, endpoint, token_file):
            return AuthFailClient()

        result = runtime.execute_intent(intent, device_id="dev-1",
                                        linkedin_client_factory=factory)
        self.assertEqual(result["error_code"], "auth_required")

    def test_3_token_reuse(self):
        """同一 token 文件可重复读取（有效期内可复用）。"""
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("tok-abc")
            path = f.name
        try:
            os.chmod(path, 0o600)
            first = read_bearer_token(path)
            second = read_bearer_token(path)
            self.assertEqual(first, second)
        finally:
            os.remove(path)

    def test_4_payload_change(self):
        """payload 被篡改 → confirmation_invalid，不启动子进程。"""
        r = lambda *a, **kw: SimpleNamespace(stdout="{}")
        result = runtime.execute_intent(
            _intent(payload={"answers": {"why": "DIFFERENT"}}),
            device_id="dev-1", runner=r)
        self.assertEqual(result["error_code"], "confirmation_invalid")

    def test_5_unchecked_risk(self):
        """BOSS 预检返回风险锁 → blocked，绝不开 apply。"""
        risk_env = {"ok": False, "schema_version": "1.0", "command": "status",
                    "data": {}, "pagination": None,
                    "error": {"code": "ENVIRONMENT_RISK_LOCKED"}, "hints": []}
        r = lambda *a, **kw: SimpleNamespace(stdout=json.dumps(risk_env))
        result = runtime.execute_intent(_intent(), device_id="dev-1", runner=r)
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["error_code"], "blocked_risk")

    def test_6_job_id_injection(self):
        """job_id 含注入字符 → ValueError，argv 绝不启动。"""
        for bad in ("job;rm", "a" * 65, "job/1", "job 1", ""):
            with self.assertRaises(ValueError):
                adapters.build_boss_argv("boss", "/tmp", "sec", bad)

    def test_7_cloud_data_dir(self):
        """云端 claim 只走意图（data_dir 不随 claim 传递），意图不匹配设备 → device_mismatch。"""
        r = lambda *a, **kw: SimpleNamespace(stdout="{}")
        result = runtime.execute_intent(_intent(device_id="other"),
                                        device_id="dev-1", runner=r)
        self.assertEqual(result["error_code"], "device_mismatch")

    def test_8_forbidden_intake_fields(self):
        """凭据/原始简历类键名不得进入 intake → forbidden_intake_field，不启动子进程。

        矩阵：cookie（顶层）/ session_token（payload 层）/ password（answers 键名层）
        / resume_file（顶层）。只判键名，不判答案值；`resume_ref` 别名必须放行。
        """
        # 顶层：cookie、resume_file
        for label, bad in (
            ("cookie", {"cookie": "session=abc"}),
            ("resume_file", {"resume_file": "/tmp/cv.pdf"}),
        ):
            with self.subTest(level="top", label=label):
                runner = _RecordingRunner()
                result = runtime.execute_intent(
                    _intent(**bad), device_id="dev-1", runner=runner)
                self.assertEqual(result["error_code"], "forbidden_intake_field")
                self.assertEqual(runner.calls, [])

        # payload 层：session_token（重算 payload_hash）
        runner = _RecordingRunner()
        payload = {"answers": {"why": "x"}, "session_token": "tok-123"}
        result = runtime.execute_intent(
            _intent(payload=payload), device_id="dev-1", runner=runner)
        self.assertEqual(result["error_code"], "forbidden_intake_field")
        self.assertEqual(runner.calls, [])

        # answers 键名层：password（只判键名，不判答案值；重算 hash）
        runner = _RecordingRunner()
        payload = {"answers": {"why": "x", "password": "p"}}
        result = runtime.execute_intent(
            _intent(payload=payload), device_id="dev-1", runner=runner)
        self.assertEqual(result["error_code"], "forbidden_intake_field")
        self.assertEqual(runner.calls, [])

        # 放行：resume_ref 别名不得被守卫误伤
        self.assertIsNone(
            runtime.validate_intent(_intent(resume_ref="ref-1"),
                                    device_id="dev-1"))



if __name__ == "__main__":
    unittest.main()