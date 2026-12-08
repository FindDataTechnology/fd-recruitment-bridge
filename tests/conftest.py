"""测试环境补丁：本机 agent 沙箱会把 SIGINT 置为 blocked。

`test_sigint_*` 通过 `os.kill(os.getpid(), SIGINT)` 验证干净退出；若信号被
屏蔽，测试会一直循环。这里在每个测试前解除 SIGINT 屏蔽（只影响测试进程，
不改变产品代码的信号策略）。
"""
import signal

import pytest


@pytest.fixture(autouse=True)
def _unblock_sigint():
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
    except (AttributeError, ValueError):
        pass
    yield
