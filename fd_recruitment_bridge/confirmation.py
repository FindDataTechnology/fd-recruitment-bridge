"""确认 token：HMAC-SHA256、5 分钟 TTL、一次性 jti、绑定 payload。

云端签发、本机执行器校验；两端同密钥。用途：
- 云端 `confirm_application_intent` 签发
- 执行器 `execute_intent` 校验（已在 runtime._result 中做 payload_hash 校验，此处补齐签名/过期/jti）
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Callable

CONFIRMATION_TTL = 300  # 5 分钟
VERSION = 1

# 用于标记 jti 已用的存储协议：mark_used(jti) -> bool（True=首次用，False=已用过）
# 云端用 Redis/Postgres；单测用内存 set。
ConfirmationUsedStore = Callable[[str], bool]


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _payload_hash(payload: dict) -> str:
    """payload 的规范化 SHA256（与 runtime.payload_hash 一致）。"""
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _token_payload(intent_id: str, user_id: str, device_id: str, source: str,
                   job_id: str, resume_ref_hash: str, answers_hash: str,
                   payload: dict, exp: int, jti: str) -> dict:
    return {
        "v": VERSION,
        "intent_id": intent_id,
        "user_id": user_id,
        "device_id": device_id,
        "source": source,
        "job_id": job_id,
        "resume_ref_hash": resume_ref_hash,
        "answers_hash": answers_hash,
        "payload_hash": _payload_hash(payload),
        "exp": exp,
        "jti": jti,
    }


def _sign(secret: str, payload_bytes: bytes) -> bytes:
    return hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).digest()


def _verify_sign(secret: str, payload_bytes: bytes, sig: bytes) -> bool:
    expected = _sign(secret, payload_bytes)
    return hmac.compare_digest(expected, sig)


class ConfirmationError(Exception):
    """确认 token 校验失败。code 对齐 change 的错误码枚举。"""
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def issue_token(secret: str,
                intent_id: str,
                user_id: str,
                device_id: str,
                source: str,
                job_id: str,
                resume_ref_hash: str,
                answers_hash: str,
                payload: dict,
                *,
                ttl: int = CONFIRMATION_TTL,
                now: float = time.time(),
                jti: str | None = None) -> str:
    """签发确认 token（紧凑 base64url）。

    返回 token 字符串：`v1.<payload_b64>.<sig_b64>`。
    """
    exp = int(now + ttl)
    if jti is None:
        jti = hashlib.sha256(f"{intent_id}:{exp}:{now}".encode("utf-8")).hexdigest()[:16]
    pl = _token_payload(intent_id, user_id, device_id, source, job_id,
                        resume_ref_hash, answers_hash, payload, exp, jti)
    payload_bytes = json.dumps(pl, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig = _sign(secret, payload_bytes)
    return f"v{VERSION}.{_b64url(payload_bytes)}.{_b64url(sig)}"


def verify_token(secret: str,
                 token: str,
                 payload: dict,
                 device_id: str,
                 used_store: ConfirmationUsedStore,
                 *,
                 now: float = time.time()) -> dict:
    """校验确认 token，返回解码后的 payload dict（含 jti/exp 等）。

    校验失败抛 ConfirmationError，code 为：
    - `confirmation_invalid`：签名/格式/版本/device_id/payload_hash 不匹配
    - `confirmation_expired`：已过期
    - `confirmation_reused`：jti 已被标记使用
    """
    try:
        parts = token.split(".")
        if len(parts) != 3 or not parts[0].startswith("v"):
            raise ConfirmationError("confirmation_invalid")
        version = int(parts[0][1:])
        if version != VERSION:
            raise ConfirmationError("confirmation_invalid")
        payload_bytes = _b64url_decode(parts[1])
        sig = _b64url_decode(parts[2])
        pl = json.loads(payload_bytes)
    except (ValueError, json.JSONDecodeError):
        raise ConfirmationError("confirmation_invalid")

    # 版本/格式
    if pl.get("v") != VERSION:
        raise ConfirmationError("confirmation_invalid")

    # 过期
    exp = pl.get("exp")
    if not isinstance(exp, int) or now >= exp:
        raise ConfirmationError("confirmation_expired")

    # device_id 绑定
    if pl.get("device_id") != device_id:
        raise ConfirmationError("confirmation_invalid")

    # payload_hash 绑定
    if pl.get("payload_hash") != _payload_hash(payload):
        raise ConfirmationError("confirmation_invalid")

    # 签名校验（放在 payload_hash 之后、jti 之前，避免側信道）
    if not _verify_sign(secret, payload_bytes, sig):
        raise ConfirmationError("confirmation_invalid")

    # jti 一次性
    jti = pl.get("jti")
    if not jti or not used_store(jti):
        raise ConfirmationError("confirmation_reused")

    return pl


# 云端/单测可用的内存实现
class _InMemoryUsedStore:
    def __init__(self):
        self._used = set()

    def __call__(self, jti: str) -> bool:
        if jti in self._used:
            return False
        self._used.add(jti)
        return True


def new_in_memory_used_store() -> ConfirmationUsedStore:
    """返回一个内存一次性 jti 存储（仅用于单测/本地 dev）。"""
    return _InMemoryUsedStore()


if __name__ == "__main__":
    # 简单自检：签发 -> 校验通过 -> 再次校验失败（重用）
    secret = "test-secret"
    payload = {"answers": {"why": "x"}}
    tok = issue_token(secret, "int-1", "user-1", "dev-1", "boss", "job_1",
                      "resume-hash", "answers-hash", payload)
    store = new_in_memory_used_store()
    pl = verify_token(secret, tok, payload, "dev-1", store)
    assert pl["jti"] is not None
    # 第二次必须失败
    try:
        verify_token(secret, tok, payload, "dev-1", store)
        raise AssertionError("should have failed on reuse")
    except ConfirmationError as e:
        assert e.code == "confirmation_reused"
    print("OK")