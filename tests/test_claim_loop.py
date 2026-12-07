"""claim loop §3.1 单测：云端四态、退避序列、意图校验门、SIGINT 干净退出。

传输层用本地假传输（`transport(method, path, body, timeout) -> (status, body)`）。
本切片按仓库约定（pyproject：只用标准库）不引入 httpx；该假传输与
`httpx.MockTransport` 的 handler 同形，同样不碰真网络。
"""
from __future__ import annotations

import json
import os
import signal
import unittest
from types import SimpleNamespace

from fd_recruitment_bridge import adapters, runtime
from fd_recruitment_bridge.cloud import CloudClient, CloudError

DEVICE = "dev-1"
TOKEN = "tok-1"
CLAIM_PATH = "/v1/bridge/intents/claim"


def intent(**over) -> dict:
    payload = {"answers": {"why": "x"}}
    base = {
        "intent_id": "int-1",
        "device_id": DEVICE,
        "source": "boss",
        "job_id": "job_1",
        "security_id": "sec_1",
        "confirmation_token": "cfm-1",
        "payload": payload,
        "payload_hash": runtime.payload_hash(payload),
        "lease_id": "lease-1",
    }
    base.update(over)
    return base


def envelope() -> dict:
    return {"ok": True, "schema_version": "1.0", "command": "apply", "data": {},
            "pagination": None, "error": None, "hints": []}


class FakeTransport:
    """路由表假传输：`routes(method, path, body) -> (status, body)`，并记录调用。"""

    def __init__(self, routes):
        self._routes = routes
        self.calls: list[tuple[str, str, float]] = []

    def __call__(self, method: str, path: str, body, timeout: float):
        self.calls.append((method, path, timeout))
        return self._routes(method, path, body)


def route_for(claim, result=(200, {"status": "ok"})):
    def routes(method, path, body):
        if path == CLAIM_PATH:
            return claim
        if path.endswith("/result"):
            return result
        return (404, None)
    return routes


