"""
发布平台账号绑定服务。

通过 Playwright 打开可见浏览器，让用户扫码/网页登录目标平台；
登录成功后保存 storage_state，后续发布可直接复用绑定账号。
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

from playwright.async_api import async_playwright

from services.publishers import Publisher


class PublishAccountService:
    """管理本地发布账号登录态。"""

    def __init__(self, base_dir: Optional[str] = None):
        root = Path(__file__).resolve().parents[1]
        self.base_dir = Path(base_dir or os.getenv(
            "PUBLISH_ACCOUNT_STATE_DIR",
            str(root / "data" / "publish_accounts"),
        ))
        self.account_id = os.getenv("PUBLISH_ACCOUNT_ID", "default").strip() or "default"
        self.publisher = Publisher()

    def _safe_platform(self, platform: str) -> str:
        platform_id = (platform or "").strip().lower()
        if not platform_id:
            raise ValueError("请指定发布平台")
        if platform_id not in self.publisher.get_supported_platforms():
            raise ValueError(f"不支持的平台: {platform_id}")
        return platform_id

    def _state_path(self, platform: str, account_id: Optional[str] = None) -> Path:
        platform_id = self._safe_platform(platform)
        account = (account_id or self.account_id).strip() or "default"
        safe_account = "".join(ch for ch in account if ch.isalnum() or ch in ("-", "_")) or "default"
        return self.base_dir / safe_account / f"{platform_id}.json"

    def scoped_account_ref(self, platform: str, *, tenant_id: str = "", workspace_id: str = "", user_id: str = "", account_id: Optional[str] = None) -> str:
        """阶段 4：账号隔离作用域（租户/空间/用户/平台/账号 → 独立登录态目录）。"""
        from services.publish_job_service import resolve_account_ref

        return resolve_account_ref(tenant_id or "default", workspace_id or "", user_id or "", platform, account_id or self.account_id)

    def _scoped_state_path(self, platform: str, account_ref: str) -> Path:
        from services.publish_job_service import isolated_state_path

        return isolated_state_path(account_ref, self._safe_platform(platform))

    def get_state_path(self, platform: str, account_id: Optional[str] = None, *, account_ref: str = "") -> Optional[str]:
        path = self._scoped_state_path(platform, account_ref) if account_ref else self._state_path(platform, account_id)
        return str(path) if path.exists() else None

    def get_status(self, platform: str, account_id: Optional[str] = None, *, account_ref: str = "") -> dict:
        path = self._scoped_state_path(platform, account_ref) if account_ref else self._state_path(platform, account_id)
        platform_id = self._safe_platform(platform)
        config = self.publisher.engine.load_config(platform_id)
        stat = path.stat() if path.exists() else None
        return {
            "platform": platform_id,
            "platform_name": config.get("platform", {}).get("name", platform_id),
            "bound": path.exists(),
            "account_id": (account_id or self.account_id).strip() or "default",
            "account_ref": account_ref,
            "isolated": bool(account_ref),
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)) if stat else "",
        }

    def list_status(self, account_id: Optional[str] = None, *, account_ref: str = "") -> list[dict]:
        return [self.get_status(platform, account_id, account_ref=account_ref) for platform in self.publisher.get_supported_platforms()]

    def remove(self, platform: str, account_id: Optional[str] = None, *, account_ref: str = "") -> bool:
        path = self._scoped_state_path(platform, account_ref) if account_ref else self._state_path(platform, account_id)
        if path.exists():
            path.unlink()
            return True
        return False

    async def bind(self, platform: str, account_id: Optional[str] = None, timeout_seconds: int = 180, *, account_ref: str = "") -> dict:
        """打开平台登录页，等待用户扫码登录并保存登录态（account_ref 指定时写入隔离作用域目录）。"""
        platform_id = self._safe_platform(platform)
        config = self.publisher.engine.load_config(platform_id)
        platform_name = config.get("platform", {}).get("name", platform_id)
        editor_url = config.get("platform", {}).get("editor_url")
        if not editor_url:
            raise ValueError(f"{platform_name} 未配置 editor_url")

        state_path = self._scoped_state_path(platform_id, account_ref) if account_ref else self._state_path(platform_id, account_id)
        state_path.parent.mkdir(parents=True, exist_ok=True)

        timeout_seconds = max(30, min(int(timeout_seconds or 180), 600))
        deadline = time.monotonic() + timeout_seconds

        async with async_playwright() as p:
            launch_options = {
                "headless": False,
                "args": ["--no-sandbox", "--disable-setuid-sandbox"],
            }
            browser_channel = os.getenv("PUBLISH_BROWSER_CHANNEL", "").strip()
            if browser_channel:
                launch_options["channel"] = browser_channel

            browser = await p.chromium.launch(**launch_options)
            ctx = await browser.new_context(viewport={"width": 1440, "height": 960})
            page = await ctx.new_page()
            try:
                await page.goto(editor_url, timeout=60000)

                login_check = config.get("login_check", {})
                started_at = time.monotonic()
                while time.monotonic() < deadline:
                    # 给平台一次跳转到登录页的机会，避免编辑器地址短暂停留时被误判为已登录。
                    if time.monotonic() - started_at >= 3 and await self._is_logged_in(
                        page,
                        login_check,
                        config.get("platform", {}),
                    ):
                        await ctx.storage_state(path=str(state_path))
                        await browser.close()
                        return {
                            "success": True,
                            "platform": platform_id,
                            "platform_name": platform_name,
                            "message": f"{platform_name} 账号绑定成功",
                            "account": self.get_status(platform_id, account_id),
                        }
                    await page.wait_for_timeout(1500)

                await browser.close()
                return {
                    "success": False,
                    "platform": platform_id,
                    "platform_name": platform_name,
                    "message": f"绑定超时：请在 {timeout_seconds} 秒内完成扫码/登录",
                }
            except Exception:
                await browser.close()
                raise

    async def _is_logged_in(self, page, login_check: dict, platform_config: Optional[dict] = None) -> bool:
        """判断是否已经完成登录。

        不能只看 URL：部分平台进入编辑器后会延迟跳转登录页，容易误判。
        因此这里同时要求检测到平台配置中的认证 Cookie。
        """
        if not login_check:
            url_ok = True
        else:
            check_type = login_check.get("type")
            value = str(login_check.get("value", "")).lower()

            if check_type == "url_not_contains":
                url_ok = bool(value) and value not in page.url.lower()
            elif check_type == "url_contains":
                url_ok = bool(value) and value in page.url.lower()
            else:
                selector = login_check.get("selector")
                if check_type == "selector_exists" and selector:
                    url_ok = await page.locator(selector).count() > 0
                elif check_type == "selector_not_exists" and selector:
                    url_ok = await page.locator(selector).count() == 0
                else:
                    url_ok = True

        if not url_ok:
            return False

        return await self._has_auth_cookie(page, platform_config or {})

    async def _has_auth_cookie(self, page, platform_config: dict) -> bool:
        """检测当前浏览器上下文里是否有平台认证 Cookie。"""
        auth_cookie_names = [
            str(name).lower()
            for name in (platform_config.get("auth_cookie_names") or [])
            if str(name).strip()
        ]
        cookie_domain = str(platform_config.get("cookie_domain") or "").lstrip(".").lower()

        if not auth_cookie_names:
            # 没配置认证 Cookie 时退回“至少存在目标域 Cookie”，但不建议长期依赖。
            auth_cookie_names = []

        cookies = await page.context.cookies()
        for cookie in cookies:
            name = str(cookie.get("name") or "").lower()
            domain = str(cookie.get("domain") or "").lstrip(".").lower()
            value = str(cookie.get("value") or "")

            if not value:
                continue
            if cookie_domain and not domain.endswith(cookie_domain):
                continue
            if auth_cookie_names:
                if name in auth_cookie_names:
                    return True
            else:
                return True

        return False
