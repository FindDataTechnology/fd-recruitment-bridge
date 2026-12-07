"""§1.4 keyring 存储与 0600 文件降级、§1.5 pair/status 命令输出。

keyring 库本机可能未安装，KeyringStore 等均注入假 keyring 模块。
"""
from __future__ import annotations

import contextlib
import io
import os
import stat
import tempfile
import unittest
from unittest import mock

from fd_recruitment_bridge import cli
from fd_recruitment_bridge.credentials import (
    CredentialError, Credentials, FileStore, KeyringStore, get_store,
)

TOKEN = "tok-keyring"


class FakeKeyring:
    def __init__(self, raise_on_get=False):
        self.data = {}
        self.raise_on_get = raise_on_get

    def get_password(self, service, user):
        if self.raise_on_get:
            raise RuntimeError("backend down")
        return self.data.get((service, user))

    def set_password(self, service, user, value):
        self.data[(service, user)] = value

    def delete_password(self, service, user):
        if (service, user) not in self.data:
            raise KeyError("not found")
        self.data.pop((service, user))
        return True


class KeyringStoreTest(unittest.TestCase):
    def test_save_load_delete(self):
        store = KeyringStore(FakeKeyring())
        self.assertIsNone(store.load())
        store.save(Credentials("dev-1", TOKEN))
        self.assertEqual(store.load(), Credentials("dev-1", TOKEN))
        self.assertTrue(store.delete())
        self.assertIsNone(store.load())
        self.assertFalse(store.delete())  # 幂等删除

    def test_get_error_falls_back_to_none(self):
        """keyring 后端抛异常时 load 返回 None，不崩溃运行时。"""
        store = KeyringStore(FakeKeyring(raise_on_get=True))
        self.assertIsNone(store.load())


class KeyringFallbackTest(unittest.TestCase):
    def test_linux_without_keyring_uses_file_store(self):
        store = get_store(system="linux", which=lambda _n: None, keyring_mod=False)
        self.assertIsInstance(store, FileStore)

    def test_explicit_keyring_module_is_used(self):
        self.assertIsInstance(get_store(system="linux", which=lambda _n: None,
                                       keyring_mod=FakeKeyring()), KeyringStore)

    def test_windows_with_keyring_module_is_used(self):
        self.assertIsInstance(get_store(system="win32", keyring_mod=FakeKeyring()),
                              KeyringStore)


class FileStoreFallbackTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = FileStore(self._tmp.name)

    def test_roundtrip_and_mode_0600(self):
        self.store.save(Credentials("dev-1", TOKEN))
        self.assertEqual(self.store.load(), Credentials("dev-1", TOKEN))
        self.assertEqual(stat.S_IMODE(os.stat(self.store.path).st_mode), 0o600)

    def test_permission_644_rejected(self):
        self.store.save(Credentials("dev-1", TOKEN))
        os.chmod(self.store.path, 0o644)
        with self.assertRaises(CredentialError) as ctx:
            self.store.load()
        self.assertEqual(ctx.exception.code, "bridge_permission_denied")

    def test_delete_is_idempotent(self):
        self.store.save(Credentials("dev-1", TOKEN))
        self.assertTrue(self.store.delete())
        self.assertFalse(self.store.delete())


def call(argv, store=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.run_cmd(argv)
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


class PairCommandTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = FileStore(self._tmp.name)

    def test_pair_mints_and_stores_token(self):
        body = {"device_id": "dev-uuid", "token": "secret-token"}
        with mock.patch.object(cli, "get_store", return_value=self.store), \
                mock.patch.object(cli.CloudClient, "pair", return_value=body):
            code, out, _ = call(["pair", "--base-url", "https://x", "--code", "12345678"])
        self.assertEqual(code, 0)
        self.assertIn("device_id: dev-uuid", out)
        self.assertIn("storage: file-0600", out)  # 降级路径可见
        self.assertNotIn("secret-token", out)
        self.assertEqual(self.store.load(), Credentials("dev-uuid", "secret-token"))

    def test_pair_via_keyring_store(self):
        body = {"device_id": "dev-kr", "token": "secret-token"}
        fake = FakeKeyring()
        with mock.patch.object(cli, "get_store", return_value=KeyringStore(fake)), \
                mock.patch.object(cli.CloudClient, "pair", return_value=body):
            code, out, _ = call(["pair", "--base-url", "https://x", "--code", "12345678"])
        self.assertEqual(code, 0)
        self.assertIn("storage: keyring", out)
        self.assertNotIn("secret-token", out)


class StatusCommandTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = FileStore(self._tmp.name)

    def test_status_unpaired(self):
        code, out, _ = call(["status", "--base-url", "https://x"])
        self.assertEqual(code, 1)
        self.assertIn("paired: no", out)

    def test_status_paired_offline_hides_token(self):
        self.store.save(Credentials("dev-1", TOKEN))
        with mock.patch.object(cli, "get_store", return_value=self.store), \
                mock.patch.object(cli.CloudClient, "probe",
                                  side_effect=cli.CloudError("cloud_unreachable")):
            code, out, _ = call(["status", "--base-url", "https://x"])
        self.assertEqual(code, 0)
        self.assertIn("device_id: dev-1", out)
        self.assertIn("token: stored (file-0600)", out)
        self.assertIn("cloud: unreachable (cloud_unreachable)", out)
        self.assertNotIn(TOKEN, out)  # 不打印明文 token

    def test_status_paired_online_shows_fields(self):
        self.store.save(Credentials("dev-1", TOKEN))
        cloud = {"online": True, "last_heartbeat": "2026-12-07T00:00:00Z",
                 "sources": ["boss"], "today_count": 3}
        with mock.patch.object(cli, "get_store", return_value=self.store), \
                mock.patch.object(cli.CloudClient, "probe", return_value=cloud):
            code, out, _ = call(["status", "--base-url", "https://x"])
        self.assertEqual(code, 0)
        self.assertIn("online=True", out)
        self.assertIn("last_heartbeat: 2026-12-07T00:00:00Z", out)
        self.assertIn("today_count: 3", out)
        self.assertNotIn(TOKEN, out)

    def test_status_keyring_paired(self):
        store = KeyringStore(FakeKeyring())
        store.save(Credentials("dev-kr", TOKEN))
        with mock.patch.object(cli, "get_store", return_value=store):
            code, out, _ = call(["status", "--base-url", "https://x"])
        self.assertEqual(code, 0)
        self.assertIn("token: stored (keyring)", out)
        self.assertIn("device_id: dev-kr", out)


if __name__ == "__main__":
    unittest.main()