def runner_returning(e=None):
    calls = []

    def runner(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(stdout=json.dumps(e or envelope()))
    runner.calls = calls
    return runner


class CloudClaimStates(unittest.TestCase):
    """§3.1：mock 服务端 204/200/401/409 四态。"""

    def _client(self, transport):
        return CloudClient("https://cloud.test", TOKEN, transport=transport)

    def test_204_is_idle(self):
        client = self._client(FakeTransport(route_for((204, None))))
        self.assertIsNone(client.claim(timeout=25.0))

    def test_200_returns_intent(self):
        want = intent()
        client = self._client(FakeTransport(route_for((200, want))))
        self.assertEqual(client.claim(timeout=25.0), want)

    def test_401_maps_to_device_revoked(self):
        client = self._client(FakeTransport(route_for((401, {"error": "revoked"}))))
        with self.assertRaises(CloudError) as ctx:
            client.claim()
        self.assertEqual(ctx.exception.code, "device_revoked")
        self.assertEqual(ctx.exception.status, 401)

    def test_409_maps_to_write_disabled(self):
        client = self._client(FakeTransport(route_for((409, {"error": "off"}))))
        with self.assertRaises(CloudError) as ctx:
            client.claim()
        self.assertEqual(ctx.exception.code, "write_disabled")
        self.assertEqual(ctx.exception.status, 409)

    def test_claim_uses_25s_long_poll_timeout(self):
        transport = FakeTransport(route_for((204, None)))
        client = self._client(transport)
        client.claim()
        self.assertEqual(transport.calls, [("POST", CLAIM_PATH, 25.0)])

    def test_report_does_not_retry_409_already_recorded(self):
        transport = FakeTransport(route_for((204, None), result=(409, {"status": "already_recorded"})))
        client = self._client(transport)
        self.assertEqual(client.report("int-1", {"outcome": "submitted"}),
                         {"status": "already_recorded"})
        self.assertEqual(len(transport.calls), 1)


class BackoffSequence(unittest.TestCase):
    def test_idle_back_off_is_1_2_5_10_30_then_capped(self):
        sleeps: list[float] = []
        polls = [0]

        class Empty:
            def claim(self, timeout=25.0):
                polls[0] += 1
                if polls[0] > len(runtime.BACKOFF) + 1:
                    raise CloudError("claim_failed", 500)
                return None

            def report(self, *a, **kw):
                raise AssertionError("空转不得回传")

        code = runtime.run(client=Empty(), device_id=DEVICE, sleep=sleeps.append)
        self.assertEqual(code, 2)
        self.assertEqual(sleeps, [1, 2, 5, 10, 30, 30])

    def test_back_off_resets_when_an_intent_arrives(self):
        sleeps: list[float] = []
        polls = [0]

        class Alternating:
            def claim(self, timeout=25.0):
                polls[0] += 1
                if polls[0] > 4:
                    raise CloudError("claim_failed", 500)
                return intent(intent_id=f"int-{polls[0]}") if polls[0] % 2 == 1 else None

            def heartbeat(self, intent_id, lease_id, timeout=10.0):
                return None

            def report(self, *a, **kw):
                return {"status": "ok"}

        code = runtime.run(client=Alternating(), device_id=DEVICE, sleep=sleeps.append,
                           runner=runner_returning())
        self.assertEqual(code, 2)  # 末次以 500 收束
        self.assertEqual(sleeps[0], 1)   # 首次空转退避
        self.assertEqual(sleeps[-1], 1)  # intent 后 idle 重置


class IntentDelivery(unittest.TestCase):
    """§3.1：收到 intent -> 校验 -> 执行 -> 回传，走真实 CloudClient。"""

    def test_intent_is_executed_and_reported(self):
        transport = FakeTransport(route_for((200, intent()), result=(200, {"status": "ok"})))
        runner = runner_returning()
        with runtime.signal_stop() as stop:
            code = runtime.run(client=CloudClient("https://cloud.test", TOKEN,
                                                  transport=transport),
                               device_id=DEVICE, sleep=lambda _s: None, runner=runner,
                               once=True, stop=stop)
        self.assertEqual(code, 0)
        apply_calls = [c for c in runner.calls if "apply" in c]
        self.assertEqual(apply_calls[0][-3:], ["apply", "sec_1", "job_1"])
        result_path = [c[1] for c in transport.calls if c[1].endswith("/result")][0]
        self.assertEqual(result_path, f"/v1/bridge/intents/int-1/result")

    def test_validation_failure_runs_no_subprocess(self):
        """校验钩子不通过 -> 不执行、只回传结构化失败。"""
        transport = FakeTransport(route_for((200, intent()), result=(200, {"status": "ok"})))
        runner = runner_returning()
        with runtime.signal_stop() as stop:
            runtime.run(client=CloudClient("https://cloud.test", TOKEN,
                                           transport=transport),
                        device_id=DEVICE, sleep=lambda _s: None, runner=runner,
                        once=True, token_gate=lambda: False, stop=stop)
        self.assertEqual(runner.calls, [])
        body = transport.calls  # 仅 claim + 一次回传
        self.assertEqual(len(body), 2)

    def test_gate_from_pairing_blocks_revoked_device(self):
        """与 pairing.py 的门衔接：token 撤销后该意图一律不执行。"""
        import tempfile
        import time

        from fd_recruitment_bridge import pairing

        with tempfile.TemporaryDirectory() as state_dir:
            store = pairing.PairingStore(state_dir)
            store.pair("code-1", time.time() - 10, DEVICE, TOKEN)
            store.revoke(DEVICE)
            self.assertFalse(store.verify_token(DEVICE, TOKEN))

            runner = runner_returning()
            client = _ClientReturning(intent())
            with runtime.signal_stop() as stop:
                runtime.run(client=client, device_id=DEVICE, sleep=lambda _s: None,
                            runner=runner, once=True,
                            token_gate=lambda: store.verify_token(DEVICE, TOKEN), stop=stop)
        self.assertEqual(runner.calls, [])
        self.assertEqual(client.reports, [("int-1", "device_revoked")])


class _ClientReturning:
    def __init__(self, intent_):
        self._intent = intent_
        self.reports = []

    def claim(self, timeout=25.0):
        return self._intent

    def heartbeat(self, intent_id, lease_id, timeout=10.0):
        return None

    def report(self, intent_id, result, timeout=15.0):
        self.reports.append((intent_id, result["error_code"]))
        return {"status": "ok"}


class GracefulExit(unittest.TestCase):
    """SIGINT：置位停止标志后干净退出（退出码 0），不启动新的执行、不回传。"""

    def test_sigint_during_claim_stops_before_executing(self):
        delivered = []

        def routes(method, path, body):
            if path == CLAIM_PATH:
                os.kill(os.getpid(), signal.SIGINT)
                delivered.append("sigint")
                return (200, intent())
            return (200, {"status": "ok"})

        runner = runner_returning()
        transport = FakeTransport(routes)
        original = signal.getsignal(signal.SIGINT)
        with runtime.signal_stop() as stop:
            code = runtime.run(client=CloudClient("https://cloud.test", TOKEN,
                                                  transport=transport),
                               device_id=DEVICE, sleep=lambda _s: None, runner=runner,
                               stop=stop)
        self.assertEqual(delivered, ["sigint"])
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])
        self.assertEqual([c[1] for c in transport.calls if c[1].endswith("/result")], [])
        self.assertIs(signal.getsignal(signal.SIGINT), original)

    def test_sigint_while_idle_returns_zero(self):
        def routes(method, path, body):
            if path == CLAIM_PATH:
                os.kill(os.getpid(), signal.SIGINT)
                return (204, None)
            return (204, None)

        with runtime.signal_stop() as stop:
            code = runtime.run(client=CloudClient("https://cloud.test", TOKEN,
                                                  transport=FakeTransport(routes)),
                               device_id=DEVICE, sleep=lambda _s: None, stop=stop)
        self.assertEqual(code, 0)

    def test_signal_stop_does_not_break_once(self):
        transport = FakeTransport(route_for((200, intent())))
        runner = runner_returning()
        with runtime.signal_stop() as stop:
            code = runtime.run(client=CloudClient("https://cloud.test", TOKEN,
                                                  transport=transport),
                               device_id=DEVICE, once=True, sleep=lambda _s: None,
                               runner=runner, stop=stop)
        self.assertEqual(code, 0)
        # §4.2 precheck adds a read-only `boss status` before the apply.
        apply_calls = [c for c in runner.calls if "apply" in c]
        self.assertEqual(len(apply_calls), 1)


class ValidationHook(unittest.TestCase):
    def test_well_formed_intent_passes(self):
        self.assertIsNone(runtime.validate_intent(intent(), device_id=DEVICE))

    def test_each_gate_returns_its_code(self):
        cases = [
            (intent(device_id="other"), DEVICE, None, "device_mismatch"),
            (intent(), DEVICE, lambda: False, "device_revoked"),
            (intent(source="indeed"), DEVICE, None, "unsupported_source"),
            (intent(confirmation_token=""), DEVICE, None, "confirmation_invalid"),
            (intent(payload={"answers": {"why": "y"}}), DEVICE, None, "confirmation_invalid"),
        ]
        for bad, dev, gate, want in cases:
            with self.subTest(gate=want):
                self.assertEqual(runtime.validate_intent(bad, device_id=dev,
                                                        token_gate=gate), want)

    def test_allowlist_is_fixed(self):
        self.assertEqual(adapters.ALLOWED, {"boss": "apply",
                                            "linkedin": "submit_easy_apply"})


if __name__ == "__main__":
    unittest.main()
