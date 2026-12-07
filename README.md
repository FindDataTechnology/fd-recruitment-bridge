# fd-recruitment-bridge

用户本机的招聘投递执行器（openspec change：`recruitment-local-executor`）。

云端只保存**投递意图**；本执行器出站长轮询领取意图、校验一次性确认、调用本机工具执行、把结果回传。
不开放入站端口，不上传 Cookie / 密码 / 简历文件，不执行任意 shell。

## 当前状态（先读这一节）

本包处于**本地执行器切片**阶段：CLI 与本机执行链已落地并有离线单测覆盖；
云端服务与页面确认流程仍是**规划中**，尚不能端到端跑一次真实投递（领英 MCP 客户端与 Easy Apply 适配器已落地，只是缺真实账号的手测闭环）。

**已实现（有代码与单测）**

- 四个 CLI 子命令：`pair` / `run` / `status` / `revoke`（`--help` / `--version` 可用）。
- `pair`：用一次性配对码换取设备 token，存本机凭据（macOS Keychain → keyring → `0600` 文件回退），
  只打印 `device_id`，明文 token 不落 stdout。
- 本机凭据存储：`credentials.py` 读取前校验权限，组/其他人有权限位（如 `0644`）即报
  `bridge_permission_denied` 并拒绝运行；`revoke` 删除本机 token。
- 配对安全核 `pairing.py`：配对码 10 分钟 TTL、一次性防重放、token 只落 `sha256(token+pepper)`、
  文件 `0600`；供服务端 / 单测使用，**CLI 兑换走云端端点**。
- `run`：长轮询领取意图 → 校验 `device_id` / `confirmation_token` 存在 / `payload_hash` 一致 →
  固定 allowlist 派发 → 结果回传。`--once` 领取至多一个意图后退出。
- BOSS 适配器：`boss --json --data-dir <data_dir> apply <security_id> <job_id>`，argv 数组（不经 shell），
  id 只允许 URL 安全字符；七键信封映射为 `submitted` / `already_applied` / `blocked` / `unknown` / `failed`。
- 本地频率：同来源 60 秒冷却；空轮询按 `1/2/5/10/30` 秒退避。
- `status`：读本机 token + 探测云端可达性，不打印 token。
- 离线单测：51 项全绿（配对/撤销安全、凭据权限、CLI、运行时 claim 与信封矩阵）。

**规划中（未实现，勿当作可用功能）**

- 云端服务端：`pair` / `claim` / `result` / `status` / `revoke` 端点目前**只有客户端调用代码，
  没有服务端实现**。因此当前 `pair` / `run` / `status` 在真实云端可用前无法端到端跑通。
- 云端意图 API 与状态机：`create/get/list/cancel_application_intent` 四个 MCP 工具、UI-only `confirm`
  端点、租约 60 秒 / 心跳 15 秒、`application_intent` 表与 Postgres migration（对应 tasks §2）。
- 领英适配器：MCP 客户端（stdio/streamable）、`get_easy_apply_form` / `submit_easy_apply`、
  五态结果映射与写工具白名单已实现（tasks §5.1-5.5）；仅真实领英账号手测（§5.6）待环境。
- BOSS 预检与复核：`boss status` 预检、`boss me --section deliver` 查已投、`--delay 30-60` 透传（tasks §4）未实现。
- 结果重试、`unknown` 人工核对流程、本地滚动日志与 PII 打码（tasks §3.7 / §6.6）未实现。
- 云端部署与运维：ArgoCD Application/values、secret（pepper、confirmation signing key）、
  监控指标与告警、Runbook（tasks §9.2–9.4）均未实现。

## 安装

需要 Python ≥ 3.11。从源码安装（本包尚未确认发布到 PyPI）：

```bash
git clone https://github.com/FindDataTechnology/fd-recruitment-bridge.git
cd fd-recruitment-bridge
python3 -m pip install -e .
fd-recruitment-bridge --help        # 应列出 pair / run / status / revoke
```

声明依赖：`httpx`、`keyring`、`pydantic`；当前切片运行时仅用标准库。

## 快速开始

前置：云端端点可用后，从平台拿到 8 位配对码；本机装好 `boss` CLI 并配好登录态与默认简历。

```bash
# 1) 配对：把 device_id + token 存入本机凭据，只回显 device_id
fd-recruitment-bridge pair --base-url https://<云端地址> --code 12345678

# 2) 查看状态：device_id、配对状态、存储类型、云端可达性、allowlist
fd-recruitment-bridge status --base-url https://<云端地址>

# 3) 执行：长轮询；--once 只处理一个意图便于演练
fd-recruitment-bridge run --base-url https://<云端地址> --once

# 4) 撤销：通知云端 + 删除本机 token
fd-recruitment-bridge revoke --base-url https://<云端地址>
```

## 配置

所有子命令都接受 `--base-url` 与 `--data-dir`；可用同名环境变量替代。

