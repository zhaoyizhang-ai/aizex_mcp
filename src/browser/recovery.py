"""Session recovery: re-enter pool via non-headless browser to bypass Cloudflare."""

import asyncio
import logging
import os
import shutil
from dataclasses import dataclass, field
from typing import Optional, Dict, List
from urllib.parse import urlparse

from playwright.async_api import async_playwright, BrowserContext, Page
from src.core.settings import Settings

logger = logging.getLogger(__name__)


@dataclass
class RecoveryResult:
    """Result of a session recovery attempt."""

    success: bool
    new_base_url: str = ""
    cookies: List[Dict] = field(default_factory=list)
    message: str = ""
    browser_context: Optional[object] = None
    browser_page: Optional[object] = None
    playwright_instance: Optional[object] = None
    credits: Optional[Dict] = None


class SessionRecovery:
    """Handles pool re-entry when session is kicked.

    Flow:
    1. Navigate to aizex.net/plusPool
    2. If not logged in, click "Login / Sign Up" → Authing SSO → login
    3. Click "立即使用" → opens memofun.net in new tab
    4. Capture new base URL and cookies
    """

    POOL_URL = "https://aizex.net/plusPool"

    def __init__(self, settings):
        self.settings = settings
        self.email = settings.username
        self.password = settings.password

    async def recover(
        self, timeout_sec: int = 120, pool_index: int = -1
    ) -> RecoveryResult:
        """Run the full recovery flow."""
        if pool_index < 0:
            pool_index = getattr(self.settings, "pool_index", 0)

        pw = None
        ctx = None
        recovery_succeeded = False
        try:
            pw = await async_playwright().start()

            # 清理可能残留的 SingletonLock
            recovery_profile = f"/tmp/aizex-recovery-profile-{self.settings.instance_id}"
            singleton_lock = os.path.join(recovery_profile, "SingletonLock")
            try:
                if os.path.exists(singleton_lock):
                    os.remove(singleton_lock)
            except Exception:
                try:
                    shutil.rmtree(recovery_profile, ignore_errors=True)
                except Exception:
                    pass

            ctx = await pw.chromium.launch_persistent_context(
                user_data_dir=recovery_profile,
                headless=False,
                ignore_https_errors=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                ],
                viewport={"width": 1280, "height": 720},
            )
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()

            # Step 1: Navigate to pool page
            logger.info("Recovery: navigating to pool page")
            await page.goto(self.POOL_URL, wait_until="domcontentloaded", timeout=30000)
            try:
                await page.wait_for_selector('button, a, [class*="card"]', timeout=10000)
            except Exception:
                pass
            await asyncio.sleep(2)

            # Step 2: Check if login is needed
            # 检查是否有 "Login / Sign Up" 或 "登录/注册"
            needs_login = False
            for login_text in ['Login / Sign Up', '登录/注册', '登录']:
                login_link = page.locator(f'text="{login_text}"')
                if await login_link.count() > 0 and await login_link.first.is_visible():
                    needs_login = True
                    logger.info(f"Recovery: found login button '{login_text}'")
                    break

            if needs_login:
                result = await self._login_flow(page, ctx)
                if not result:
                    return RecoveryResult(success=False, message="Login failed")
                logger.info("Recovery: login successful, continuing to select pool")

            # Step 3: Scrape credits
            scraped_credits = await self._scrape_credits(page)

            # Step 4: Click "立即使用" to enter chat
            logger.info("Recovery: looking for '立即使用' button")
            use_btn = page.locator('text="立即使用"')
            if await use_btn.count() == 0:
                use_btn = page.locator('text="点此一键使用"')

            if await use_btn.count() == 0:
                # 可能有多个 pool 卡片，尝试点击指定的
                logger.warning("Recovery: '立即使用' not found, trying pool cards...")
                return await self._click_pool_card(page, ctx, pool_index)

            pages_before = len(ctx.pages)
            await use_btn.first.click()
            logger.info("Recovery: clicked '立即使用'")

            # Step 5: Wait for new tab (memofun.net)
            new_url = ""
            for i in range(20):
                await asyncio.sleep(1)
                if len(ctx.pages) > pages_before:
                    new_page = ctx.pages[-1]
                    new_url = new_page.url
                    if new_url and "about:blank" not in new_url:
                        logger.info(f"Recovery: new tab opened: {new_url}")
                        break

            if not new_url or "about:blank" in new_url:
                # 检查当前页面是否直接跳转了
                if "memofun.net" in page.url:
                    new_url = page.url
                    logger.info(f"Recovery: page redirected to {new_url}")
                else:
                    return RecoveryResult(
                        success=False,
                        message="Click '立即使用' did not open chat page",
                    )

            parsed = urlparse(new_url)
            base_url = f"{parsed.scheme}://{parsed.netloc}"
            target_page = ctx.pages[-1] if len(ctx.pages) > pages_before else page

            # Step 6: Wait for chat page to load
            try:
                await target_page.wait_for_selector(
                    '#prompt-textarea, div[contenteditable="true"]', timeout=15000
                )
            except Exception:
                await asyncio.sleep(3)

            has_input = (
                await target_page.locator('#prompt-textarea').count() > 0
                or await target_page.locator('div[contenteditable="true"]').count() > 0
            )

            # Collect cookies
            all_cookies = await ctx.cookies()
            relevant_cookies = [
                c for c in all_cookies
                if parsed.netloc in c.get("domain", "") or "aizex.net" in c.get("domain", "")
            ]

            logger.info(
                f"Recovery: success! base_url={base_url} "
                f"has_input={has_input} cookies={len(relevant_cookies)}"
            )

            recovery_succeeded = True
            return RecoveryResult(
                success=True,
                new_base_url=base_url,
                cookies=relevant_cookies,
                message=f"Pool re-entered. URL: {base_url}, chat_ready={has_input}",
                browser_context=ctx,
                browser_page=target_page,
                playwright_instance=pw,
                credits=scraped_credits,
            )

        except Exception as e:
            logger.error(f"Recovery failed: {e}")
            return RecoveryResult(success=False, message=f"Recovery error: {e}")
        finally:
            if not recovery_succeeded:
                try:
                    if ctx:
                        await ctx.close()
                except Exception:
                    pass
                try:
                    if pw:
                        await pw.stop()
                except Exception:
                    pass

    async def _login_flow(self, page: Page, ctx: BrowserContext) -> bool:
        """点击登录按钮 → Authing SSO → 完成登录。

        处理两种情况：
        1. 登录按钮在当前页面跳转到 Authing
        2. 登录按钮打开新标签页到 Authing
        """
        try:
            # 点击登录按钮
            for login_text in ['Login / Sign Up', '登录/注册', '登录']:
                login_link = page.locator(f'text="{login_text}"')
                if await login_link.count() > 0 and await login_link.first.is_visible():
                    await login_link.first.click()
                    logger.info(f"Recovery: clicked '{login_text}'")
                    break

            # 等待跳转到 Authing 或新标签页打开
            await asyncio.sleep(3)

            # 检查是否在当前页面跳转到了 Authing
            if "authing" in page.url:
                logger.info("Recovery: redirected to Authing on current page")
                result = await self._do_authing_login(page, ctx)
                if result:
                    # 登录成功后，导航到 pool 页面
                    await page.goto(self.POOL_URL, wait_until="domcontentloaded", timeout=30000)
                    await asyncio.sleep(2)
                return result

            # 检查是否打开了新标签页
            if len(ctx.pages) > 1:
                new_page = ctx.pages[-1]
                if "authing" in new_page.url:
                    logger.info("Recovery: Authing opened in new tab")
                    result = await self._do_authing_login(new_page, ctx)
                    if result:
                        # 登录成功后，新标签页会跳转到 aizex.net
                        # 等待跳转完成
                        for i in range(20):
                            await asyncio.sleep(1)
                            if "aizex.net" in new_page.url and "authing" not in new_page.url:
                                logger.info(f"Recovery: new tab redirected to {new_page.url}")
                                # 导航到 pool 页面
                                await new_page.goto(
                                    self.POOL_URL, wait_until="domcontentloaded", timeout=30000
                                )
                                await asyncio.sleep(2)
                                return True
                    return result

            # 可能已经自动登录了（Authing session 仍有效）
            if "aizex.net" in page.url:
                logger.info("Recovery: seems already logged in")
                # 导航到 pool 页面
                await page.goto(self.POOL_URL, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(2)
                return True

            logger.error(f"Recovery: unexpected state after login click, URL: {page.url}")
            return False

        except Exception as e:
            logger.error(f"Recovery login flow failed: {e}")
            return False

    async def _do_authing_login(self, page: Page, ctx: BrowserContext) -> bool:
        """在 Authing SSO 页面完成登录。"""
        try:
            await asyncio.sleep(2)

            # 确保在密码登录 tab
            pwd_tab = page.locator('text="密码登录"')
            if await pwd_tab.count() > 0:
                await pwd_tab.click()
                await asyncio.sleep(1)
                logger.info("Authing: switched to 密码登录 tab")

            # 填邮箱
            email_input = page.locator('input[placeholder*="邮箱"]')
            if await email_input.count() == 0:
                email_input = page.locator('input[type="text"]').first
            if await email_input.count() > 0:
                await email_input.fill(self.email)
                logger.info("Authing: filled email")
            else:
                logger.error("Authing: email input not found")
                return False

            # 填密码
            pwd_input = page.locator('input[type="password"]')
            if await pwd_input.count() > 0:
                await pwd_input.fill(self.password)
                logger.info("Authing: filled password")
            else:
                logger.error("Authing: password input not found")
                return False

            # 点登录
            login_btn = page.locator('button:has-text("登 录")')
            if await login_btn.count() == 0:
                login_btn = page.locator('button:has-text("登录")')
            if await login_btn.count() > 0:
                await login_btn.click()
                logger.info("Authing: clicked login")
            else:
                await pwd_input.press("Enter")

            # 等待跳转
            for i in range(30):
                await asyncio.sleep(1)
                url = page.url or ""
                if "aizex.net" in url and "authing" not in url:
                    logger.info(f"Authing: login succeeded, at {url}")
                    await asyncio.sleep(2)
                    return True

            logger.error(f"Authing: login timeout, URL: {page.url}")
            return False

        except Exception as e:
            logger.error(f"Authing login failed: {e}")
            return False

    async def _click_pool_card(self, page: Page, ctx: BrowserContext, pool_index: int, pw=None) -> RecoveryResult:
        """点击号池卡片进入聊天。"""
        try:
            # 尝试找号池卡片
            cards = page.locator('[class*="card"]:visible')
            card_count = await cards.count()
            if card_count == 0:
                return RecoveryResult(
                    success=False, message=f"No pool cards found"
                )

            if pool_index >= card_count:
                pool_index = 0

            logger.info(f"Recovery: clicking pool card #{pool_index}")
            pages_before = len(ctx.pages)
            await cards.nth(pool_index).click()

            new_url = ""
            for i in range(20):
                await asyncio.sleep(1)
                if len(ctx.pages) > pages_before:
                    new_page = ctx.pages[-1]
                    new_url = new_page.url
                    if new_url and "about:blank" not in new_url:
                        break

            if not new_url:
                return RecoveryResult(
                    success=False, message="Pool card click did not open new page"
                )

            parsed = urlparse(new_url)
            base_url = f"{parsed.scheme}://{parsed.netloc}"
            target_page = ctx.pages[-1] if len(ctx.pages) > pages_before else page

            all_cookies = await ctx.cookies()
            relevant_cookies = [
                c for c in all_cookies
                if parsed.netloc in c.get("domain", "") or "aizex.net" in c.get("domain", "")
            ]

            return RecoveryResult(
                success=True,
                new_base_url=base_url,
                cookies=relevant_cookies,
                message=f"Pool card clicked. URL: {base_url}",
                browser_context=ctx,
                browser_page=target_page,
                playwright_instance=pw,
            )
        except Exception as e:
            return RecoveryResult(success=False, message=f"Pool card error: {e}")

    async def _scrape_credits(self, page) -> Optional[Dict]:
        """从 pool 页面提取积分信息。"""
        import re
        try:
            text = await page.inner_text("body")
            result = {}

            # 匹配通用积分
            m_std = re.search(r"通用积分\s*剩余\s*(\d+\.?\d*)", text)
            if m_std:
                result["standard_remaining"] = float(m_std.group(1))
            m_std2 = re.search(r"(\d+\.?\d*)\s*/\s*(\d+\.?\d*)", text)
            if m_std2:
                result["standard_used"] = float(m_std2.group(1))
                result["standard_total"] = float(m_std2.group(2))

            # 匹配高级积分
            m_pre = re.search(r"高级积分\s*剩余\s*(\d+\.?\d*)", text)
            if m_pre:
                result["premium_remaining"] = float(m_pre.group(1))

            if result:
                logger.info(f"Recovery: scraped credits: {result}")
                return result
            return None
        except Exception as e:
            logger.debug(f"Recovery: failed to scrape credits: {e}")
            return None

    async def fetch_credits_standalone(self, timeout_sec: int = 30) -> Optional[Dict]:
        """独立浏览器获取积分，不影响主 session。"""
        pw = None
        ctx = None
        credits_profile = f"/tmp/aizex-credits-profile-{self.settings.instance_id}"
        try:
            pw = await async_playwright().start()

            singleton_lock = os.path.join(credits_profile, "SingletonLock")
            try:
                if os.path.exists(singleton_lock):
                    os.remove(singleton_lock)
            except Exception:
                try:
                    shutil.rmtree(credits_profile, ignore_errors=True)
                except Exception:
                    pass

            ctx = await pw.chromium.launch_persistent_context(
                user_data_dir=credits_profile,
                headless=False,
                ignore_https_errors=True,
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
                viewport={"width": 800, "height": 600},
            )
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()

            logger.info("fetch_credits: navigating to pool page")
            await page.goto(self.POOL_URL, wait_until="domcontentloaded", timeout=15000)
            try:
                await page.wait_for_selector('button, a, [class*="card"]', timeout=10000)
            except Exception:
                pass
            await asyncio.sleep(2)

            # 检查是否需要登录
            for login_text in ['Login / Sign Up', '登录/注册']:
                login_link = page.locator(f'text="{login_text}"')
                if await login_link.count() > 0 and await login_link.first.is_visible():
                    logger.info("fetch_credits: login required")
                    login_ok = await self._login_flow(page, ctx)
                    if not login_ok:
                        return None
                    await page.goto(self.POOL_URL, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)
                    break

            credits = await self._scrape_credits(page)
            logger.info(f"fetch_credits: result = {credits}")
            return credits

        except Exception as e:
            logger.error(f"fetch_credits failed: {e}")
            return None
        finally:
            try:
                if ctx:
                    await ctx.close()
            except Exception:
                pass
            try:
                if pw:
                    await pw.stop()
            except Exception:
                pass
