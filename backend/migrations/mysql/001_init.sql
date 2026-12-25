-- knowflow MySQL 基础设施表初始化脚本（由 services/db/schema.py 生成，请勿手改）
-- 生成方式: python -c "from services.db.schema import build_mysql_init_ddl; print(build_mysql_init_ddl())"
-- 业务表由 DatabaseService / TaskDB / WritingSessionManager 启动时自建并迁移。

CREATE TABLE IF NOT EXISTS tool_calls (
  id VARCHAR(64) PRIMARY KEY,
  task_id VARCHAR(191) NOT NULL,
  user_id VARCHAR(255) DEFAULT 'legacy',
  step VARCHAR(191) NOT NULL DEFAULT '',
  tool VARCHAR(191) NOT NULL,
  args_json LONGTEXT,
  args_hash VARCHAR(191) NOT NULL,
  status VARCHAR(255) NOT NULL DEFAULT 'pending',
  attempts INTEGER DEFAULT 0,
  latency_ms INTEGER,
  result_ref LONGTEXT,
  error LONGTEXT,
  started_at DATETIME,
  finished_at DATETIME,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX uq_tool_calls_idem ON tool_calls(task_id, step, tool, args_hash);

CREATE INDEX idx_tool_calls_task ON tool_calls(task_id);

CREATE TABLE IF NOT EXISTS notification_outbox (
  id VARCHAR(64) PRIMARY KEY,
  kind LONGTEXT NOT NULL,
  target LONGTEXT,
  template LONGTEXT,
  payload_json LONGTEXT,
  task_id VARCHAR(255),
  user_id VARCHAR(255) DEFAULT 'legacy',
  channel LONGTEXT,
  dedupe_key VARCHAR(255) NOT NULL,
  status VARCHAR(255) NOT NULL DEFAULT 'pending',
  attempts INTEGER DEFAULT 0,
  max_attempts INTEGER DEFAULT 5,
  next_retry_at DATETIME,
  lease_owner LONGTEXT,
  lease_expires_at DATETIME,
  last_error LONGTEXT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  sent_at DATETIME
);

CREATE UNIQUE INDEX uq_notification_outbox_dedupe ON notification_outbox(dedupe_key);

CREATE INDEX idx_notification_outbox_status ON notification_outbox(status, next_retry_at);

CREATE INDEX idx_notification_outbox_task ON notification_outbox(task_id);

CREATE TABLE IF NOT EXISTS user_memories (
  user_id VARCHAR(64) PRIMARY KEY,
  version INTEGER NOT NULL DEFAULT 1,
  writing_profile LONGTEXT,
  topic_history LONGTEXT,
  quality_preferences LONGTEXT,
  last_updated DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS memory_facts (
  id VARCHAR(64) PRIMARY KEY,
  user_id VARCHAR(255) NOT NULL,
  scope VARCHAR(255) NOT NULL DEFAULT 'user',
  category VARCHAR(255) NOT NULL DEFAULT 'behavior',
  subject VARCHAR(255) NOT NULL DEFAULT '',
  content LONGTEXT NOT NULL,
  content_hash VARCHAR(255) NOT NULL,
  confidence DOUBLE NOT NULL DEFAULT 0.0,
  status VARCHAR(255) NOT NULL DEFAULT 'active',
  superseded_by LONGTEXT,
  source_task_id LONGTEXT,
  source LONGTEXT,
  evidence LONGTEXT,
  recall_count INTEGER NOT NULL DEFAULT 0,
  last_recalled_at DATETIME,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX uq_memory_facts_hash ON memory_facts(user_id, content_hash);

CREATE INDEX idx_memory_facts_user_status ON memory_facts(user_id, status, category);

CREATE INDEX idx_memory_facts_subject ON memory_facts(user_id, subject);

CREATE TABLE IF NOT EXISTS memory_vector_outbox (
  id VARCHAR(64) PRIMARY KEY,
  fact_id VARCHAR(255) NOT NULL,
  op VARCHAR(255) NOT NULL DEFAULT 'upsert',
  dedupe_key LONGTEXT,
  status VARCHAR(255) NOT NULL DEFAULT 'pending',
  attempts INTEGER DEFAULT 0,
  max_attempts INTEGER DEFAULT 5,
  next_retry_at DATETIME,
  lease_owner LONGTEXT,
  lease_expires_at DATETIME,
  last_error LONGTEXT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  sent_at DATETIME
);

CREATE INDEX idx_memory_vector_outbox_status ON memory_vector_outbox(status, next_retry_at);

CREATE INDEX idx_memory_vector_outbox_fact ON memory_vector_outbox(fact_id);

CREATE TABLE IF NOT EXISTS memory_extract_runs (
  id VARCHAR(64) PRIMARY KEY,
  task_id VARCHAR(255),
  user_id LONGTEXT,
  model LONGTEXT,
  prompt_version LONGTEXT,
  candidates INTEGER DEFAULT 0,
  accepted INTEGER DEFAULT 0,
  merged INTEGER DEFAULT 0,
  rejected INTEGER DEFAULT 0,
  cost DOUBLE DEFAULT 0,
  raw_response LONGTEXT,
  error LONGTEXT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX idx_memory_extract_runs_task ON memory_extract_runs(task_id);

CREATE TABLE IF NOT EXISTS archive_runs (
  id VARCHAR(64) PRIMARY KEY,
  run_id VARCHAR(255),
  window_start DATETIME,
  window_end DATETIME,
  exported_count INTEGER DEFAULT 0,
  uri LONGTEXT,
  checksum LONGTEXT,
  status VARCHAR(255) DEFAULT 'running',
  error LONGTEXT,
  started_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  finished_at DATETIME
);

CREATE INDEX idx_archive_runs_run ON archive_runs(run_id);
