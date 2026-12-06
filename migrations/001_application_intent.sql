-- 001: application_intent —— 投递意图状态机（Postgres）
-- DDL 来源: openspec/changes/recruitment-local-executor tasks.md §2.1
--（列清单 + 唯一约束）+ design.md D2/D4/D8（状态机、租约、outcome 枚举）
--
-- 状态机（D4）: draft → awaiting_confirmation → queued → claimed → running
--             → succeeded/failed/unknown/cancelled
-- 仅无 result 的租约过期才可重新入队（D4）

CREATE TABLE IF NOT EXISTS application_intent (
    id                  UUID PRIMARY KEY,
    user_id             UUID NOT NULL,
    device_id           UUID,
    source              TEXT NOT NULL,
    job_id              TEXT NOT NULL,
    resume_ref_hash     TEXT NOT NULL,
    answers_hash        TEXT NOT NULL,
    payload_hash        TEXT NOT NULL,
    state               TEXT NOT NULL DEFAULT 'awaiting_confirmation'
                        CHECK (state IN ('draft', 'awaiting_confirmation', 'queued',
                                         'claimed', 'running',
                                         'succeeded', 'failed', 'unknown', 'cancelled')),
    confirmation_jti    TEXT,
    lease_id            UUID,
    lease_expires_at    TIMESTAMPTZ,
    attempts            INTEGER NOT NULL DEFAULT 0,
    outcome             TEXT
                        CHECK (outcome IS NULL OR outcome IN ('submitted',
                                                              'already_applied', 'unknown',
                                                              'blocked', 'failed')),
    evidence_hash       TEXT,
    error_code          TEXT,
    created_at          TIMESTAMPTZ NOT NULL,
    confirmed_at        TIMESTAMPTZ,
    claimed_at          TIMESTAMPTZ,
    finished_at         TIMESTAMPTZ
);

-- 同一 (user_id, source, job_id, resume_ref_hash) 只允许一个非终态意图（D4）
CREATE UNIQUE INDEX IF NOT EXISTS application_intent_one_active
    ON application_intent (user_id, source, job_id, resume_ref_hash)
    WHERE state NOT IN ('succeeded', 'failed', 'unknown', 'cancelled');