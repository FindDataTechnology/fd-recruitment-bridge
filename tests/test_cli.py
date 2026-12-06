"""§1 脚手架验收：CLI 可用性、版本可读、pair 兑换接线，全部离线。"""
from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from unittest import mock

from fd_recruitment_bridge import __version__, cli
from fd_recruitment_bridge.credentials import Credentials, FileStore


def call(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.run_cmd(argv)
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


class CliScaffoldTest(unittest.TestCase):
    def test_help_lists_all_subcommands(self):
        code, out, _ = call(["--help"])
        self.assertEqual(code, 0)
        for cmd in ("pair", "run", "status", "revoke"):
            self.assertIn(cmd, out)

    def test_version_is_readable(self):
        code, out, _ = call(["--version"])
        self.assertEqual(code, 0)
        self.assertIn(__version__, out)

    def test_pair_requires_code_and_base_url(self):
        code, _, err = call(["pair", "--base-url", "https://x"])
        self.assertEqual(code, 2)
        self.assertIn("pairing_code_required", err)
        code, _, err = call(["pair", "--code", "12345678"])
        self.assertEqual(code, 2)
        self.assertIn("base_url_not_set", err)


class PairRedemption(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = FileStore(self._tmp.name)

    def test_pair_saves_token_and_hides_it(self):
        body = {"device_id": "dev-uuid", "token": "secret-token"}
        with mock.patch.object(cli, "get_store", return_value=self.store), \
                mock.patch.object(cli.CloudClient, "pair", return_value=body):
            code, out, _ = call(["pair", "--base-url", "https://x", "--code", "12345678"])
        self.assertEqual(code, 0)
        self.assertIn("device_id: dev-uuid", out)
        self.assertNotIn("secret-token", out)  # 明文 token 不打印
        self.assertEqual(self.store.load(), Credentials("dev-uuid", "secret-token"))

    def test_pair_code_used_exits_nonzero(self):
        err = cli.CloudError("pairing_code_used")
        with mock.patch.object(cli, "get_store", return_value=self.store), \
                mock.patch.object(cli.CloudClient, "pair", side_effect=err):
            code, _, e = call(["pair", "--base-url", "https://x", "--code", "12345678"])
        self.assertEqual(code, 2)
        self.assertIn("pairing_code_used", e)
        self.assertIsNone(self.store.load())  # 失败不落盘


if __name__ == "__main__":
    unittest.main()
