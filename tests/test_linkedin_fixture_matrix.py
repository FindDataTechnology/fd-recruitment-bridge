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
        """adapter 抛 McpAuthError → runtime 映射 failed/auth_required。"""
        class BadAdapter:
            version = "0.1"

            def execute(self, *a, **kw):
                raise McpAuthError()

        result = runtime.execute_intent(_intent(), device_id="dev-1",
                                        linkedin_adapter=BadAdapter())
        self.assertEqual((result["outcome"], result["error_code"]),
                         ("failed", "auth_required"))

    def test_tool_missing(self):
        """adapter None 或 FileNotFoundError → 对应错误码。"""
        self.assertEqual(
            runtime.execute_intent(_intent(), device_id="dev-1",
                                   linkedin_adapter=None)["error_code"],
            "tool_not_implemented")

        class MissingAdapter:
            version = "0.1"

            def execute(self, *a, **kw):
                raise FileNotFoundError

        self.assertEqual(
            runtime.execute_intent(_intent(), device_id="dev-1",
                                   linkedin_adapter=MissingAdapter())["error_code"],
            "tool_not_installed")


if __name__ == "__main__":
    unittest.main()
