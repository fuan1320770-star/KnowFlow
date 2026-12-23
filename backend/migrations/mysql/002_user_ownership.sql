-- vibe-blog MySQL 多用户归属/配额迁移（阶段 H，§2.13）
-- 内容：user_quotas / user_roles / user_channels 表；业务表 user_id 列由 DatabaseService / TaskDB 启动时 ensure_columns 补齐。
-- 注意：历史数据归属回填 legacy；执行 scripts/backfill_user_legacy.py 可把无主数据显式标为 legacy。

CREATE TABLE IF NOT EXISTS user_quotas (
  user_id VARCHAR(64) PRIMARY KEY,
  max_concurrent INTEGER DEFAULT 2,
  daily_task_limit INTEGER DEFAULT 50,
  daily_token_limit INTEGER DEFAULT 2000000,
  tier VARCHAR(255) DEFAULT 'default',
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS user_roles (
  id VARCHAR(64) PRIMARY KEY,
  user_id VARCHAR(255) NOT NULL,
  role VARCHAR(255) NOT NULL DEFAULT 'user',
  granted_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX uq_user_roles ON user_roles(user_id, role);

CREATE TABLE IF NOT EXISTS user_channels (
  id VARCHAR(64) PRIMARY KEY,
  user_id VARCHAR(255) NOT NULL,
  kind VARCHAR(255) NOT NULL DEFAULT 'feishu_chat_id',
  address LONGTEXT NOT NULL,
  verified INTEGER DEFAULT 0,
  enabled INTEGER DEFAULT 1,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX idx_user_channels_user ON user_channels(user_id, kind);
