"""配对码与设备 token 的本地安全存储（纯本地、无网络）。

配对码是一次性、限时短的凭证：服务端签发，执行器在本机兑换。
安全属性：码过期即拒、同一码只可兑换一次（防重放）、token 只落盘 sha256
哈希且文件 0600——明文 token 不留痕。领英段（section 5）再按需引入 keyring。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Callable

PAIRING_TTL = 600          # 配对码有效期（秒）
TOKEN_FILE_MODE = 0o600    # token 落盘文件的本地权限


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def device_token_hash(token: str, pepper: str = "") -> str:
    """云端设备凭证只存 sha256(token + pepper)，明文 token 不落盘。"""
    return _sha256(token + pepper)


def code_expired(issued_at: float, *, ttl: int = PAIRING_TTL,
                 now: float = time.time()) -> bool:
    """配对码是否已过期（now 越过 issued_at + ttl 边界）。"""
    return now >= issued_at + ttl


class PairingStore:
    """一次性配对码 + 设备 token 的本地仓储。

    码以哈希为键落盘标记，使同一码二次兑换必被拒；token 记录只存哈希。
    """

    def __init__(self, data_dir: str, *, clock: Callable[[], float] = time.time,
                 pepper: str = ""):
        self._dir = data_dir
        self._clock = clock
        self._pepper = pepper

    def _code_path(self, code_hash: str) -> str:
        return os.path.join(self._dir, f"code-{code_hash}.json")

    def _used_path(self, code_hash: str) -> str:
        return os.path.join(self._dir, f"used-{code_hash}")

    def _device_path(self, device_id: str) -> str:
        return os.path.join(self._dir, f"device-{device_id}.json")

    def issue(self, code: str, user_id: str, issued_at: float) -> None:
        """模拟云端签发：一次性码绑定用户与签发时间。"""
        os.makedirs(self._dir, exist_ok=True)
        path = self._code_path(_sha256(code))
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"user_id": user_id, "issued_at": issued_at}, f)
        os.chmod(path, TOKEN_FILE_MODE)

    def consume(self, code: str, issued_at: float, *, ttl: int = PAIRING_TTL,
                user_id: str | None = None) -> bool:
        """兑换配对码：过期、不属于该用户或已兑换过均返回 False。"""
        code_hash = _sha256(code)
        issued_path = self._code_path(code_hash)
        if os.path.exists(issued_path):
            with open(issued_path, encoding="utf-8") as f:
                issued = json.loads(f.read())
            if user_id != issued["user_id"]:
                return False
            issued_at = issued["issued_at"]
        elif user_id is not None:
            return False  # 没有签发记录的码不能冒充某个用户兑换
        if code_expired(issued_at, ttl=ttl, now=self._clock()):
            return False
        path = self._used_path(code_hash)
        if os.path.exists(path):
            return False
        os.makedirs(self._dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"consumed_at": self._clock()}, f)
        os.chmod(path, TOKEN_FILE_MODE)
        return True

    def pair(self, code: str, issued_at: float, device_id: str, token: str,
             *, ttl: int = PAIRING_TTL, user_id: str | None = None) -> bool:
        """校验一次性码并签发设备 token。码必须未被用过且未过期。"""
        if not self.consume(code, issued_at, ttl=ttl, user_id=user_id):
            return False
        path = self._device_path(device_id)
        os.makedirs(self._dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"device_id": device_id,
                       "token_hash": device_token_hash(token, self._pepper)}, f)
        os.chmod(path, TOKEN_FILE_MODE)
        return True

    def verify_token(self, device_id: str, token: str) -> bool:
        """设备 token 是否匹配（只与落盘哈希比对，明文 token 不入盘）。"""
        try:
            with open(self._device_path(device_id), encoding="utf-8") as f:
                record = json.loads(f.read())
        except FileNotFoundError:
            return False
        return record.get("token_hash") == device_token_hash(token, self._pepper)

    def revoke(self, device_id: str) -> bool:
        """撤销设备：删除 token 记录，使后续 verify 一律失败。"""
        path = self._device_path(device_id)
        if os.path.exists(path):
            os.chmod(path, TOKEN_FILE_MODE)
            os.remove(path)
            return True
        return False