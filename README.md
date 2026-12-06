# fd-recruitment-bridge

用户本机的招聘投递执行器（openspec: `recruitment-local-executor`）。

云端只保存**投递意图**；执行器出站长轮询领取、校验一次性确认、调用本机工具执行、把结果回传。
不开入站端口，不上传 Cookie / 密码 / 简历文件，不执行任意 shell。

## 当前实现（模板首例切片）

只实现了「claim → 校验 → BOSS apply → 回传」这一环：

- `run --once`：领取至多一个意图、执行、回传，然后退出。
- 领取校验：`device_id`、`confirmation_token` 存在、`payload_hash` 与 payload 一致。
- 固定 allowlist：`source=boss` 只映射 `apply`；`source=linkedin` 已占位但适配器未实现（回传 `tool_not_implemented`）。
- BOSS 命令：`boss --json --data-dir <data_dir> apply <security_id> <job_id>`，argv 数组，id 只允许 `^[A-Za-z0-9_-]{1,64}$`。
- 七键信封映射：`ok=true→submitted`，`ALREADY_APPLIED→already_applied`，风控/限流→`blocked`，
  `ACTION_UNCONFIRMED`/`replay_safe=false`→`unknown`，`INVALID_PARAM`→`failed`，`AUTH_*→failed/auth_required`。
- 退出码：0 正常停止（含 `--once` 空转、云端 `write_disabled`），2 错误（含 `device_revoked`、配置缺失）。

**已实现**：`pair` 向云端 `POST /v1/bridge/pair` 兑换配对码、把 device_id+token 存入本机凭据存储（只打印 device_id，明文 token 不落 stdout），以及 `pairing.py` 的本地安全核（配对码过期即拒、一次性防重放、token 只落 sha256 且文件 0600）；`run`。
`status`（读本机 token + 云端可达性探测，不可达如实报 `cloud: unreachable`，不打印 token）、
`revoke`（通知云端撤销 + 删除本机 token；云端未实现时仍删本机并提示）、
token 本机存储（`credentials.py`：macOS Keychain → keyring → 0600 文件回退；文件权限非 0600 报 `bridge_permission_denied`）。

**未实现**：云端配对/意图 API（服务端）、租约心跳、云端意图 API、领英 MCP 适配器、
结果重试与 unknown 核对流程。

## 运行

```bash
export FD_BRIDGE_BASE_URL=https://facet.finddatatech.cloud
export FD_BRIDGE_TOKEN=...        # 配对后签发
export FD_BRIDGE_DEVICE_ID=...
export FD_BRIDGE_DATA_DIR=~/.local/share/boss

fd-recruitment-bridge run --once
```

测试（标准库 unittest，无网络、无子进程）：

```bash
python3 -m unittest discover -s tests -v
```

## 风险声明

**本地工具，非官方接入。** BOSS 直聘 / 领英的用户协议可能禁止自动化操作，账号可能被限制或封禁，
风险由使用者自行承担。执行器不批量、不静默、不自动重试结果未知的投递。
