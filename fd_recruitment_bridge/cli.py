"""CLI：pair / run / status / revoke。"""
from __future__ import annotations

import argparse
import os
import sys

from . import __version__, adapters
from .cloud import CloudClient, CloudError
from .credentials import CredentialError, Credentials, get_store, status_lines
from .linkedin_mcp import build_adapter_from_env
from .runtime import run


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--base-url", default=os.environ.get("FD_BRIDGE_BASE_URL", ""))
    p.add_argument("--data-dir", default=os.environ.get("FD_BRIDGE_DATA_DIR", ""))


def _load_creds(args):
    """读本机 token；权限不合格抛 CredentialError(bridge_permission_denied)。

    凭据目录独立于 boss 的 --data-dir（后者是本机工具配置目录）。"""
    store = get_store(os.environ.get("FD_BRIDGE_CONFIG_DIR", ""))
    return store, store.load()


def _pair_cmd(args) -> int:
    """用配对码向云端换取设备 token，存入本机凭据存储；只打印 device_id。"""
    if not args.base_url:
        print("base_url_not_set", file=sys.stderr)
        return 2
    if not args.code:
        print("pairing_code_required", file=sys.stderr)
        return 2
    try:
        body = CloudClient(args.base_url, "").pair(args.code)
    except CloudError as e:
        print(e.code, file=sys.stderr)
        return 2
    store = get_store(os.environ.get("FD_BRIDGE_CONFIG_DIR", ""))
    store.save(Credentials(body["device_id"], body["token"]))
    print(f"device_id: {body['device_id']}")
    print(f"storage: {store.kind}")
    return 0


def _status_cmd(args) -> int:
    try:
        store, creds = _load_creds(args)
    except CredentialError as e:
        print(e.code, file=sys.stderr)
        return 2
    cloud = err = None
    if creds is not None:
        if not args.base_url:
            err = "base_url_not_set"
        else:
            try:
                cloud = CloudClient(args.base_url, creds.token).probe()
            except CloudError as e:
                err = e.code
    print("\n".join(status_lines(creds, store.kind, cloud=cloud, error=err,
                                 version=__version__, sources=tuple(adapters.ALLOWED))))
    return 0 if creds is not None else 1


def _revoke_cmd(args) -> int:
    try:
        store, creds = _load_creds(args)
    except CredentialError as e:
        print(e.code, file=sys.stderr)
        return 2
    cloud_status = "skipped: no local token"
    if creds is not None:
        if not args.base_url:
            cloud_status = "skipped: base_url_not_set"
        else:
            try:
                CloudClient(args.base_url, creds.token).revoke()
                cloud_status = "ok"
            except CloudError as e:
                cloud_status = f"failed: {e.code}"
    deleted = store.delete()
    print(f"local_token_deleted: {deleted}")
    if cloud_status != "ok":
        print(f"cloud_revoke: {cloud_status}（本机 token 已删；云端未确认撤销）",
              file=sys.stderr)
    else:
        print("cloud_revoke: ok")
    return 0 if (deleted or creds is not None) else 1


def run_cmd(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="fd-recruitment-bridge")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="出站长轮询并执行已确认意图")
    p_run.add_argument("--once", action="store_true", help="领取并执行至多一个意图后退出")
    _common(p_run)
    p_run.add_argument("--boss-bin", default=os.environ.get("FD_BRIDGE_BOSS_BIN", "boss"))

    p_pair = sub.add_parser("pair", help="用配对码换取设备 token")
    _common(p_pair)
    p_pair.add_argument("--code", default=os.environ.get("FD_BRIDGE_PAIRING_CODE", ""),
                        help="8 位配对码（也可用 FD_BRIDGE_PAIRING_CODE）")
    p_status = sub.add_parser("status", help="显示设备与执行器状态")
    _common(p_status)
    p_revoke = sub.add_parser("revoke", help="撤销本机设备")
    _common(p_revoke)

    args = ap.parse_args(argv)
    if args.command == "status":
        return _status_cmd(args)
    if args.command == "revoke":
        return _revoke_cmd(args)
    if args.command == "pair":
        return _pair_cmd(args)

    token = os.environ.get("FD_BRIDGE_TOKEN", "")
    device_id = os.environ.get("FD_BRIDGE_DEVICE_ID", "")
    if not (token and device_id):
        try:
            _, creds = _load_creds(args)
        except CredentialError as e:
            print(e.code, file=sys.stderr)
            return 2
        if creds is not None:
            token, device_id = creds.token, creds.device_id
    if not (args.base_url and token and device_id):
        print("config_required: set FD_BRIDGE_BASE_URL / FD_BRIDGE_TOKEN / FD_BRIDGE_DEVICE_ID "
              "or run `fd-recruitment-bridge pair`", file=sys.stderr)
        return 2
    return run(client=CloudClient(args.base_url, token), device_id=device_id,
               once=args.once, boss_bin=args.boss_bin, data_dir=args.data_dir,
               linkedin_adapter=build_adapter_from_env())


def main() -> None:
    raise SystemExit(run_cmd())


if __name__ == "__main__":
    main()
