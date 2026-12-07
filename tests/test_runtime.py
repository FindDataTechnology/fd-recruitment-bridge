"""执行器切片单测：claim 四态、白名单、BOSS 信封矩阵。全部本地、无网络、无子进程。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from fd_recruitment_bridge import adapters, runtime
from fd_recruitment_bridge.cloud import CloudError

DEVICE = "dev-1"
FIXTURES = Path(__file__).parent.parent / "fixtures"


def intent(**over) -> dict:
    payload = {"answers": {"why": "x"}}
    base = {
        "intent_id": "int-1",
        "device_id": DEVICE,
        "source": "boss",
        "job_id": "job_1",
        "security_id": "sec_1",
        "confirmation_token": "tok-1",
        "payload": payload,
        "payload_hash": runtime.payload_hash(payload),
        "lease_id": "lease-1",
    }
    base.update(over)
    return base


def envelope(**over) -> dict:
    e = {"ok": True, "schema_version": "1.0", "command": "apply", "data": {},
         "pagination": None, "error": None, "hints": []}
    e.update(over)
    return e


class FakeClient:
    def __init__(self, intents=None, claim_error=None):
        self.intents = list(intents or [])
        self.claim_error = claim_error
        self.reports = []

    def claim(self, timeout=25.0):
        if self.intents:
            return self.intents.pop(0)
        if self.claim_error:
            raise CloudError(*self.claim_error)
        return None

    def heartbeat(self, intent_id: str, lease_id: str, timeout: float = 10.0) -> str | None:
        return None  # 默认续租成功

    def report(self, intent_id, result, timeout=15.0):
        self.reports.append((intent_id, result))
        return {"status": "ok"}


def runner_returning(e):
    calls = []

    def runner(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(stdout=json.dumps(e))
    runner.calls = calls
    return runner


class ClaimLoop(unittest.TestCase):
    def _run(self, client, **kw):
        kw.setdefault("sleep", lambda _s: None)
        return runtime.run(client=client, device_id=DEVICE, once=True,
                           **kw), client

    def test_204_returns_zero(self):
        code, _ = self._run(FakeClient())
        self.assertEqual(code, 0)

    def test_401_revoked_returns_two(self):
        code, _ = self._run(FakeClient(claim_error=("device_revoked", 401)))
        self.assertEqual(code, 2)

    def test_409_write_disabled_returns_zero(self):
        code, _ = self._run(FakeClient(claim_error=("write_disabled", 409)))
        self.assertEqual(code, 0)

    def test_success_dispatches_apply_and_reports(self):
        r = runner_returning(envelope())
        code, client = self._run(FakeClient([intent()]), runner=r)
        self.assertEqual(code, 0)
        # §4.2: a claim-run first does `boss status` (read-only precheck),
        # then the apply argv. The apply call is the last one, not the first.
        apply_calls = [c for c in r.calls if "apply" in c]
        self.assertEqual(len(apply_calls), 1)
        self.assertEqual(apply_calls[0][-3:], ["apply", "sec_1", "job_1"])
        _, result = client.reports[0]
        self.assertEqual(result["outcome"], "submitted")
        self.assertEqual(result["lease_id"], "lease-1")
        self.assertEqual(result["source_tool"], "boss")

    def test_device_mismatch_no_subprocess(self):
        r = runner_returning(envelope())
        _, client = self._run(FakeClient([intent(device_id="other")]), runner=r)
        self.assertEqual(r.calls, [])
        self.assertEqual(client.reports[0][1]["error_code"], "device_mismatch")

    def test_unsupported_source(self):
        _, client = self._run(FakeClient([intent(source="indeed")]))
        self.assertEqual(client.reports[0][1]["error_code"], "unsupported_source")

    def test_payload_tamper_invalidates_confirmation(self):
        r = runner_returning(envelope())
        _, client = self._run(FakeClient([intent(payload={"answers": {"why": "y"}})]), runner=r)
        self.assertEqual(r.calls, [])
        self.assertEqual(client.reports[0][1]["error_code"], "confirmation_invalid")

    def test_missing_confirmation_token(self):
        r = runner_returning(envelope())
        _, client = self._run(FakeClient([intent(confirmation_token="")]), runner=r)
        self.assertEqual(r.calls, [])
        self.assertEqual(client.reports[0][1]["error_code"], "confirmation_invalid")

    def test_linkedin_client_factory_required(self):
        # With no factory injected, a linkedin intent must fail closed with a
        # code naming the missing seam — not the older generic
        # `tool_not_implemented`, which would hide that the path exists.
        _, client = self._run(FakeClient([intent(source="linkedin", job_id="ln_1")]))
        self.assertEqual(client.reports[0][1]["error_code"], "linkedin_client_factory_required")

    def test_cooldown_waits_between_same_source(self):
        sleeps: list[float] = []
        now = [0.0]

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        client = FakeClient([intent(intent_id="int-1"), intent(intent_id="int-2")],
                            claim_error=("claim_failed", 500))
        code = runtime.run(client=client, device_id=DEVICE, sleep=sleep, clock=lambda: now[0],
                           runner=runner_returning(envelope()))
        self.assertEqual(code, 2)  # 第三个 claim 失败是测试的收束手段
        self.assertEqual([i for i, _ in client.reports], ["int-1", "int-2"])
        self.assertIn(60.0, sleeps)  # 同源第二个意图等满冷却

    def test_empty_claims_back_off_then_limit(self):
        sleeps: list[float] = []

        class EmptyClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.n = 0

            def claim(self, timeout=25.0):
                self.n += 1
                if self.n > 3:
                    raise CloudError("claim_failed", 500)
                return None

        code = runtime.run(client=EmptyClient(), device_id=DEVICE, sleep=sleeps.append)
        self.assertEqual(code, 2)
        self.assertEqual(sleeps, [1, 2, 5])


class BossAdapter(unittest.TestCase):
    def test_argv_is_array_and_allowlisted(self):
        argv = adapters.build_boss_argv("boss", "/tmp/d", "sec_1", "job_1")
        self.assertEqual(argv, ["boss", "--json", "--data-dir", "/tmp/d",
                                "apply", "sec_1", "job_1"])

    def test_injection_rejected_before_subprocess(self):
        for bad in ("job 1", "job;rm", "a" * 65, "", "job/1"):
            with self.assertRaises(ValueError):
                adapters.build_boss_argv("boss", "/tmp", "sec", bad)

    def test_tool_missing(self):
        def boom(argv, **kw):
            raise FileNotFoundError
        result = runtime.execute_intent(intent(), device_id=DEVICE, runner=boom)
        self.assertEqual(result["error_code"], "tool_not_installed")

    def test_envelope_matrix(self):
        cases = [
            (envelope(), "submitted", None),
            (envelope(ok=False, error={"code": "ALREADY_APPLIED"}), "already_applied", None),
            (envelope(ok=False, data={"status": "ALREADY_APPLIED"}), "already_applied", None),
            (envelope(ok=False, error={"code": "ACCOUNT_RISK"}), "blocked", "ACCOUNT_RISK"),
            (envelope(ok=False, error={"code": "RATE_LIMITED"}), "blocked", "RATE_LIMITED"),
            (envelope(ok=False, error={"code": "ACTION_UNCONFIRMED"}), "unknown", "ACTION_UNCONFIRMED"),
            (envelope(ok=False, error={"code": "X", "details": {"replay_safe": False}}),
             "unknown", "X"),
            (envelope(ok=False, error={"code": "INVALID_PARAM"}), "failed", "INVALID_PARAM"),
            (envelope(ok=False, error={"code": "AUTH_EXPIRED"}), "failed", "auth_required"),
            (envelope(ok=False), "unknown", "UNKNOWN"),
        ]
        for env, outcome, code in cases:
            with self.subTest(envelope=env):
                self.assertEqual(adapters.map_boss_outcome(env), (outcome, code))

    def test_real_envelope_fixtures(self):
        expected = {
            "boss_apply_success.json": ("submitted", None),
            "boss_apply_already.json": ("already_applied", None),
            "boss_apply_unconfirmed.json": ("unknown", "ACTION_UNCONFIRMED"),
        }
        for name, want in expected.items():
            with self.subTest(fixture=name):
                env = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
                self.assertEqual(adapters.map_boss_outcome(env), want)


if __name__ == "__main__":
    unittest.main()
