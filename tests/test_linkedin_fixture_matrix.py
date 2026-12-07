"""§8.4 领英 fixture 矩阵八态：success/external/applied/closed/incomplete/submitted-false/auth/tool-missing。"""
from __future__ import annotations

import unittest

from fd_recruitment_bridge import adapters, runtime
from fd_recruitment_bridge.linkedin_mcp import McpAuthError


def _intent() -> dict:
    return {"device_id": "dev-1", "source": "linkedin", "job_id": "ln_1",
            "confirmation_token": "tok-1", "payload": {},
            "payload_hash": runtime.payload_hash({}), "lease_id": "l1"}


class LinkedInFixtureMatrix(unittest.TestCase):
    """每态断言 (outcome, error_code) 映射正确。"""

    def test_success(self):
        self.assertEqual(adapters.map_linkedin_outcome(
            {"submitted": True, "section_errors": []}), ("submitted", None))

    def test_external(self):
        self.assertEqual(adapters.map_linkedin_outcome({"apply": {"type": "external"}}),
                         ("external_apply_not_supported", None))

    def test_applied(self):
        self.assertEqual(adapters.map_linkedin_outcome({"apply": {"type": "applied"}}),
                         ("already_applied", None))

    def test_closed(self):
        self.assertEqual(adapters.map_linkedin_outcome({"apply": {"type": "closed"}}),
                         ("closed", None))

    def test_incomplete(self):
        self.assertEqual(adapters.map_linkedin_outcome({"form": {"complete": False}}),
                         ("needs_manual_review", "form_incomplete"))

    def test_submitted_false(self):
        self.assertEqual(adapters.map_linkedin_outcome({"submitted": False}),
                         ("failed", "not_submitted"))

    def test_auth(self):
        """factory 客户端 initialize 抛 McpAuthError → runtime 映射 failed/auth_required。"""
        class AuthFailClient:
            async def __aenter__(self):
                raise McpAuthError("http_401")
            async def __aexit__(self, *a):
                return False

        def factory(transport, endpoint, token_file):
            return AuthFailClient()

        result = runtime.execute_intent(_intent(), device_id="dev-1",
                                        linkedin_client_factory=factory)
        self.assertEqual((result["outcome"], result["error_code"]),
                         ("failed", "auth_required"))

    def test_tool_missing(self):
        """factory 缺省 → linkedin_client_factory_required；工厂抛 FileNotFoundError → tool_not_installed。"""
        self.assertEqual(
            runtime.execute_intent(_intent(), device_id="dev-1",
                                   linkedin_client_factory=None)["error_code"],
            "linkedin_client_factory_required")

        def missing_factory(transport, endpoint, token_file):
            raise FileNotFoundError

        self.assertEqual(
            runtime.execute_intent(_intent(), device_id="dev-1",
                                   linkedin_client_factory=missing_factory)["error_code"],
            "tool_not_installed")


if __name__ == "__main__":
    unittest.main()
