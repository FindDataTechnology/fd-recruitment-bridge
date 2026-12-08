"""本机 token 存储单测（1.4）、status 两态（1.5）、revoke 本地侧（1.6）。

全部本地：Keychain 用假 runner、云客户端用假 transport、文件用临时目录。
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fd_recruitment_bridge import cli, credentials as creds_mod
from fd_recruitment_bridge.cloud import CloudClient, CloudError
from fd_recruitment_bridge.credentials import (
    CredentialError, Credentials, FileStore, KeychainStore, KeyringStore,
    get_store, status_lines,
)

TOKEN = "tok-abcdef"


class _Proc:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


class FakeSecurity:
    """模拟 `security` 子命令，按服务存一份 payload。"""

    def __init__(self):
        self.value = None
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        cmd = argv[1]
        if cmd == "add-generic-password":
            self.value = argv[argv.index("-w") + 1]
            return _Proc()
        if cmd == "find-generic-password":
            return _Proc(0, self.value + "\n") if self.value else _Proc(44)
        if cmd == "delete-generic-password":
            had = self.value is not None
            self.value = None
            return _Proc(0 if had else 44)
        return _Proc(1)


class FileStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = FileStore(self._tmp.name)

    def test_roundtrip_and_mode_0600(self):
        self.store.save(Credentials("dev-1", TOKEN))
        self.assertEqual(self.store.load(), Credentials("dev-1", TOKEN))
        self.assertEqual(stat.S_IMODE(os.stat(self.store.path).st_mode), 0o600)
        # 明文 token 在文件里（这是本机凭证），但不是 world-readable
        self.assertIn(TOKEN, Path(self.store.path).read_text(encoding="utf-8"))

    def test_permission_644_denied(self):
        self.store.save(Credentials("dev-1", TOKEN))
        os.chmod(self.store.path, 0o644)
        with self.assertRaises(CredentialError) as ctx:
            self.store.load()
        self.assertEqual(ctx.exception.code, "bridge_permission_denied")

    def test_delete_idempotent(self):
        self.store.save(Credentials("dev-1", TOKEN))
        self.assertTrue(self.store.delete())
        self.assertFalse(self.store.delete())
        self.assertIsNone(self.store.load())


class KeychainStoreTest(unittest.TestCase):
    def setUp(self):
        self.sec = FakeSecurity()
        self.store = KeychainStore(runner=self.sec)

    def test_roundtrip_and_delete(self):
        self.assertIsNone(self.store.load())
        self.store.save(Credentials("dev-1", TOKEN))
        self.assertEqual(self.store.load(), Credentials("dev-1", TOKEN))
        self.assertIn("-s", self.sec.calls[0])
        self.assertEqual(self.sec.calls[0][3], creds_mod.KEYCHAIN_SERVICE)
        self.assertTrue(self.store.delete())
        self.assertFalse(self.store.delete())
        self.assertIsNone(self.store.load())


class _FakeKeyring:
    def __init__(self):
        self.data = {}

    def get_password(self, service, user):
        return self.data.get((service, user))

    def set_password(self, service, user, value):
        self.data[(service, user)] = value

    def delete_password(self, service, user):
        self.data.pop((service, user), None)


class KeyringStoreTest(unittest.TestCase):
    def test_roundtrip(self):
        store = KeyringStore(_FakeKeyring())
        store.save(Credentials("dev-9", TOKEN))
        self.assertEqual(store.load(), Credentials("dev-9", TOKEN))
        self.assertTrue(store.delete())
        self.assertIsNone(store.load())


class StoreSelection(unittest.TestCase):
    def test_darwin_uses_keychain(self):
        store = get_store(system="darwin", which=lambda _n: "/usr/bin/security")
        self.assertIsInstance(store, KeychainStore)

    def test_no_keyring_falls_back_to_file(self):
        store = get_store(system="linux", which=lambda _n: None, keyring_mod=False)
        self.assertIsInstance(store, FileStore)

    def test_keyring_used_when_present(self):
        store = get_store(system="linux", which=lambda _n: None, keyring_mod=_FakeKeyring())
        self.assertIsInstance(store, KeyringStore)


class StatusLines(unittest.TestCase):
    def test_not_paired(self):
        lines = status_lines(None, "file-0600")
        self.assertIn("paired: no", lines)

    def test_offline_does_not_print_token(self):
        lines = status_lines(Credentials("dev-1", TOKEN), "file-0600",
                             error="cloud_unreachable", version="0.1.0")
        text = "\n".join(lines)
        self.assertIn("cloud: unreachable (cloud_unreachable)", text)
        self.assertNotIn(TOKEN, text)

    def test_online_shows_cloud_fields(self):
        cloud = {"online": True, "last_heartbeat": "2026-12-07T00:00:00Z",
                 "sources": ["boss"], "today_count": 3}
        text = "\n".join(status_lines(Credentials("dev-1", TOKEN), "macos-keychain",
                                      cloud=cloud, version="0.1.0", sources=("boss",)))
        self.assertIn("online=True", text)
        self.assertIn("today_count: 3", text)
        self.assertNotIn(TOKEN, text)


class CloudBridgeOps(unittest.TestCase):
    def test_probe_online(self):
        c = CloudClient("https://x", TOKEN, transport=lambda *a: (200, {"online": True}))
        self.assertEqual(c.probe(), {"online": True})

    def test_probe_unreachable_is_honest(self):
        def boom(*_a):
            raise OSError("offline")
        with self.assertRaises(CloudError) as ctx:
            CloudClient("https://x", TOKEN, transport=boom).probe()
        self.assertEqual(ctx.exception.code, "cloud_unreachable")

    def test_revoke_notifies_cloud(self):
        seen = []

        def transport(method, path, body, timeout):
            seen.append((method, path))
            return 204, None

        self.assertTrue(CloudClient("https://x", TOKEN, transport=transport).revoke())
        self.assertEqual(seen, [("POST", "/v1/bridge/revoke")])


class RevokeCli(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = FileStore(self._tmp.name)
        self.store.save(Credentials("dev-1", TOKEN))

    def test_revoke_deletes_local_even_when_cloud_fails(self):
        args = SimpleNamespace(base_url="https://x", data_dir="")
        with mock.patch.object(cli, "get_store", return_value=self.store), \
                mock.patch.object(cli.CloudClient, "revoke",
                                  side_effect=CloudError("cloud_unreachable")):
            rc = cli._revoke_cmd(args)
        self.assertEqual(rc, 0)
        self.assertFalse(Path(self.store.path).exists())  # 本地 token 一定删

    def test_revoke_ok_deletes_and_notifies(self):
        args = SimpleNamespace(base_url="https://x", data_dir="")
        with mock.patch.object(cli, "get_store", return_value=self.store), \
                mock.patch.object(cli.CloudClient, "revoke", return_value=True):
            rc = cli._revoke_cmd(args)
        self.assertEqual(rc, 0)
        self.assertFalse(Path(self.store.path).exists())


if __name__ == "__main__":
    unittest.main()


def test_get_store_preference_file_skips_keychain(monkeypatch):
    """FD_BRIDGE_CRED_STORE=file 强制 0600 文件，避免无人值守验收弹 Keychain。"""
    monkeypatch.setenv("FD_BRIDGE_CRED_STORE", "file")
    s = get_store("/tmp/cred-test", system="darwin", which=lambda _: "/usr/bin/security")
    assert isinstance(s, FileStore)
    assert s.path.endswith("/tmp/cred-test/credentials.json")


def test_get_store_default_still_prefers_keychain():
    s = get_store("", system="darwin", which=lambda _: "/usr/bin/security",
                  keyring_mod=False)
    assert isinstance(s, KeychainStore)
