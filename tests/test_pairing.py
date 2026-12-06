"""配对/撤销安全单测：码过期、复用、token 哈希 + 权限 600 + revoke 后失效。
全部本地、注入时钟与临时目录，无网络。"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from fd_recruitment_bridge.pairing import PairingStore, PAIRING_TTL


class _Clock:
    """可推进的假时钟：now 从 1000.0 起，step 控制每次 tick。"""

    def __init__(self, start=1000.0, step=1.0):
        self.now = start
        self.step = step

    def __call__(self):
        self.now += self.step
        return self.now


class PairingCodeSecurity(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = str(Path(self._tmp.name))
        self.clock = _Clock()
        self.store = PairingStore(self.dir, clock=self.clock)

    def test_expired_code_rejected(self):
        # now=1000.0（首次 consume 前），签发于 100 - TTL 边界外即过期
        self.assertFalse(self.store.consume("code-1", 1000.0 - PAIRING_TTL))
        self.assertFalse(self.store.pair("code-1", 1000.0 - PAIRING_TTL,
                                         "dev-1", "tok"))

    def test_code_reuse_rejected(self):
        self.assertTrue(self.store.pair("code-1", 1000.0, "dev-1", "tok"))
        # 同一码第二次兑换必须被拒（防重放）
        self.assertFalse(self.store.pair("code-1", 1000.0, "dev-1", "tok-2"))
        self.assertFalse(self.store.pair("code-1", 1000.0, "dev-1", "tok-2"))

    def test_token_stored_as_hash_not_plaintext(self):
        secret = "s3cret-super-secret-token"
        self.assertTrue(self.store.pair("code-1", 1000.0, "dev-1", secret))
        raw = Path(self.dir, "device-dev-1.json").read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)                       # 明文不落盘
        record = json.loads(raw)
        self.assertEqual(record["token_hash"],
                         hashlib.sha256(secret.encode("utf-8")).hexdigest())
        self.assertTrue(self.store.verify_token("dev-1", secret))
        self.assertFalse(self.store.verify_token("dev-1", "wrong-token"))

    def test_permission_0600(self):
        self.assertTrue(self.store.pair("code-1", 1000.0, "dev-1", "tok"))
        mode = os.stat(Path(self.dir, "device-dev-1.json")).st_mode
        self.assertEqual(stat.S_IMODE(mode), 0o600)

    def test_revoke_invalidates_token(self):
        self.assertTrue(self.store.pair("code-1", 1000.0, "dev-1", "tok"))
        self.assertTrue(self.store.verify_token("dev-1", "tok"))
        self.assertTrue(self.store.revoke("dev-1"))
        self.assertFalse(self.store.verify_token("dev-1", "tok"))  # revoke 后一律失败
        self.assertFalse(self.store.revoke("dev-1"))  # 二次撤销幂等


if __name__ == "__main__":
    unittest.main()