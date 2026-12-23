"""Background jobs for Connector synchronization with persistent status."""
from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

logger = logging.getLogger(__name__)


class ConnectorSyncJobService:
    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=max(1, int(os.getenv("CONNECTOR_SYNC_MAX_CONCURRENCY", "2"))))

    def submit(self, connector_id: str, payload: dict[str, Any], app) -> dict[str, Any]:
        from services.database_service import get_db_service
        job = get_db_service().create_sync_job(connector_id, payload)
        self.executor.submit(self._run, job["id"], app)
        return job

    def retry(self, job_id: str, app) -> dict[str, Any] | None:
        from services.database_service import get_db_service
        job = get_db_service().get_sync_job(job_id)
        if not job or job["status"] == "running":
            return None
        get_db_service().update_sync_job(job_id, status="queued", progress=0)
        self.executor.submit(self._run, job_id, app)
        return get_db_service().get_sync_job(job_id)

    def _run(self, job_id: str, app) -> None:
        from services.connectors import connector_registry
        from services.database_service import get_db_service
        db = get_db_service()
        job = db.get_sync_job(job_id)
        if not job:
            return
        db.update_sync_job(job_id, status="running", progress=15, increment_attempt=True)
        schedule_id = job.get("payload", {}).get("_schedule_id")
        try:
            with app.app_context():
                result = connector_registry.sync(job["connector_id"], job["payload"], app)
            db.update_sync_job(job_id, status="completed", progress=100, result=result)
            if schedule_id:
                db.record_sync_schedule_result(schedule_id, True)
        except Exception as exc:
            logger.exception("Connector sync job failed: %s", job_id)
            current = db.get_sync_job(job_id) or job
            max_attempts = max(1, int(os.getenv("CONNECTOR_SYNC_MAX_ATTEMPTS", "3")))
            if current.get("attempt_count", 0) < max_attempts:
                delay = min(300, 2 ** max(0, current.get("attempt_count", 1) - 1) * 10)
                db.update_sync_job(job_id, status="retrying", progress=0, error_message=str(exc))
                self.executor.submit(self._retry_after_delay, job_id, app, delay)
            else:
                db.update_sync_job(job_id, status="dead_letter", progress=100, error_message=str(exc))
                db.create_sync_dead_letter(current, str(exc))
                from services.connector_alert_service import notify_connector_failure
                notify_connector_failure(current, str(exc))
            if schedule_id:
                db.record_sync_schedule_result(schedule_id, False)

    def _retry_after_delay(self, job_id: str, app, delay_seconds: int) -> None:
        time.sleep(delay_seconds)
        self._run(job_id, app)


_service: ConnectorSyncJobService | None = None


def get_connector_sync_job_service() -> ConnectorSyncJobService:
    global _service
    if _service is None:
        _service = ConnectorSyncJobService()
    return _service
