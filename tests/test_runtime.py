"""执行器切片单测：claim 四态、白名单、BOSS 信封矩阵。全部本地、无网络、无子进程。"""
from __future__ import annotations

import json
import os
import signal
import unittest
from pathlib import Path
from types import SimpleNamespace

from fd_recruitment_bridge import adapters, runtime
from fd_recruitment_bridge.cloud import CloudClient, CloudError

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
        self.assertEqual(r.calls[0][-3:], ["apply", "sec_1", "job_1"])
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

    def test_linkedin_not_implemented(self):
        _, client = self._run(FakeClient([intent(source="linkedin", job_id="ln_1")]))
        self.assertEqual(client.reports[0][1]["error_code"], "tool_not_implemented")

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


def mock_client(handler):
    """handler(method, path, body) -> (status, parsed_body)，走 CloudClient 的注入传输，不碰网络。"""
    seen = []

    def transport(method, path, body, timeout):
        status, payload = handler(method, path, body)
        seen.append((method, path, timeout, body))
        return status, payload

    return CloudClient("https://bridge.test", "tok", transport=transport), seen


class MockTransportClaimLoop(unittest.TestCase):
    def test_204_backoff_sequence(self):
        n = 0

        def handler(_method, _path, _body):
            nonlocal n
            n += 1
            return (204, None) if n <= 6 else (500, {})

        client, seen = mock_client(handler)
        sleeps: list[float] = []
        code = runtime.run(client=client, device_id=DEVICE, sleep=sleeps.append)
        self.assertEqual(code, 2)
        self.assertEqual(sleeps, [1, 2, 5, 10, 30, 30])
        self.assertTrue(all(timeout == 25.0 for _, _, timeout, _ in seen))

    def test_intent_arrival_dispatches_and_reports(self):
        def handler(_method, path, _body):
            if path.endswith("/claim"):
                return 200, intent()
            return 200, {"status": "ok"}

        client, seen = mock_client(handler)
        runner = runner_returning(envelope())
        code = runtime.run(client=client, device_id=DEVICE, once=True, runner=runner)
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls[0][-3:], ["apply", "sec_1", "job_1"])
        self.assertEqual([(m, p) for m, p, _, _ in seen],
                         [("POST", "/v1/bridge/intents/claim"),
                          ("POST", "/v1/bridge/intents/int-1/result")])
        self.assertEqual(seen[1][3]["outcome"], "submitted")

    def test_401_revoked_stops(self):
        client, seen = mock_client(lambda *_: (401, {"error": "revoked"}))
        code = runtime.run(client=client, device_id=DEVICE, sleep=lambda _s: None)
        self.assertEqual(code, 2)
        self.assertEqual(len(seen), 1)

    def test_409_write_disabled_stops(self):
        client, seen = mock_client(lambda *_: (409, {"error": "off"}))
        code = runtime.run(client=client, device_id=DEVICE, sleep=lambda _s: None)
        self.assertEqual(code, 0)
        self.assertEqual(len(seen), 1)

    def test_invalid_structure_not_executed(self):
        bad = intent()
        del bad["payload_hash"]

        def handler(_method, path, _body):
            if path.endswith("/claim"):
                return 200, bad
            return 200, {}

        client, seen = mock_client(handler)
        runner = runner_returning(envelope())
        code = runtime.run(client=client, device_id=DEVICE, once=True, runner=runner)
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])
        self.assertEqual(seen[1][3]["error_code"], "invalid_intent")

    def test_missing_fields_reported_without_subprocess(self):
        bad = intent()
        del bad["intent_id"]

        def handler(_method, path, _body):
            if path.endswith("/claim"):
                return 200, bad
            return 200, {}

        client, seen = mock_client(handler)
        runner = runner_returning(envelope())
        code = runtime.run(client=client, device_id=DEVICE, once=True, runner=runner)
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])
        self.assertEqual(seen[1][1], "/v1/bridge/intents//result")
        self.assertEqual(seen[1][3]["error_code"], "invalid_intent")

    def test_bad_hash_not_executed(self):
        bad = intent(payload={"answers": {"why": "tampered"}})

        def handler(_method, path, _body):
            if path.endswith("/claim"):
                return 200, bad
            return 200, {}

        client, seen = mock_client(handler)
        runner = runner_returning(envelope())
        runtime.run(client=client, device_id=DEVICE, once=True, runner=runner)
        self.assertEqual(runner.calls, [])
        self.assertEqual(seen[1][3]["error_code"], "confirmation_invalid")

    def test_sigint_clean_exit(self):
        before = signal.getsignal(signal.SIGINT)

        def handler(_method, _path, _body):
            os.kill(os.getpid(), signal.SIGINT)
            return 204, None

        client, seen = mock_client(handler)
        sleeps: list[float] = []
        code = runtime.run(client=client, device_id=DEVICE, sleep=sleeps.append)
        self.assertEqual(code, 0)
        self.assertEqual(sleeps, [])
        self.assertEqual(len(seen), 1)
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_sigterm_finishes_current_round(self):
        before = signal.getsignal(signal.SIGTERM)

        def handler(_method, path, _body):
            if path.endswith("/claim"):
                os.kill(os.getpid(), signal.SIGTERM)
                return 200, intent()
            return 200, {}

        client, seen = mock_client(handler)
        runner = runner_returning(envelope())
        code = runtime.run(client=client, device_id=DEVICE, runner=runner)
        self.assertEqual(code, 0)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(len(seen), 2)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)


if __name__ == "__main__":
    unittest.main()
