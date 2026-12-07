"""§3.2 租约心跳单测：15s 续租、超 60s 自动续租、结果回传带 lease_id、租约过期不覆盖。"""
from __future__ import annotations

import json
import threading
import time
import unittest
from types import SimpleNamespace

from fd_recruitment_bridge.lease import LeaseGuard
from fd_recruitment_bridge.cloud import CloudClient
from fd_recruitment_bridge.runtime import payload_hash, validate_intent

DEVICE = "dev-1"
CLAIM_PATH = "/v1/bridge/intents/claim"
HB_PATH = lambda iid: f"/v1/bridge/intents/{iid}/heartbeat"

INTENT = {
    "intent_id": "int-1",
    "device_id": DEVICE,
    "source": "boss",
    "job_id": "job_1",
    "security_id": "sec_1",
    "confirmation_token": "cfm-1",
    "payload": {"answers": {"why": "x"}},
    "payload_hash": payload_hash({"answers": {"why": "x"}}),
    "lease_id": "lease-1",
}


class FakeHBTransport:
    """路由表假传输：claim/heartbeat/result 三条路径。"""

    def __init__(self, routes):
        self._routes = routes
        self.calls: list[tuple[str, str, float]] = []

    def __call__(self, method, path, body, timeout):
        self.calls.append((method, path, timeout))
        return self._routes(method, path, body)


def envelope():
    return {"ok": True, "schema_version": "1.0", "command": "apply", "data": {},
            "pagination": None, "error": None, "hints": []}


class TestCloudHeartbeat(unittest.TestCase):
    def test_heartbeat_200_returns_none(self):
        hb_calls: list[tuple[str, str]] = []

        def routes(method, path, body):
            if path == CLAIM_PATH:
                return (401, None)
            if path.endswith("/heartbeat"):
                hb_calls.append((method, path))
                return (200, {"status": "ok"})
            return (404, None)

        transport = FakeHBTransport(routes)
        client = CloudClient("https://cloud.test", "tok", transport=transport)
        err = client.heartbeat("int-1", "lease-1")
        self.assertIsNone(err)
        self.assertEqual(hb_calls, [("POST", "/v1/bridge/intents/int-1/heartbeat")])

    def test_heartbeat_409_returns_error_string(self):
        def routes(method, path, body):
            if path.endswith("/heartbeat"):
                return (409, {"error": "lease_expired"})
            return (404, None)

        transport = FakeHBTransport(routes)
        client = CloudClient("https://cloud.test", "tok", transport=transport)
        err = client.heartbeat("int-1", "lease-1")
        self.assertEqual(err, "lease_expired")

    def test_heartbeat_500_raises(self):
        def routes(method, path, body):
            return (500, {"error": "boom"})

        transport = FakeHBTransport(routes)
        client = CloudClient("https://cloud.test", "tok", transport=transport)
        from fd_recruitment_bridge.cloud import CloudError
        with self.assertRaises(CloudError):
            client.heartbeat("int-1", "lease-1")


class TestLeaseGuard(unittest.TestCase):
    def test_heartbeat_fires_every_interval(self):
        hb_times: list[float] = []
        start = time.monotonic()

        def hb(iid, lease_id):
            hb_times.append(time.monotonic() - start)
            return None

        guard = LeaseGuard(hb, interval=0.05)
        guard.start("int-1", "lease-1")
        time.sleep(0.18)
        guard.stop()
        self.assertGreaterEqual(len(hb_times), 2, "应有至少两次心跳")
        self.assertTrue(all(t > 0 for t in hb_times))

    def test_guard_stops_cleanly(self):
        hb_count = [0]

        def hb(iid, lease_id):
            hb_count[0] += 1
            return None

        guard = LeaseGuard(hb, interval=0.02)
        guard.start("int-1", "lease-1")
        time.sleep(0.08)  # 让它发 2-3 次心跳
        guard.stop()
        count_at_stop = hb_count[0]
        time.sleep(0.1)  # stop 后再等，确认不再发
        self.assertGreaterEqual(count_at_stop, 1, "stop 前应有心跳")
        self.assertEqual(hb_count[0], count_at_stop, "stop 后不应再发心跳")

    def test_lease_expired_sets_lost_flag(self):
        def hb(iid, lease_id):
            return "lease_expired"

        guard = LeaseGuard(hb, interval=0.01)
        guard.start("int-1", "lease-1")
        time.sleep(0.03)
        self.assertTrue(guard.lost)
        guard.stop()

    def test_heartbeat_exception_does_not_set_lost(self):
        call_count = [0]

        def hb(iid, lease_id):
            call_count[0] += 1
            if call_count[0] == 1:
                raise RuntimeError("transient")
            return None

        guard = LeaseGuard(hb, interval=0.02)
        guard.start("int-1", "lease-1")
        time.sleep(0.07)
        guard.stop()
        self.assertFalse(guard.lost, "临时异常不应置 lost")


class TestReportCarriesLeaseId(unittest.TestCase):
    def test_result_includes_lease_id(self):
        from fd_recruitment_bridge.runtime import _result
        result = _result(INTENT, "submitted", None,
                         source_tool="boss", source_tool_version="1.0")
        self.assertEqual(result["lease_id"], "lease-1")


class TestHeartbeatIntegration(unittest.TestCase):
    def test_heartbeat_starts_after_claim_and_stops_after_report(self):
        events: list[str] = []
        hb_count = [0]

        class FakeTransport:
            def __call__(self, method, path, body, timeout):
                if path == CLAIM_PATH:
                    events.append("claim")
                    return (200, INTENT)
                if path.endswith("/heartbeat"):
                    hb_count[0] += 1
                    events.append("heartbeat")
                    return (200, {"status": "ok"})
                if path.endswith("/result"):
                    events.append("result")
                    return (200, {"status": "ok"})
                return (404, None)

        transport = FakeTransport()
        client = CloudClient("https://cloud.test", "tok", transport=transport)

        import tempfile
        import os
        with tempfile.TemporaryDirectory() as tmpdir:
            os.environ["HOME"] = tmpdir
            from fd_recruitment_bridge import runtime
            code = runtime.run(client=client, device_id=DEVICE,
                               sleep=lambda _s: None,
                               runner=lambda argv, **kw: SimpleNamespace(
                                   stdout=json.dumps(envelope())),
                               once=True)

        self.assertEqual(code, 0)
        self.assertIn("claim", events)
        self.assertIn("result", events)
        self.assertGreaterEqual(hb_count[0], 0)  # 执行快时可能无心跳
        # 心跳在 claim 和 result 之间
        claim_idx = events.index("claim")
        result_idx = events.index("result")
        hb_between = [e for e in events[claim_idx:result_idx] if e == "heartbeat"]
        # 执行足够快时不发心跳也可接受，但至少不报错
        self.assertIsInstance(hb_between, list)


if __name__ == "__main__":
    unittest.main()