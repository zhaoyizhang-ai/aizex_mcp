"""Login manager for Aizex authentication via Authing SSO."""

import asyncio
import logging

from playwright.async_api import Page, BrowserContext

from src.core.settings import Settings
from src.browser.state import StateMachine, AizexStatus
from src.browser.selectors import SelectorManager
from src.core.errors import LoginFailedError

logger = logging.getLogger(__name__)


class LoginManager:
    """Manages Aizex login state via Authing SSO."""

    def __init__(
        self,
        settings: Settings,
        state: StateMachine,
        selector_manager: SelectorManager,
    ) -> None:
        self.settings = settings
        self.state = state
        self.selector_manager = selector_manager

    async def is_logged_in(self, page: Page) -> bool:
        """Check if the user is logged in."""
        try:
            url = page.url or ""

            # 在聊天域名上（memofun.net），检查是否有输入框
            if "memofun.net" in url:
                if await self.selector_manager.exists(page, "input_box"):
                    return True

            # 在 aizex.net 面板（已登录状态）
            if "aizex.net" in url and "authing" not in url:
                try:
                    logged_in = page.locator('text="已登录"')
                    if await logged_in.count() > 0:
                        return True
                except Exception:
                    pass
                try:
                    start_btn = page.locator('text="开始使用"')
                    if await start_btn.count() > 0:
                        return True
                except Exception:
                    pass

            # 检查选择器中的登录成功标记
            if await self.selector_manager.exists(page, "login_success_marker"):
                return True

            return False
        except Exception as e:
            logger.debug(f"Error checking login status: {e}")
            return False

    async def is_login_page(self, page: Page) -> bool:
        """Check if the current page is a login page."""
        try:
            url = page.url or ""
            if "authing" in url:
                return True
            if await self.selector_manager.exists(page, "login_username"):
                return True
            if await self.selector_manager.exists(page, "login_password"):
                return True
            return False
        except Exception as e:
            logger.debug(f"Error checking login page: {e}")
            return False

    async def login_via_authing(self, page: Page, ctx: BrowserContext) -> bool:
        """在 Authing SSO 页面完成登录。

        流程：
        1. 确保在密码登录 tab
        2. 填邮箱 + 密码
        3. 点登录
        4. 等待跳转回 aizex.net

        Returns:
            True if login succeeded.
        """
        try:
            logger.info("Authing SSO: starting login flow")
            await asyncio.sleep(2)

            # 确保在密码登录 tab
            pwd_tab = page.locator('text="密码登录"')
            if await pwd_tab.count() > 0:
                await pwd_tab.click()
                await asyncio.sleep(1)
                logger.info("Authing SSO: switched to 密码登录 tab")

            # 填邮箱
            email_input = page.locator('input[placeholder*="邮箱"]')
            if await email_input.count() == 0:
                email_input = page.locator('input[type="text"]').first
            if await email_input.count() > 0:
                await email_input.fill(self.settings.username)
                logger.info("Authing SSO: filled email")
            else:
                logger.error("Authing SSO: email input not found")
                return False

            # 填密码
            pwd_input = page.locator('input[type="password"]')
            if await pwd_input.count() > 0:
                await pwd_input.fill(self.settings.password)
                logger.info("Authing SSO: filled password")
            else:
                logger.error("Authing SSO: password input not found")
                return False

            # 点登录按钮
            login_btn = page.locator('button:has-text("登 录")')
            if await login_btn.count() == 0:
                login_btn = page.locator('button:has-text("登录")')
            if await login_btn.count() > 0:
                await login_btn.click()
                logger.info("Authing SSO: clicked login button")
            else:
                await pwd_input.press("Enter")
                logger.info("Authing SSO: pressed Enter")

            # 等待跳转回 aizex.net
            for i in range(30):
                await asyncio.sleep(1)
                url = page.url or ""
                if "aizex.net" in url and "authing" not in url:
                    logger.info(f"Authing SSO: login succeeded, redirected to {url}")
                    await asyncio.sleep(2)
                    return True

            logger.error(f"Authing SSO: login timeout, current URL: {page.url}")
            return False

        except Exception as e:
            logger.error(f"Authing SSO login failed: {e}")
            return False
