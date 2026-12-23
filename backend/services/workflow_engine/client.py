"""TypeScript 工作流服务的 HTTP 客户端（Python -> TS，内部 HMAC 鉴权）。

接口（v1，见 docs/plans/2026-12-23-phase0-baseline-inventory.md §5.1）：
- POST /internal/workflows/blog                      启动博客生成 Workflow（task_id 幂等）
- POST /internal/workflows/<workflow_id>/signal/approval  审批 Signal（round + request_id 去重）
- POST /internal/workflows/<workflow_id>/cancel       取消
- GET  /internal/workflows/<workflow_id>              查询状态

启动结果未知（超时/连接失败）时，调用方按同一 workflow_id/task_id 先查询再重试（查询优先）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import httpx

from .config import get_config
from .identity import SERVICE_PYTHON, encode_body, sign_request

logger = logging.getLogger(__name__)


class WorkflowClientError(Exception):
    """TS 服务调用失败；`ambiguous=True` 表示结果未知（可先查询再重试）。"""

    def __init__(self, message: str, *, status_code: int = 0, ambiguous: bool = False, body: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.ambiguous = ambiguous
        self.body = body


class WorkflowTsClient:
    def __init__(self, base_url: Optional[str] = None, timeout: Optional[float] = None, transport=None):
        cfg = get_config()
        self.base_url = (base_url or cfg.ts_url).rstrip("/")
        self.timeout = timeout if timeout is not None else cfg.request_timeout_seconds
        self._transport = transport

    def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        body = encode_body(payload or {}) if payload is not None else b""
        headers = sign_request(method, path, body, service=SERVICE_PYTHON)
        headers["Content-Type"] = "application/json"
        headers["X-Request-Id"] = (payload or {}).get("request_id", "") or ""
        url = f"{self.base_url}{path}"
        try:
            with httpx.Client(timeout=self.timeout, transport=self._transport) as client:
                resp = client.request(method, url, content=body if payload is not None else None, headers=headers)
        except httpx.TimeoutException as exc:
            raise WorkflowClientError(f"TS 服务超时: {method} {path}: {exc}", ambiguous=True) from exc
        except httpx.HTTPError as exc:
            raise WorkflowClientError(f"TS 服务不可达: {method} {path}: {exc}", ambiguous=True) from exc
        try:
            data = resp.json()
        except ValueError:
            data = {"raw": resp.text[:1000]}
        if resp.status_code >= 400:
            raise WorkflowClientError(
                f"TS 服务返回 {resp.status_code}: {data}",
                status_code=resp.status_code,
                ambiguous=resp.status_code >= 500,
                body=data,
            )
        return data if isinstance(data, dict) else {"data": data}

    def start_blog_workflow(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/internal/workflows/blog", payload)

    def signal_approval(self, workflow_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        path = f"/internal/workflows/{workflow_id}/signal/approval"
        return self._request("POST", path, payload)

    def cancel_workflow(self, workflow_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        path = f"/internal/workflows/{workflow_id}/cancel"
        return self._request("POST", path, payload)

    def describe_workflow(self, workflow_id: str) -> Dict[str, Any]:
        path = f"/internal/workflows/{workflow_id}"
        return self._request("GET", path, None)

    def query_workflow_by_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """启动结果未知时按 task_id 查询是否已存在（TS 侧 GET /internal/workflows/by-task/<task_id>）。"""
        try:
            data = self._request("GET", f"/internal/workflows/by-task/{task_id}", None)
            return data.get("workflow") or data
        except WorkflowClientError as exc:
            if exc.status_code == 404:
                return None
            raise

    # ── 阶段 4：企业审核流 Workflow（TS Temporal）──

    def start_enterprise_workflow(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/internal/workflows/enterprise", payload)

    def signal_enterprise_approval(self, workflow_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", f"/internal/workflows/enterprise/{workflow_id}/signal/approval", payload)

    def describe_enterprise_workflow(self, workflow_id: str) -> Dict[str, Any]:
        return self._request("GET", f"/internal/workflows/enterprise/{workflow_id}", None)

    def cancel_enterprise_workflow(self, workflow_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", f"/internal/workflows/enterprise/{workflow_id}/cancel", payload)

    # ── 阶段 4：Stagehand 发布 Workflow（TS Temporal）──

    def start_publish_workflow(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/internal/workflows/publish", payload)

    def signal_publish_confirmation(self, workflow_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", f"/internal/workflows/publish/{workflow_id}/signal/confirmation", payload)

    def describe_publish_workflow(self, workflow_id: str) -> Dict[str, Any]:
        return self._request("GET", f"/internal/workflows/publish/{workflow_id}", None)

    def cancel_publish_workflow(self, workflow_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", f"/internal/workflows/publish/{workflow_id}/cancel", payload)


def get_client() -> WorkflowTsClient:
    return WorkflowTsClient()
