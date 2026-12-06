# §2 云端意图 API：表结构设计说明（O584）

状态：设计提案，**未执行迁移、未改运行时代码**。

## 归属判定

- `recruitment-local-executor` design D2 指定云端 `fd-recruitment-mcp` 持有 `application_intent`/`application_event`，桥端只走 HTTP。
- 核查 `fd-recruitment-mcp` HEAD `d267c3e`：`fd_recruitment_mcp/store.py` 是纯 `sqlite3` 来源账本（jobs / application_events / drafts），`pyproject.toml` 无 alembic、psycopg、SQLAlchemy；**没有 Postgres/alembic 结构**。
- 因此 §2 不能在该仓「加一个迁移文件」了事：需先在 `fd-recruitment-mcp` 引入 Postgres 持久化层（迁移工具 + DATABASE_URL + 部署 secret），再落下列表。本文件给出表结构与不变量，供那一层实现时照抄；文件落在 `fd-recruitment-bridge/docs/` 只作跨仓设计记录，桥端不写云端库。

## 表

### `application_intent`（§2.1）

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | text PK | UUID，服务端生成；即 `intent_id` |
| `user_id` | text NOT NULL | 云端用户 id |
| `device_id` | text NOT NULL | 配对设备 UUID，指向 `bridge_device` |
| `source` | text NOT NULL | `boss` / `linkedin` |
| `job_id` | text NOT NULL | 岗位 id |
| `resume_ref_hash` | text NOT NULL | 简历别名 hash；云端不存简历原文/路径 |
| `answers_hash` | text NOT NULL DEFAULT '' | 答案 canonical JSON 的 sha256；原文只在确认请求与执行器内存 |
| `payload_hash` | text NOT NULL | 确认页展示 payload 的 sha256；变更即确认失效 |
| `state` | text NOT NULL | `draft`/`awaiting_confirmation`/`queued`/`claimed`/`running`/`succeeded`/`failed`/`unknown`/`cancelled` |
| `confirmation_jti` | text | 一次性确认 token 的 jti；指向 `confirmation_used` |
| `lease_id` | text | 当前租约 UUID |
| `lease_expires_at` | timestamptz | 租约到期，60s |
| `attempts` | integer NOT NULL DEFAULT 0 | 领取次数；不用于自动重试 unknown |
| `outcome` | text | `submitted`/`already_applied`/`unknown`/`blocked`/`failed` |
| `evidence_hash` | text | 工具结果 canonical JSON 的 sha256，不含 PII |
| `error_code` | text | 平台/工具错误码，如 `blocked_risk`、`rate_limited` |
| `result` | jsonb | 脱敏结果摘要；**租约回收只看它是否为空** |
| `created_at` / `confirmed_at` / `claimed_at` / `finished_at` | timestamptz | `created_at NOT NULL DEFAULT now()`，其余可空 |

约束：

- 同一岗位只允许一个非终态意图（§2.1 / D4 / D11）：
  `UNIQUE (user_id, source, job_id, resume_ref_hash) WHERE state NOT IN ('succeeded','failed','unknown','cancelled')`
- 同一设备只允许一个活跃意图（§2.6）：
  `UNIQUE (device_id) WHERE state IN ('claimed','running')`
- `state` 用 CHECK 限定枚举；`source`、`outcome` 同样用 CHECK。
- 索引：`(state, lease_expires_at)` 供 claim/回收；`(user_id, source, created_at)` 供限流与列表；`(confirmation_jti)` 供一次性校验。

DDL 草图（仅设计，不执行）：

```sql
CREATE TABLE application_intent (
  id                text PRIMARY KEY,
  user_id           text NOT NULL,
  device_id         text NOT NULL REFERENCES bridge_device(id),
  source            text NOT NULL CHECK (source IN ('boss','linkedin')),
  job_id            text NOT NULL,
  resume_ref_hash   text NOT NULL,
  answers_hash      text NOT NULL DEFAULT '',
  payload_hash      text NOT NULL,
  state             text NOT NULL CHECK (state IN ('draft','awaiting_confirmation','queued','claimed','running','succeeded','failed','unknown','cancelled')),
  confirmation_jti  text,
  lease_id          text,
  lease_expires_at  timestamptz,
  attempts          integer NOT NULL DEFAULT 0,
  outcome           text CHECK (outcome IN ('submitted','already_applied','unknown','blocked','failed')),
  evidence_hash     text,
  error_code        text,
  result            jsonb,
  created_at        timestamptz NOT NULL DEFAULT now(),
  confirmed_at      timestamptz,
  claimed_at        timestamptz,
  finished_at       timestamptz
);
CREATE UNIQUE INDEX application_intent_active_per_job
  ON application_intent (user_id, source, job_id, resume_ref_hash)
  WHERE state NOT IN ('succeeded','failed','unknown','cancelled');
CREATE UNIQUE INDEX application_intent_active_per_device
  ON application_intent (device_id) WHERE state IN ('claimed','running');
CREATE INDEX application_intent_claim_queue
  ON application_intent (state, lease_expires_at);
CREATE INDEX application_intent_rate_window
  ON application_intent (user_id, source, created_at);
```

