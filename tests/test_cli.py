"""§1 脚手架验收：CLI 可用性与版本可读，全部离线。"""
from __future__ import annotations

import contextlib
import io
import unittest

from fd_recruitment_bridge import __version__
from fd_recruitment_bridge.cli import run_cmd


def call(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = run_cmd(argv)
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

    def test_unimplemented_subcommands_exit_nonzero(self):
        for cmd in ("pair", "status", "revoke"):
            with self.subTest(cmd=cmd):
                code, _, err = call([cmd])
                self.assertEqual(code, 2)
                self.assertIn("not implemented", err)


if __name__ == "__main__":
    unittest.main()
