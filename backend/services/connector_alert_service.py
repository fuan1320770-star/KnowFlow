"""Best-effort webhook alerts for connector failures and dead letters."""
import logging
import os
import requests

logger = logging.getLogger(__name__)


def notify_connector_failure(job: dict, error_message: str) -> None:
    url = os.getenv('CONNECTOR_ALERT_WEBHOOK_URL', '').strip()
    if not url:
        logger.warning('Connector failure alert: job=%s connector=%s error=%s', job.get('id'), job.get('connector_id'), error_message)
        return
    try:
        requests.post(url, json={'event': 'connector_sync_failed', 'job_id': job.get('id'), 'connector_id': job.get('connector_id'), 'error': error_message}, timeout=5).raise_for_status()
    except requests.RequestException as exc:
        logger.warning('Connector alert delivery failed: %s', exc)