| 环境变量 | CLI 参数 | 说明 |
|---|---|---|
| `FD_BRIDGE_BASE_URL` | `--base-url` | 云端地址（必填，无默认值） |
| `FD_BRIDGE_DATA_DIR` | `--data-dir` | 传给 `boss --data-dir` 的本机工具配置目录 |
| `FD_BRIDGE_CONFIG_DIR` | — | 本机凭据文件回退目录（默认 `~/.config/fd-recruitment-bridge`） |
| `FD_BRIDGE_PAIRING_CODE` | `--code`（仅 `pair`） | 8 位配对码 |
| `FD_BRIDGE_BOSS_BIN` | `--boss-bin`（仅 `run`） | boss 可执行文件，默认 `boss` |
| `FD_BRIDGE_TOKEN` / `FD_BRIDGE_DEVICE_ID` | — | `run` 的设备凭证覆盖；未设时读本机凭据存储 |

`run` 需要 `base_url` + `token` + `device_id` 三者齐全，否则报 `config_required` 并以退出码 2 结束。

## 命令详解

- **`pair`**：`POST /v1/bridge/pair` 用配对码换 token，成功只打印 `device_id` 与 `storage:`；
  失败码：`pairing_code_used`(409) / `pairing_code_expired`(410) / `pairing_code_invalid`(400/401/404) /
  `cloud_unreachable` / `pair_failed`，退出码 2 且不落盘。
- **`run`**：`POST /v1/bridge/intents/claim` 长轮询（204 空转）；`--once` 处理至多一个意图后退出。
  校验失败只回传结构化结果，不启动子进程。回传走 `POST /v1/bridge/intents/{id}/result`。
  当前**未实现**租约心跳续期与结果重试。
- **`status`**：未配对时输出 `paired: no` 并提示去 `pair`（退出码 1）；已配对时显示 `cloud: online=<...>`
  或 `cloud: unreachable (<原因>)`（如实上报，不假装在线）。权限不合格退出码 2；不打印 token。
- **`revoke`**：先 `POST /v1/bridge/revoke`，再删除本机 token。云端撤销失败时仍删本机并在 stderr 提示
  「本机 token 已删；云端未确认撤销」——**请到平台二次确认设备已失效**。

**退出码**：`0` 正常停止（含 `--once` 空转、云端 `write_disabled`）；`1` 未配对 / 无可撤销凭据；
`2` 配置缺失、权限不合格、云端拒绝或运行错误。

## 常见错误

| 报错 | 含义 / 处理 |
|---|---|
| `base_url_not_set` | 未设 `--base-url` / `FD_BRIDGE_BASE_URL` |
| `pairing_code_required` | `pair` 缺 `--code` / `FD_BRIDGE_PAIRING_CODE` |
| `pairing_code_used` / `pairing_code_expired` / `pairing_code_invalid` | 配对码已被用 / 过期 / 无效；去平台重新获取 |
| `bridge_permission_denied` | 凭据文件权限不是 `0600`（组/其他有读或写权限）；`chmod 600` 后重试 |
| `config_required` | `run` 缺 `base_url` / token / device_id |
| `cloud_unreachable` | 云端不可达；`status` 会如实显示离线 |
| `device_revoked` | 设备已被撤销（401），`run` 以 2 退出 |
| `write_disabled` | 云端关闭写（409），`run` 以 0 正常停止 |
| `invalid_job_id` | `security_id` / `job_id` 含非允许字符；子进程不启动 |
| `tool_not_installed` | 本机找不到 `boss` 可执行文件；用 `--boss-bin` 指定路径 |
| `unsupported_source` / `tool_not_implemented` | 未知来源 / 该来源无适配器（如 BOSS 真投递，规划中） |
| `confirmation_invalid` | 缺 `confirmation_token` 或 `payload_hash` 与 payload 不一致 |

回传 `outcome` 取值：`submitted` / `already_applied` / `blocked` / `unknown` / `failed`。

## 测试

单测无需网络、无需子进程：

```bash
python3 -m unittest discover -s tests -v
```

## 安全模型

- 只出站 HTTPS 长轮询，不开入站端口；设备 token 可随时 `revoke`。
- 固定 allowlist：`source=boss` 只映射 `apply`；`source=linkedin` 占位但适配器未实现；
  未知 source 一律拒绝。代码里没有 `shell=True`、没有通用 `exec`。
- 配对码一次性、限时；token 明文只留本机凭据存储，云端按 `sha256(token+pepper)` 校验（服务端规划中）。
- `unknown` 结果不自动重试；不批量、不静默投递。

## 风险声明

**本地工具，非官方接入。** BOSS 直聘 / 领英的用户协议可能禁止自动化操作，账号可能被限制或封禁，
风险由使用者自行承担。本执行器不是平台官方客户端，不使用平台 logo，不宣称「官方合作」或「一键海投」。
使用即表示你已知悉并接受上述账号风险。
