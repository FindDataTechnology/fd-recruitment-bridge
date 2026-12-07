"""§8.1 配对/撤销安全单测：过期、复用、错用户、token 哈希、600、revoke 后 401。

本地假时钟 + 假 transport + 临时目录；无网络、无真实子进程。
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fd_recruitment_bridge import cli
from fd_recruitment_bridge.cloud import CloudClient, CloudError
from fd_recruitment_bridge.credentials import CredentialError, Credentials, FileStore
from fd_recruitment_bridge.pairing import PAIRING_TTL, PairingStore
from fd_recruitment_bridge.runtime import run

CODE = "12345678"
ISSUED = 1000.0


def _transport(status, body=None):
    return lambda method, path, payload, timeout: (status, body)


class PairingCodeSecurity(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name
        self.now = ISSUED
        self.store = PairingStore(self.dir, clock=lambda: self.now)

    def test_expired_code_maps_to_pairing_code_expired(self):
        # 云端 410 必须报 spec 里的码名，不能笼统降成 pairing_code_invalid
        with self.assertRaises(CloudError) as ctx:
            CloudClient("https://x", "", transport=_transport(
                410, {"error": "pairing_code_expired"})).pair(CODE)
        self.assertEqual(ctx.exception.code, "pairing_code_expired")

    def test_expired_code_at_ttl_boundary_local(self):
        self.now = ISSUED + PAIRING_TTL  # 恰好 10 分钟即过期
        self.assertFalse(self.store.consume(CODE, ISSUED))

    def test_reused_code_maps_to_pairing_code_used(self):
        with self.assertRaises(CloudError) as ctx:
            CloudClient("https://x", "", transport=_transport(
                409, {"error": "pairing_code_used"})).pair(CODE)
        self.assertEqual(ctx.exception.code, "pairing_code_used")

    def test_wrong_user_cannot_redeem_code(self):
        self.store.issue(CODE, "user-A", ISSUED)
        self.assertFalse(self.store.pair(CODE, ISSUED, "dev-1", "tok", user_id="user-B"))
        self.assertTrue(self.store.pair(CODE, ISSUED, "dev-1", "tok", user_id="user-A"))
        # 领取后换用户再来也不行
        self.assertFalse(self.store.pair(CODE, ISSUED, "dev-1", "tok2", user_id="user-B"))

    def test_token_stored_as_peppered_hash_not_plaintext(self):
        store = PairingStore(self.dir, clock=lambda: self.now, pepper="server-pepper")
        token = "device-token-plaintext"
        self.assertTrue(store.pair(CODE, ISSUED, "dev-1", token))
        raw = Path(self.dir, "device-dev-1.json").read_text(encoding="utf-8")
        self.assertNotIn(token, raw)
        record = json.loads(raw)
        self.assertEqual(record["token_hash"],
                         hashlib.sha256((token + "server-pepper").encode()).hexdigest())
        self.assertTrue(store.verify_token("dev-1", token))
        self.assertFalse(store.verify_token("dev-1", "wrong-token"))

    def test_pairing_files_are_mode_0600(self):
        self.store.issue(CODE, "user-A", ISSUED)
        self.assertTrue(self.store.pair(CODE, ISSUED, "dev-1", "tok", user_id="user-A"))
        files = [p for p in Path(self.dir).iterdir() if p.is_file()]
        self.assertTrue(files)
        for path in files:
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, path.name)

    def test_credential_file_0644_denied(self):
        store = FileStore(self.dir)
        store.save(Credentials("dev-1", "tok"))
        os.chmod(store.path, 0o644)
        with self.assertRaises(CredentialError) as ctx:
            store.load()
        self.assertEqual(ctx.exception.code, "bridge_permission_denied")


class RevokedDeviceSecurity(unittest.TestCase):
    def test_revoke_401_stops_claim_loop_without_report(self):
        calls = []

        def transport(method, path, payload, timeout):
            calls.append(path)
            return 401, None

        client = CloudClient("https://x", "revoked-token", transport=transport)
        with self.assertRaises(CloudError) as ctx:
            client.claim()
        self.assertEqual(ctx.exception.code, "device_revoked")
        self.assertEqual(run(client=client, device_id="dev-1", sleep=lambda _s: None), 2)
        # claim 只调用两次（一次显式断言、一次 run），撤销后不重试、不回传结果
        self.assertEqual(calls, ["/v1/bridge/intents/claim"] * 2)

    def test_revoke_deletes_local_token_and_blocks_later_run(self):
        with tempfile.TemporaryDirectory() as d:
            store = FileStore(d)
            store.save(Credentials("dev-1", "tok"))
            args = SimpleNamespace(base_url="https://x", data_dir="")
            with mock.patch.object(cli, "get_store", return_value=store), \
                    mock.patch.object(cli.CloudClient, "revoke", return_value=True):
                self.assertEqual(cli._revoke_cmd(args), 0)
            self.assertIsNone(store.load())  # 本机明文 token 一定被清
            with mock.patch.dict("os.environ", {"FD_BRIDGE_TOKEN": "",
                                                "FD_BRIDGE_DEVICE_ID": "",
                                                "FD_BRIDGE_CONFIG_DIR": d}):
                with mock.patch.object(cli, "run", return_value=0) as runner:
                    cli.run_cmd(["run", "--base-url", "https://x", "--once"])
                runner.assert_not_called()  # 撤销后无 token 不得进入执行器


if __name__ == "__main__":
    unittest.main()
