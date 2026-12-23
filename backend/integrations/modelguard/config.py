"""
ModelGuard 插件配置（阶段 F，§2.11）：`MODELGUARD_*` 环境变量解析。

默认 `MODELGUARD_ENABLED=false` 时插件全 no-op（所有既有行为不变）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


@dataclass
class ModelGuardConfig:
    enabled: bool = False
    mode: str = "gateway"            # gateway | callback
    base_url: str = "http://127.0.0.1:8000"
    api_key: str = ""
    app: str = "vibe-blog"
    tool_gate_mode: str = "observe"  # off | observe | enforce
    audit_events: bool = True
    timeout_seconds: float = 3.0
    fail_open: bool = True

    @classmethod
    def from_env(cls) -> "ModelGuardConfig":
        base_url = (os.getenv("MODELGUARD_BASE_URL", "http://127.0.0.1:8000").strip() or "http://127.0.0.1:8000").rstrip("/")
        return cls(
            enabled=_env_bool("MODELGUARD_ENABLED", False),
            mode=(os.getenv("MODELGUARD_MODE", "gateway").strip().lower() or "gateway"),
            base_url=base_url,
            api_key=os.getenv("MODELGUARD_API_KEY", "").strip(),
            app=(os.getenv("MODELGUARD_APP", "vibe-blog").strip() or "vibe-blog"),
            tool_gate_mode=(os.getenv("MODELGUARD_TOOL_GATE_MODE", "observe").strip().lower() or "observe"),
            audit_events=_env_bool("MODELGUARD_AUDIT_EVENTS", True),
            timeout_seconds=max(0.1, _env_float("MODELGUARD_TIMEOUT_SECONDS", 3.0)),
            fail_open=_env_bool("MODELGUARD_FAIL_OPEN", True),
        )

    @property
    def gateway_base_url(self) -> str:
        """OpenAI 兼容网关地址：`<base_url>/v1`。"""
        if self.base_url.endswith("/v1"):
            return self.base_url
        return f"{self.base_url}/v1"

    def auth_headers(self) -> dict:
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
            headers["X-API-Key"] = self.api_key
        return headers

    def headers_for_session(self, session_id: Optional[str] = None, user_id: Optional[str] = None) -> dict:
        """每次模型请求动态注入的 ModelGuard 头（会话/应用/用户）。"""
        headers = {
            "X-ModelGuard-App": self.app,
        }
        if session_id:
            headers["X-ModelGuard-Session"] = session_id
        if user_id:
            headers["X-ModelGuard-User"] = user_id
        return headers
