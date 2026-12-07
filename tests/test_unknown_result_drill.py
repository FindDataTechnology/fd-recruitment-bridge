"""§8.9 离线演练：ACTION_UNCONFIRMED -> unknown，单次 apply、无自动重试。

不连云端、不启动真平台；直接把 BOSS fixture 信封喂给 runtime。
页面文案的 unknown 分支与核对命令由 paas `recruitmentGate.test.ts` 静态覆盖。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from fd_recruitment_bridge import runtime

DEVICE = "drill-device"
FIXTURE = Path(__file__).parent.parent / "fixtures" / "boss_apply_unconfirmed.json"
UNCONFIRMED = FIXTURE.read_text(encoding="utf-8")


def _intent() -> dict:
    payload = {"answers": {"why": "offline drill"}}
    return {
        "intent_id": "int-unconfirmed-drill",
        "device_id": DEVICE,
        "source": "boss",
        "job_id": "job_drill",
        "security_id": "sec_drill",
        "confirmation_token": "tok-drill",
        "payload": payload,
        "payload_hash": runtime.payload_hash(payload),
        "lease_id": "lease-drill",
        "attempts": 0,
    }


def _envelope(command: str) -> dict:
    return {"ok": True, "schema_version": "1.0", "command": command,
            "data": {}, "pagination": None, "error": None, "hints": []}


class DrillClient:
    def __init__(self, intent: dict):
        self.intent = intent
        self.calls = 0
        self.reports: list[tuple[str, dict]] = []

    def claim(self, timeout: float = 25.0) -> dict | None:
        self.calls += 1
        return self.intent if self.calls == 1 else None

    def report(self, intent_id: str, result: dict, timeout: float = 15.0) -> dict:
        self.reports.append((intent_id, result))
        return {"status": "ok"}

    def heartbeat(self, intent_id: str, lease_id: str, timeout: float = 10.0) -> str | None:
        return lease_id


class UnknownDrill(unittest.TestCase):
    def test_action_unconfirmed_is_unknown_without_replay(self):
        argv_calls: list[list[str]] = []

        def runner(argv: list[str], **_kw):
            argv_calls.append(argv)
            if "status" in argv:
                return SimpleNamespace(stdout=json.dumps(_envelope("status")))
            if "apply" in argv:
                return SimpleNamespace(stdout=UNCONFIRMED)
            raise AssertionError(f"unexpected local command: {argv}")

        client = DrillClient(_intent())
        code = runtime.run(client=client, device_id=DEVICE, once=True,
                           cooldown=0, runner=runner, sleep=lambda _s: None)

        self.assertEqual(code, 0)
        self.assertEqual(len(client.reports), 1)
        intent_id, result = client.reports[0]
        self.assertEqual(intent_id, "int-unconfirmed-drill")
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["error_code"], "ACTION_UNCONFIRMED")
        self.assertIsNotNone(result["evidence_hash"])
        apply_calls = [argv for argv in argv_calls if "apply" in argv]
        self.assertEqual(len(apply_calls), 1)  # unknown 不自动重试
        print("\nACTION_UNCONFIRMED drill: outcome=unknown, "
              "error_code=ACTION_UNCONFIRMED, apply_calls=1, reports=1, "
              "page_view=unknown (paas resultView), "
              'verify_command=BOSS: boss me --section deliver；'
              'LinkedIn: get_saved_jobs(stage="applied")')


if __name__ == "__main__":
    unittest.main()
