"""租约心跳：claim 后每 15 秒续租一次，执行持续到 60 秒后仍靠心跳保活。

结果回传的 lease_id 在 runtime._result 里带；服务端对过期 lease 返回
`lease_expired` 且不覆盖新 lease（回传侧判据见 cloud.report 的 409 分支）。
"""
from __future__ import annotations

import threading
from typing import Callable

HEARTBEAT_INTERVAL = 15.0
LEASE_TIMEOUT = 60.0


class LeaseGuard:
    """后台心跳守护：claim 成功后 start，执行结束 stop。

    heartbeat_fn(intent_id, lease_id) -> None（续租成功）| str（lease_expired 等错误码）。
    心跳在独立线程每 interval 秒发一次；`lost` 置真表示租约已被云端回收。
    """

    def __init__(self, heartbeat_fn: Callable[[str, str], str | None],
                 interval: float = HEARTBEAT_INTERVAL):
        self._hb = heartbeat_fn
        self._interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.lost = False

    def start(self, intent_id: str, lease_id: str) -> None:
        self.lost = False
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, args=(intent_id, lease_id), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _loop(self, intent_id: str, lease_id: str) -> None:
        while not self._stop.wait(self._interval):
            try:
                err = self._hb(intent_id, lease_id)
            except Exception:
                continue  # 网络抖动不杀执行，下一轮再续
            if err:
                self.lost = True
                return
