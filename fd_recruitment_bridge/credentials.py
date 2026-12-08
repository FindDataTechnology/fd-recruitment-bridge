"""设备 token 的本机存储：macOS Keychain > keyring > 0600 文件回退。

token 是云端设备凭证，明文只留在本机。三条存储路径都能 load/save/delete，
`revoke` 依赖 delete 真正清掉明文。文件回退在读取前校验权限：组/其他人有
任何权限位（如 0644）即 `bridge_permission_denied`，拒绝运行。
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Any, Callable

KEYCHAIN_SERVICE = "fd-recruitment-bridge"
CRED_FILE_MODE = 0o600


class CredentialError(Exception):
    """存储不可用或权限不合格。code 对齐 change 的错误码。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class Credentials:
    device_id: str
    token: str


class FileStore:
    """无 Keychain/keyring 时的 0600 JSON 回退。"""

    kind = "file-0600"

    def __init__(self, data_dir: str = ""):
        base = data_dir or os.path.expanduser("~/.config/fd-recruitment-bridge")
        self.path = os.path.join(base, "credentials.json")

    def load(self) -> Credentials | None:
        try:
            mode = stat.S_IMODE(os.stat(self.path).st_mode)
        except FileNotFoundError:
            return None
        if mode & 0o077:  # 任何组/其他人权限位都不合格
            raise CredentialError("bridge_permission_denied")
        with open(self.path, encoding="utf-8") as f:
            record = json.loads(f.read())
        return Credentials(record["device_id"], record["token"])

    def save(self, creds: Credentials) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"device_id": creds.device_id, "token": creds.token}, f)
            os.chmod(tmp, CRED_FILE_MODE)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
        os.chmod(self.path, CRED_FILE_MODE)

    def delete(self) -> bool:
        try:
            os.remove(self.path)
            return True
        except FileNotFoundError:
            return False


def _payload(creds: Credentials) -> str:
    return json.dumps({"device_id": creds.device_id, "token": creds.token})


def _parse(stdout: str) -> Credentials | None:
    try:
        record = json.loads(stdout.strip())
        return Credentials(record["device_id"], record["token"])
    except (ValueError, KeyError, TypeError):
        return None


class KeychainStore:
    """macOS `security` 命令行；密码字段存 device_id+token 的 JSON。"""

    kind = "macos-keychain"

    def __init__(self, runner: Callable[..., Any] = subprocess.run):
        self._runner = runner

    def _security(self, *args: str):
        return self._runner(["security", *args], capture_output=True, text=True)

    def load(self) -> Credentials | None:
        # 单设备安装：按服务名取唯一条目，不先知道 device_id。
        proc = self._security("find-generic-password", "-s", KEYCHAIN_SERVICE, "-w")
        if proc.returncode != 0:
            return None
        return _parse(proc.stdout)

    def save(self, creds: Credentials) -> None:
        proc = self._security("add-generic-password", "-s", KEYCHAIN_SERVICE,
                              "-a", creds.device_id, "-w", _payload(creds), "-U")
        if proc.returncode != 0:
            raise CredentialError("credential_storage_error")

    def delete(self) -> bool:
        proc = self._security("delete-generic-password", "-s", KEYCHAIN_SERVICE)
        return proc.returncode == 0


class KeyringStore:
    """Linux/Windows keyring。"""

    kind = "keyring"

    def __init__(self, keyring_mod: Any):
        self._keyring = keyring_mod

    def load(self) -> Credentials | None:
        try:
            raw = self._keyring.get_password(KEYCHAIN_SERVICE, "device")
        except Exception:  # keyring 后端不可用
            return None
        return _parse(raw) if raw else None

    def save(self, creds: Credentials) -> None:
        self._keyring.set_password(KEYCHAIN_SERVICE, "device", _payload(creds))

    def delete(self) -> bool:
        try:
            self._keyring.delete_password(KEYCHAIN_SERVICE, "device")
            return True
        except Exception:
            return False


def get_store(data_dir: str = "", *, system: str | None = None,
              which: Callable[[str], str | None] | None = None,
              keyring_mod: Any = None, preference: str | None = None) -> FileStore | KeychainStore | KeyringStore:
    """按平台挑选存储：macOS security > keyring > 0600 文件。可注入以便单测。

    `FD_BRIDGE_CRED_STORE=file|keychain|keyring` 可强制指定，便于无人值守/
    一次性验收避免 Keychain 授权弹窗；非法值按默认策略。
    """
    system = system or sys.platform
    which = which or (lambda name: __import__("shutil").which(name))
    preference = (preference if preference is not None
                  else os.environ.get("FD_BRIDGE_CRED_STORE", "")).lower()
    if preference == "file":
        return FileStore(data_dir)
    if preference == "keychain" and system == "darwin" and which("security"):
        return KeychainStore()
    if preference == "keyring":
        try:
            import keyring as keyring_mod  # type: ignore[no-redef]
        except ImportError:
            return FileStore(data_dir)
        return KeyringStore(keyring_mod)
    if system == "darwin" and which("security"):
        return KeychainStore()
    if keyring_mod is False:  # 显式声明「无 keyring」
        keyring_mod = None
    elif keyring_mod is None:
        try:
            import keyring as keyring_mod  # type: ignore[no-redef]
        except ImportError:
            keyring_mod = None
    if keyring_mod is not None:
        return KeyringStore(keyring_mod)
    return FileStore(data_dir)


def status_lines(creds: Credentials | None, storage: str, *,
                 cloud: dict | None = None, error: str | None = None,
                 version: str = "", sources: tuple[str, ...] = ()) -> list[str]:
    """拼 status 输出。不打印 token；cloud/err 由调用方探测后传入。"""
    if creds is None:
        return ["paired: no", f"storage: {storage}",
                "next: run `fd-recruitment-bridge pair`"]
    lines = [f"device_id: {creds.device_id}", "paired: yes", f"token: stored ({storage})"]
    if cloud is None:
        lines.append(f"cloud: unreachable ({error or 'unknown'})")
    else:
        lines.append(f"cloud: online={cloud.get('online', 'unknown')}")
        if "last_heartbeat" in cloud:
            lines.append(f"last_heartbeat: {cloud['last_heartbeat']}")
        if "sources" in cloud:
            lines.append(f"sources: {','.join(cloud['sources']) or '-'}")
        if "today_count" in cloud:
            lines.append(f"today_count: {cloud['today_count']}")
    lines.append(f"tool_version: {version}")
    lines.append(f"sources_allowlist: {','.join(sources)}")
    return lines
