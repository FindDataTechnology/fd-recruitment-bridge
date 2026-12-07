"""CLI：pair / run / status / revoke。本切片只实现 run（其余给出明确未实现）。"""
from __future__ import annotations

import argparse
import os
import sys

from . import __version__
from .cloud import CloudClient
from .runtime import run, signal_stop


def run_cmd(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="fd-recruitment-bridge")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="出站长轮询并执行已确认意图")
    p_run.add_argument("--once", action="store_true", help="领取并执行至多一个意图后退出")
    p_run.add_argument("--base-url", default=os.environ.get("FD_BRIDGE_BASE_URL", ""))
    p_run.add_argument("--data-dir", default=os.environ.get("FD_BRIDGE_DATA_DIR", ""))
    p_run.add_argument("--boss-bin", default=os.environ.get("FD_BRIDGE_BOSS_BIN", "boss"))

    for name, desc in (("pair", "用配对码换取设备 token"),
                       ("status", "显示设备与执行器状态"),
                       ("revoke", "撤销本机设备")):
        sub.add_parser(name, help=desc)

    args = ap.parse_args(argv)
    if args.command != "run":
        print(f"{args.command}: not implemented in this slice", file=sys.stderr)
        return 2
    token = os.environ.get("FD_BRIDGE_TOKEN", "")
    device_id = os.environ.get("FD_BRIDGE_DEVICE_ID", "")
    if not (args.base_url and token and device_id):
        print("config_required: set FD_BRIDGE_BASE_URL / FD_BRIDGE_TOKEN / FD_BRIDGE_DEVICE_ID",
              file=sys.stderr)
        return 2
    with signal_stop() as stop:
        return run(client=CloudClient(args.base_url, token), device_id=device_id,
                   once=args.once, boss_bin=args.boss_bin, data_dir=args.data_dir, stop=stop)


def main() -> None:
    raise SystemExit(run_cmd())


if __name__ == "__main__":
    main()
