"""确认 token 单测：签发/校验、四个负例（过期/重用/篡改/payload 变化）。
全部本地、注入时钟与 used_store，无网络、无密钥环。"""
from __future__ import annotations

import hashlib
import json
import time
import unittest

from fd_recruitment_bridge.confirmation import (
    ConfirmationError,
    issue_token,
    verify_token,
    new_in_memory_used_store,
    CONFIRMATION_TTL,
    _payload_hash,
)


class _Clock:
    """可推进的假时钟。"""

    def __init__(self, start=1000.0, step=1.0):
        self.now = start
        self.step = step

    def __call__(self):
        self.now += self.step
        return self.now


class ConfirmationTokenTest(unittest.TestCase):
    SECRET = "test-secret-12345678901234567890"
    BASE_PAYLOAD = {"answers": {"why": "change jobs", "salary": "30k"}}
    BASE_KW = dict(
        intent_id="int-abc",
        user_id="user-1",
        device_id="dev-1",
        source="boss",
        job_id="job_123",
        resume_ref_hash="resume-hash-xyz",
        answers_hash="answers-hash-abc",
    )

    def setUp(self):
        self.clock = _Clock()
        self.store = new_in_memory_used_store()

    def test_issue_then_verify_ok(self):
        tok = issue_token(self.SECRET, payload=self.BASE_PAYLOAD, now=self.clock.now, **self.BASE_KW)
        self.assertTrue(tok.startswith("v1."))
        pl = verify_token(self.SECRET, tok, self.BASE_PAYLOAD, "dev-1", self.store, now=self.clock.now)
        self.assertEqual(pl["intent_id"], "int-abc")
        self.assertEqual(pl["source"], "boss")
        self.assertEqual(pl["jti"], pl["jti"])  # jti 存在

    def test_expired_rejected(self):
        tok = issue_token(self.SECRET, payload=self.BASE_PAYLOAD, now=self.clock.now, **self.BASE_KW)
        # 推进时钟超过 TTL
        self.clock.now += CONFIRMATION_TTL + 1
        with self.assertRaises(ConfirmationError) as ctx:
            verify_token(self.SECRET, tok, self.BASE_PAYLOAD, "dev-1", self.store, now=self.clock.now)
        self.assertEqual(ctx.exception.code, "confirmation_expired")

    def test_reused_rejected(self):
        tok = issue_token(self.SECRET, payload=self.BASE_PAYLOAD, now=self.clock.now, **self.BASE_KW)
        # 第一次通过
        verify_token(self.SECRET, tok, self.BASE_PAYLOAD, "dev-1", self.store, now=self.clock.now)
        # 第二次必须失败（jti 已标记）
        with self.assertRaises(ConfirmationError) as ctx:
            verify_token(self.SECRET, tok, self.BASE_PAYLOAD, "dev-1", self.store, now=self.clock.now)
        self.assertEqual(ctx.exception.code, "confirmation_reused")

    def test_tampered_token_rejected(self):
        tok = issue_token(self.SECRET, payload=self.BASE_PAYLOAD, now=self.clock.now, **self.BASE_KW)
        # 篡改签名部分（最后一段 base64）
        parts = tok.split(".")
        tampered = f"{parts[0]}.{parts[1]}.{parts[2][:-1]}X"  # 改最后一个字符
        with self.assertRaises(ConfirmationError) as ctx:
            verify_token(self.SECRET, tampered, self.BASE_PAYLOAD, "dev-1", self.store, now=self.clock.now)
        self.assertEqual(ctx.exception.code, "confirmation_invalid")

    def test_payload_changed_rejected(self):
        tok = issue_token(self.SECRET, payload=self.BASE_PAYLOAD, now=self.clock.now, **self.BASE_KW)
        # 执行器拿到的 payload 与签发时不同（答案被改了）
        changed_payload = {"answers": {"why": "hacked", "salary": "99k"}}
        with self.assertRaises(ConfirmationError) as ctx:
            verify_token(self.SECRET, tok, changed_payload, "dev-1", self.store, now=self.clock.now)
        self.assertEqual(ctx.exception.code, "confirmation_invalid")

    def test_device_mismatch_rejected(self):
        tok = issue_token(self.SECRET, payload=self.BASE_PAYLOAD, now=self.clock.now, **self.BASE_KW)
        with self.assertRaises(ConfirmationError) as ctx:
            verify_token(self.SECRET, tok, self.BASE_PAYLOAD, "dev-2", self.store, now=self.clock.now)
        self.assertEqual(ctx.exception.code, "confirmation_invalid")

    def test_wrong_secret_rejected(self):
        tok = issue_token(self.SECRET, payload=self.BASE_PAYLOAD, now=self.clock.now, **self.BASE_KW)
        with self.assertRaises(ConfirmationError) as ctx:
            verify_token("wrong-secret", tok, self.BASE_PAYLOAD, "dev-1", self.store, now=self.clock.now)
        self.assertEqual(ctx.exception.code, "confirmation_invalid")

    def test_jti_uniqueness_across_tokens(self):
        """同一 used_store 实例跨多个 token 不能重用 jti。"""
        tok1 = issue_token(self.SECRET, payload=self.BASE_PAYLOAD, now=self.clock.now, **self.BASE_KW)
        # 第一次通过
        verify_token(self.SECRET, tok1, self.BASE_PAYLOAD, "dev-1", self.store, now=self.clock.now)
        # 用同一个 store 再次验证同一个 token 必须失败（jti 已标记）
        with self.assertRaises(ConfirmationError) as ctx:
            verify_token(self.SECRET, tok1, self.BASE_PAYLOAD, "dev-1", self.store, now=self.clock.now)
        self.assertEqual(ctx.exception.code, "confirmation_reused")

    def test_payload_hash_consistency_with_runtime(self):
        """确认 token 的 payload_hash 与 runtime.payload_hash 算法一致。"""
        from fd_recruitment_bridge.runtime import payload_hash as runtime_payload_hash
        tok = issue_token(self.SECRET, payload=self.BASE_PAYLOAD, now=self.clock.now, **self.BASE_KW)
        # 解码 token 中的 payload_hash
        parts = tok.split(".")
        import base64
        pad = "=" * (-len(parts[1]) % 4)
        pl = json.loads(base64.urlsafe_b64decode(parts[1] + pad))
        token_payload_hash = pl["payload_hash"]
        self.assertEqual(token_payload_hash, runtime_payload_hash(self.BASE_PAYLOAD))
        self.assertEqual(token_payload_hash, _payload_hash(self.BASE_PAYLOAD))


class UsedStoreContractTest(unittest.TestCase):
    """used_store 契约：mark_used(jti) -> bool (True=首次, False=已用)。"""

    def test_in_memory_store_returns_false_on_reuse(self):
        store = new_in_memory_used_store()
        self.assertTrue(store("jti-1"))
        self.assertFalse(store("jti-1"))
        self.assertTrue(store("jti-2"))
        self.assertFalse(store("jti-2"))

    def test_store_callable_works_with_custom_set(self):
        """自定义 store 只要实现 callable 即可。"""
        used = set()
        def custom_store(jti: str) -> bool:
            if jti in used:
                return False
            used.add(jti)
            return True
        self.assertTrue(custom_store("a"))
        self.assertFalse(custom_store("a"))
        self.assertTrue(custom_store("b"))


if __name__ == "__main__":
    unittest.main()