### `application_event` 扩展（design D8）

现有 `application_events(event_id, job_id, stage, occurred_at, evidence, evidence_hash, created_at)` 增加
`intent_id text REFERENCES application_intent(id)`、`outcome`、`source_tool`、`source_tool_version`、`executed_at timestamptz`、`verification_required boolean NOT NULL DEFAULT false`。
`evidence` 列继续只存脱敏摘要；不存答案、简历、Cookie、token。

### 配对 / 确认 / 限流辅助表

- `bridge_device(id text PK, user_id text NOT NULL, device_token_hash text NOT NULL, write_enabled_boss boolean NOT NULL DEFAULT false, write_enabled_linkedin boolean NOT NULL DEFAULT false, revoked_at timestamptz, last_heartbeat_at timestamptz, created_at timestamptz NOT NULL)`：只存 `sha256(token + pepper)`。
- `pairing_code(code_hash text PK, user_id text NOT NULL, expires_at timestamptz NOT NULL, used_at timestamptz)`：8 位码哈希、10 分钟有效、一次性。
- `confirmation_used(jti text PK, intent_id text NOT NULL, used_at timestamptz NOT NULL)`：5 分钟 token 的一次性消费；过期行可定期清理。
- 限流（§2.8）直接用 `application_intent` 的 `(user_id, source, created_at)` 索引做窗口计数：60 秒内已有 `state NOT IN ('cancelled')` 则拒绝 `rate_limited`；同日 ≥20 条同样拒绝；`write_enabled=false` → `write_disabled`；批量 → `batch_not_supported`。无需额外表。

## 状态机与并发（§2.3–2.6）

- 合法迁移：`draft→awaiting_confirmation→queued→claimed→running→{succeeded,failed,unknown,cancelled}`；`queued→cancelled`；`claimed/running` 租约过期且 `result IS NULL` → `queued`（`attempts+1`）；终态不可再迁移。服务端用一次 `UPDATE ... WHERE state = <old>` 的受影响行数判定非法迁移。
- `confirm` 是 UI-only HTTP 端点：校验 `payload_hash` 未变、风险已勾选、设备在线；签发 5 分钟一次性 token，写 `confirmation_jti`，`state=queued`。不注册为 MCP 工具；模型调用返回 `confirmation_requires_ui`。
- claim 在单事务内：`SELECT ... FROM application_intent WHERE state='queued' AND device_id=$1 ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1`，随后 `UPDATE ... SET state='claimed', lease_id=$2, lease_expires_at=now()+interval '60 seconds', attempts=attempts+1`；设备活跃唯一索引兜住并发（10 并发只 1 成功）。
- `heartbeat` 每 15 秒把活跃租约续到 `now()+60s`；`result` 上报时校验 jti 未用、签名/exp/device/payload 匹配，再写终态与 `finished_at`，并把 jti 记入 `confirmation_used`。**unknown 永不自动重排**。
- `cancel` 允许 `draft`/`awaiting_confirmation`/`queued`；`claimed`/`running` 返回 `too_late_to_cancel`。

## 实施前置（不在本文件范围）

1. `fd-recruitment-mcp` 选迁移工具并接入 Postgres（现有 SQLite 来源账本如何并存：同库迁移或双库，需该仓实现者定）。
2. 部署仓补 DATABASE_URL / token pepper / confirmation signing key secret 与 ArgoCD values。
3. 四个 MCP 工具 + 确认 UI 端点 + 三个桥 HTTP 端点的注册与错误码（§2.7）待表结构落地后实现。

## 可验证性

DDL 的唯一约束、状态 CHECK、claim 并发需在该仓 Postgres 层迁移后以测试验证：重复插入被拒、10 并发 claim 仅 1 成功、非法迁移被拒、`claimed` 取消返回 `too_late_to_cancel`。本轮只交设计，不声称这些验证已跑。
