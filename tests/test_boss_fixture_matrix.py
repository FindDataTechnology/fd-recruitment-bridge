"""§8.3 BOSS fixture 矩阵八态：success/already/risk/rate/unknown/auth/invalid/tool-missing。"""
from __future__ import annotations

import unittest

from fd_recruitment_bridge import adapters, runtime


def envelope(**over) -> dict:
    env = {"ok": True, "schema_version": "1.0", "command": "apply", "data": {},
           "pagination": None, "error": None, "hints": []}
    env.update(over)
    return env


def intent(**over) -> dict:
    payload = {"answers": {"why": "x"}}
    base = {"intent_id": "int-1", "device_id": "dev-1", "source": "boss",
            "job_id": "job_1", "security_id": "sec_1", "confirmation_token": "tok-1",
            "payload": payload, "payload_hash": runtime.payload_hash(payload),
            "lease_id": "lease-1"}
    base.update(over)
    return base


class BossFixtureMatrix(unittest.TestCase):
    """每态断言 (outcome, error_code) 为右值。"""

    def test_success(self):
        self.assertEqual(adapters.map_boss_outcome(envelope()), ("submitted", None))

    def test_already(self):
        env = envelope(ok=False, error={"code": "ALREADY_APPLIED"})
        self.assertEqual(adapters.map_boss_outcome(env), ("already_applied", None))

    def test_risk(self):
        for code in ("ACCOUNT_RISK", "ENVIRONMENT_RISK", "ENVIRONMENT_RISK_LOCKED"):
            with self.subTest(code=code):
                env = envelope(ok=False, error={"code": code})
                self.assertEqual(adapters.map_boss_outcome(env), ("blocked", code))

    def test_rate(self):
        env = envelope(ok=False, error={"code": "RATE_LIMITED"})
        self.assertEqual(adapters.map_boss_outcome(env), ("blocked", "RATE_LIMITED"))

    def test_unknown(self):
        env = envelope(ok=False, error={"code": "UNKNOWN"})
        self.assertEqual(adapters.map_boss_outcome(env), ("unknown", "UNKNOWN"))

    def test_auth(self):
        for code in ("AUTH_REQUIRED", "AUTH_EXPIRED"):
            with self.subTest(code=code):
                env = envelope(ok=False, error={"code": code})
                self.assertEqual(adapters.map_boss_outcome(env), ("failed", "auth_required"))

    def test_invalid(self):
        env = envelope(ok=False, error={"code": "INVALID_PARAM"})
        self.assertEqual(adapters.map_boss_outcome(env), ("failed", "INVALID_PARAM"))

    def test_tool_missing(self):
        """工具缺失：runner 抛 FileNotFoundError → failed/tool_not_installed。"""
        def boom(argv, **kw):
            raise FileNotFoundError
        result = runtime.execute_intent(intent(), device_id="dev-1", runner=boom)
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["error_code"], "tool_not_installed")


if __name__ == "__main__":
    unittest.main()