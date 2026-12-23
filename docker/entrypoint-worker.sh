#!/bin/sh
# vibe-blog 独立 Worker 容器入口（方案 §2.3）
# 镜像构建上下文为 backend/（代码位于 /app）；环境变量：
#   WORKER_CONCURRENCY（默认 4）、WORKER_CRON_ENABLED、OUTBOX_DISPATCHER_ENABLED
set -eu
cd /app
exec python worker.py --concurrency "${WORKER_CONCURRENCY:-4}"
