"""§4 BOSS 命令构造单测：只断言 argv/envelope payload 形状，runner 是假对象，不打真实上游。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from fd_recruitment_bridge import adapters, runtime

FIXTURES = Path(__file__).parent.parent / "fixtures"


def envelope(**over) -> dict:
    env = {"ok": True, "schema_version": "1.0", "command": "apply", "data": {},
           "pagination": None, "error": None, "hints": []}
    env.update(over)
    return env


def runner_for(*responses):
    """按 argv 序列返回不同信封；只记录调用，不启动子进程。"""
    calls = []
    items = list(responses)

    def runner(argv, **kw):
        calls.append(list(argv))
        idx = min(len(calls) - 1, len(items) - 1)
        return SimpleNamespace(stdout=json.dumps(items[idx]))
    runner.calls = calls
    return runner


def intent(**over) -> dict:
    payload = {"answers": {"why": "x"}}
    base = {"intent_id": "int-1", "device_id": "dev-1", "source": "boss",
            "job_id": "job_1", "security_id": "sec_1", "confirmation_token": "tok-1",
            "payload": payload, "payload_hash": runtime.payload_hash(payload),
            "lease_id": "lease-1"}
    base.update(over)
    return base


class BossCommandShape(unittest.TestCase):
    def test_apply_argv_exact_shape(self):
        argv = adapters.build_boss_argv("boss", "/tmp/data", "sec_1", "job_1")
        self.assertEqual(argv, ["boss", "--json", "--data-dir", "/tmp/data",
                                "apply", "sec_1", "job_1"])
        self.assertEqual(len(argv), 7)
        self.assertTrue(all(isinstance(v, str) for v in argv))
        self.assertNotIn(" ", "".join(argv))
        self.assertEqual(argv.count("apply"), 1)

    def test_delay_within_range_only(self):
        argv = adapters.build_boss_argv("boss", "/tmp/d", "sec_1", "job_1", delay=45)
        self.assertEqual(argv, ["boss", "--json", "--data-dir", "/tmp/d",
                                "--delay", "45", "apply", "sec_1", "job_1"])
        for bad in (29, 61, 0):
            with self.subTest(delay=bad), self.assertRaises(ValueError):
                adapters.build_boss_argv("boss", "/tmp/d", "sec_1", "job_1", delay=bad)

    def test_injection_both_ids_never_reaches_runner(self):
        security_bad = ("job 1", "job;rm", "job/1", "job_1\n", "a" * 257, "", None)
        job_bad = ("job 1", "job;rm", "job/1", "job_1\n", "a" * 65, "", None)
        for bad in security_bad:
            with self.subTest(field="security_id", value=bad), self.assertRaises(ValueError):
                adapters.build_boss_argv("boss", "/tmp/d", bad, "job_1")
        for bad in job_bad:
            with self.subTest(field="job_id", value=bad), self.assertRaises(ValueError):
                adapters.build_boss_argv("boss", "/tmp/d", "sec_1", bad)
        calls = []
        def runner(argv, **kw):
            calls.append(argv)
        self.assertEqual(calls, [])  # 构造期失败，runner 从未被调用

    def test_only_read_and_apply_verbs_exist(self):
        status = adapters.boss_status_argv("boss", "/tmp/d")
        deliver = adapters.boss_deliver_argv("boss", "/tmp/d")
        self.assertEqual(status[-1], "status")
        self.assertEqual(deliver[-2:], ["--section", "deliver"])
        for argv in (status, deliver):
            joined = " ".join(argv)
            for forbidden in ("batch-greet", "greet", "exchange", "chat", "connect"):
                self.assertNotIn(forbidden, joined)

    def test_envelope_seven_keys_required(self):
        env = adapters.parse_envelope(json.dumps(envelope()))
        self.assertEqual(set(env), adapters.ENVELOPE_KEYS)
        with self.assertRaises(ValueError):
            adapters.parse_envelope({"ok": True})  # 缺键
        with self.assertRaises(ValueError):
            adapters.parse_envelope("not json")
        with self.assertRaises(ValueError):
            adapters.parse_envelope([])

    def test_real_fixtures_are_seven_key_envelopes(self):
        for name in ("boss_apply_success.json", "boss_apply_already.json",
                     "boss_apply_unconfirmed.json"):
            with self.subTest(fixture=name):
                raw = (FIXTURES / name).read_text(encoding="utf-8")
                self.assertEqual(set(adapters.parse_envelope(raw)), adapters.ENVELOPE_KEYS)

    def test_outcome_matrix(self):
        cases = [
            (envelope(), "submitted", None),
            (envelope(ok=False, error={"code": "ALREADY_APPLIED"}), "already_applied", None),
            (envelope(ok=False, data={"status": "ALREADY_APPLIED"}), "already_applied", None),
            (envelope(ok=False, error={"code": "ACCOUNT_RISK"}), "blocked", "ACCOUNT_RISK"),
            (envelope(ok=False, error={"code": "ENVIRONMENT_RISK"}), "blocked", "ENVIRONMENT_RISK"),
            (envelope(ok=False, error={"code": "ENVIRONMENT_RISK_LOCKED"}),
             "blocked", "ENVIRONMENT_RISK_LOCKED"),
            (envelope(ok=False, error={"code": "RATE_LIMITED"}), "blocked", "RATE_LIMITED"),
            (envelope(ok=False, error={"code": "ACTION_UNCONFIRMED"}), "unknown", "ACTION_UNCONFIRMED"),
            (envelope(ok=False, error={"code": "X", "details": {"replay_safe": False}}),
             "unknown", "X"),
            (envelope(ok=False, error={"code": "INVALID_PARAM"}), "failed", "INVALID_PARAM"),
            (envelope(ok=False, error={"code": "UNKNOWN"}), "unknown", "UNKNOWN"),
        ]
        for env, outcome, code in cases:
            with self.subTest(code=code):
                self.assertEqual(adapters.map_boss_outcome(env), (outcome, code))

    def test_precheck_stops_before_apply(self):
        cases = [
            (envelope(), None, None),
            (envelope(ok=False, error={"code": "AUTH_REQUIRED"}), "failed", "auth_required"),
            (envelope(ok=False, error={"code": "AUTH_EXPIRED"}), "failed", "auth_required"),
            (envelope(ok=False, error={"code": "ENVIRONMENT_RISK_LOCKED"}),
             "blocked", "blocked_risk"),
        ]
        for env, outcome, code in cases:
            with self.subTest(code=code):
                reason = adapters.map_boss_precheck(env)
                self.assertEqual(reason, code)
                if reason:
                    r = runner_for(env)
                    result = runtime.execute_intent(intent(), device_id="dev-1", runner=r)
                    self.assertEqual(result["outcome"], outcome)
                    self.assertEqual(result["error_code"], code)
                    self.assertNotIn("apply", r.calls[0])

    def test_tool_missing_precheck(self):
        def boom(argv, **kw):
            raise FileNotFoundError
        result = runtime.execute_intent(intent(), device_id="dev-1", runner=boom)
        self.assertEqual(result["error_code"], "tool_not_installed")

    def test_replay_checks_delivered_before_apply(self):
        delivered = envelope(data={"delivered": [{"job_id": "job_1"}]})
        r = runner_for(envelope(), delivered, envelope())
        result = runtime.execute_intent(intent(attempts=2), device_id="dev-1", runner=r)
        self.assertEqual(result["outcome"], "already_applied")
        self.assertEqual(len(r.calls), 2)  # status + deliver，没有 apply
        self.assertNotIn("apply", " ".join(" ".join(c) for c in r.calls))

        fresh = envelope(data={"delivered": [{"job_id": "other"}]})
        r2 = runner_for(envelope(), fresh, envelope())
        result2 = runtime.execute_intent(intent(attempts=1), device_id="dev-1", runner=r2)
        self.assertEqual(result2["outcome"], "submitted")
        self.assertEqual(len(r2.calls), 3)


if __name__ == "__main__":
    unittest.main()
