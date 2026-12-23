"""Persistent interval scheduler for connector synchronization."""
from __future__ import annotations

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)


class ConnectorScheduleService:
    def __init__(self, app):
        self.app = app
        self.poll_seconds = max(5, int(os.getenv("CONNECTOR_SCHEDULER_POLL_SECONDS", "30")))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="connector-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.poll_seconds):
            self.run_due()

    def run_due(self) -> int:
        from services.connector_sync_job_service import get_connector_sync_job_service
        from services.database_service import get_db_service
        db = get_db_service()
        submitted = 0
        for schedule in db.list_due_sync_schedules():
            payload = dict(schedule['payload'])
            payload['_schedule_id'] = schedule['id']
            try:
                job = get_connector_sync_job_service().submit(schedule['connector_id'], payload, self.app)
                db.mark_sync_schedule_started(schedule['id'], job['id'])
                submitted += 1
            except Exception:
                logger.exception("Unable to submit connector schedule %s", schedule['id'])
                db.record_sync_schedule_result(schedule['id'], False)
        return submitted


_service: ConnectorScheduleService | None = None


def init_connector_schedule_service(app) -> ConnectorScheduleService:
    global _service
    _service = ConnectorScheduleService(app)
    _service.start()
    return _service


def get_connector_schedule_service() -> ConnectorScheduleService | None:
    return _service
