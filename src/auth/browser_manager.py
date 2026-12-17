"""
浏览器管理器 - 负责抖音网页端的自动化操作
"""

import asyncio
import base64
import json
import os
import tempfile
from datetime import datetime
from typing import Dict, List, Optional, Any
from urllib.parse import urlparse

from playwright.async_api import async_playwright, Browser, BrowserContext, Page
from loguru import logger

from .exceptions import BrowserError, LoginError, QRCodeExpiredError
from ..config.settings import settings


class BrowserManager:
    """浏览器管理器"""
    
    def __init__(self):
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self.playwright = None
        self._initialized = False
        self._login_pages: Dict[str, Page] = {}  # 存储登录页面
        self._login_page_meta: Dict[str, Dict[str, Any]] = {}  # 登录页创建时间/基线Cookie/QR路径
        
    async def initialize(self) -> None:
        """初始化浏览器"""
        if self._initialized:
            return
            
        try:
            self.playwright = await async_playwright().start()
            
            # 浏览器配置
            browser_args = [
                '--no-sandbox',
                '--disable-blink-features=AutomationControlled',
                '--disable-extensions',
                '--disable-plugins',
                '--disable-dev-shm-usage',
                '--disable-gpu',
                '--no-first-run',
                '--no-default-browser-check',
                '--disable-background-timer-throttling',
                '--disable-backgrounding-occluded-windows',
                '--disable-renderer-backgrounding'
            ]
            
            if settings.PROXY_ENABLED and settings.PROXY_URL:
                proxy_config = {"server": settings.PROXY_URL}
                if settings.PROXY_USERNAME and settings.PROXY_PASSWORD:
                    proxy_config.update({
                        "username": settings.PROXY_USERNAME,
                        "password": settings.PROXY_PASSWORD
                    })
            else:
                proxy_config = None
            
            # 启动浏览器
            self.browser = await self.playwright.chromium.launch(
                headless=settings.BROWSER_HEADLESS,
                args=browser_args,
                proxy=proxy_config
            )
            
            # 创建上下文
            context_options = {
                "viewport": {"width": 1920, "height": 1080},
                "user_agent": settings.DOUYIN_USER_AGENT,
                "locale": "zh-CN",
                "timezone_id": "Asia/Shanghai"
            }
            
            if settings.BROWSER_USER_DATA_DIR:
                context_options["storage_state"] = settings.BROWSER_USER_DATA_DIR
            
            self.context = await self.browser.new_context(**context_options)
            
            # 设置默认超时
            self.context.set_default_timeout(settings.BROWSER_TIMEOUT)
            
            self._initialized = True
            logger.info("浏览器初始化成功")
            
        except Exception as e:
            logger.error(f"浏览器初始化失败: {e}")
            await self.cleanup()
            raise BrowserError(f"浏览器初始化失败: {e}")
    
    async def cleanup(self) -> None:
        """清理浏览器资源"""
        try:
            # 关闭所有登录页面并清理临时二维码
            for qr_uuid in list(self._login_pages.keys()):
                await self._cleanup_login_page(qr_uuid)
            self._login_page_meta.clear()
            
            if self.page and not self.page.is_closed():
                await self.page.close()
            
            if self.context:
                await self.context.close()
            
            if self.browser:
                await self.browser.close()
            
            if self.playwright:
                await self.playwright.stop()
            
            self._initialized = False
            logger.info("浏览器资源清理完成")
            
        except Exception as e:
            logger.error(f"浏览器清理失败: {e}")
    
    async def _ensure_initialized(self) -> None:
        """确保浏览器已初始化"""
        if not self._initialized:
            await self.initialize()
    
    async def _create_login_page(self) -> Page:
        """创建登录页面"""
        await self._ensure_initialized()
        
        page = await self.context.new_page()
        
        # 设置页面事件监听
        page.on("dialog", lambda dialog: asyncio.create_task(dialog.dismiss()))
        
        # 注入反检测脚本
        await page.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined,
            });
            
            window.chrome = {
                runtime: {},
            };
            
            Object.defineProperty(navigator, 'languages', {
                get: () => ['zh-CN', 'zh', 'en'],
            });
            
            Object.defineProperty(navigator, 'plugins', {
                get: () => [1, 2, 3, 4, 5],
            });
        """)
        
        return page
    
    # 登录弹窗内二维码元素（2026-12 抖音网页版结构；旧版 .login-qrcode 已失效）
    _QR_MODAL_SELECTOR = "#douyin_login_comp_scan_code_qrcode img"
    _LOGIN_BUTTON_SELECTOR = "button:has-text('登录')"
    _SESSION_COOKIE_NAMES = ("sessionid", "sid_tt", "sessionid_ss")
    _QR_TTL_SECONDS = 300

    @classmethod
    def _session_cookie_map(cls, cookies: List[Dict]) -> Dict[str, str]:
        return {
            c.get("name"): str(c.get("value") or "")
            for c in cookies
            if c.get("name") in cls._SESSION_COOKIE_NAMES and c.get("value")
        }

    async def _clear_session_cookies(self) -> None:
        """清理 context 中残留的登录 Cookie，避免未扫码即凭旧 Cookie 误判成功"""
        if not self.context:
            return
        try:
            # Playwright >= 1.43 支持按 name 清理
            for name in self._SESSION_COOKIE_NAMES:
                await self.context.clear_cookies(name=name)
        except TypeError:
            await self.context.clear_cookies()
        except Exception as e:
            logger.warning(f"清理残留登录 Cookie 失败: {e}")
            await self.context.clear_cookies()

    async def _cleanup_login_page(self, qr_uuid: str) -> None:
        """关闭登录页并删除临时二维码图片"""
        page = self._login_pages.pop(qr_uuid, None)
        if page and not page.is_closed():
            try:
                await page.close()
            except Exception:
                pass
        meta = self._login_page_meta.pop(qr_uuid, None)
        if meta and meta.get("qr_image_path") and os.path.exists(meta["qr_image_path"]):
            try:
                os.remove(meta["qr_image_path"])
            except Exception as e:
                logger.warning(f"删除临时二维码失败: {e}")

    async def get_qrcode(self) -> Dict[str, Any]:
        """获取登录二维码（首页登录弹窗流程；先隔离旧登录态）"""
        page = None
        try:
            await self._ensure_initialized()
            await self._clear_session_cookies()
            baseline_session = self._session_cookie_map(await self.context.cookies())

            # 创建新的登录页面
            page = await self._create_login_page()

            # 访问抖音首页；未登录时右上角出现「登录」按钮，点击后弹出扫码登录窗
            await page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(4000)

            login_btn = page.locator(self._LOGIN_BUTTON_SELECTOR)
            if await login_btn.count() == 0:
                raise LoginError("未找到登录入口按钮（可能已登录或页面改版）")
            await login_btn.first.click(force=True, timeout=8000)

            # 二维码为弹窗内 base64 PNG，通常在点击后 8~10 秒才渲染出来
            await page.wait_for_selector(self._QR_MODAL_SELECTOR, timeout=20000)

            qr_element = await page.query_selector(self._QR_MODAL_SELECTOR)
            if not qr_element:
                raise LoginError("未找到二维码元素")

            qr_src = await qr_element.get_attribute('src')
            if not qr_src:
                raise LoginError("二维码图片链接为空")

            # 生成唯一ID
            qr_uuid = f"qr_{int(datetime.now().timestamp() * 1000)}"

            # 保存二维码 PNG 到本地（权限收紧），便于展示给用户扫码
            qr_image_path = self._save_qr_image(qr_src, qr_uuid)

            # 保存页面引用与基线用于状态检查
            self._login_pages[qr_uuid] = page
            self._login_page_meta[qr_uuid] = {
                "created_at": datetime.now(),
                "baseline_session": baseline_session,
                "qr_image_path": qr_image_path,
            }

            return {
                "success": True,
                "qr_code_url": qr_src,
                "qr_image_path": qr_image_path,
                "qr_uuid": qr_uuid,
                "message": "二维码获取成功"
            }

        except Exception as e:
            logger.error(f"获取二维码失败: {e}")
            msg = str(e)
            if page:
                frame_urls = [f.url for f in page.frames]
                if any(
                    ("rc-verifycenter" in u) or ("rmc-nocaptcha" in u) or ("verify" in u)
                    for u in frame_urls
                ):
                    msg = (
                        "触发抖音风控验证（rmc-nocaptcha），headless 模式无法出码；"
                        "请设置 BROWSER_HEADLESS=false 使用有头模式完成验证后重试"
                    )
            if page and not page.is_closed():
                await page.close()
            return {
                "success": False,
                "message": f"获取二维码失败: {msg}"
            }

    @staticmethod
    def _save_qr_image(qr_src: str, qr_uuid: str) -> Optional[str]:
        """把二维码 data URL 保存为本地 PNG；失败返回 None"""
        try:
            storage_dir = "data/sessions"
            os.makedirs(storage_dir, exist_ok=True)
            path = os.path.join(storage_dir, f"{qr_uuid}.png")
            if qr_src.startswith("data:"):
                _, b64 = qr_src.split(",", 1)
                with open(path, "wb") as f:
                    f.write(base64.b64decode(b64))
                BrowserManager._restrict_file_permissions(path)
                return os.path.abspath(path)
            return None
        except Exception as e:
            logger.warning(f"保存二维码图片失败: {e}")
            return None

    @staticmethod
    def _restrict_file_permissions(path: str) -> None:
        """收紧本地敏感文件权限（仅当前用户可读）"""
        try:
            os.chmod(path, 0o600)
            if os.name == "nt":
                import subprocess
                user = os.environ.get("USERNAME")
                if user:
                    subprocess.run(
                        ["icacls", path, "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
                        capture_output=True, timeout=5, check=False,
                    )
        except Exception as e:
            logger.warning(f"收紧文件权限失败({path}): {e}")

    async def check_qrcode_status(self, qr_uuid: str) -> Dict[str, Any]:
        """检查二维码状态（带 TTL、新 Cookie 变化检测与真实登录态校验）"""
        from ..core.web_client import DouyinWebClient, DouyinWebAPIError

        page = self._login_pages.get(qr_uuid)
        if not page or page.is_closed():
            await self._cleanup_login_page(qr_uuid)
            return {"status": "expired", "message": "二维码已过期"}

        meta = self._login_page_meta.get(qr_uuid, {})
        created_at = meta.get("created_at") or datetime.now()
        if (datetime.now() - created_at).total_seconds() > self._QR_TTL_SECONDS:
            await self._cleanup_login_page(qr_uuid)
            return {"status": "expired", "message": "二维码已过期"}

        try:
            cookies = await page.context.cookies()
            baseline = meta.get("baseline_session") or {}
            current_session = self._session_cookie_map(cookies)
            # 必须是本次扫码产生的新 session（值发生变化或新增），而非残留 Cookie
            changed_session = any(
                current_session.get(k) and current_session.get(k) != baseline.get(k)
                for k in self._SESSION_COOKIE_NAMES
            )
            if changed_session:
                try:
                    profile = await asyncio.wait_for(
                        DouyinWebClient(page).get_user_profile(), timeout=15
                    )
                except (DouyinWebAPIError, asyncio.TimeoutError) as e:
                    logger.warning(f"检测到新 Cookie 但登录态尚未生效: {e}")
                    profile = None
                if profile and (profile.get("sec_uid") or profile.get("nickname")):
                    await self._save_login_cookies(cookies)
                    await self._cleanup_login_page(qr_uuid)
                    return {
                        "status": "confirmed",
                        "message": "登录成功",
                        "cookies": cookies,
                        "user_info": profile,
                    }

            # 检查弹窗状态文案（已扫码/确认/过期）
            try:
                status_text = await page.inner_text("#douyin_login_comp_scan_code")
            except Exception:
                status_text = ""

            if "已扫码" in status_text or "确认登录" in status_text:
                return {
                    "status": "scanned",
                    "message": "已扫码，请在手机上确认登录"
                }
            if "过期" in status_text or "失效" in status_text or "刷新" in status_text:
                await self._cleanup_login_page(qr_uuid)
                return {"status": "expired", "message": "二维码已过期"}

            return {"status": "waiting", "message": "等待扫码"}

        except Exception as e:
            logger.error(f"检查二维码状态失败: {e}")
            return {"status": "error", "message": f"检查状态失败: {e}"}

        except Exception as e:
            logger.error(f"检查二维码状态失败: {e}")
            return {
                "status": "error",
                "message": f"检查状态失败: {e}"
            }
    
    async def login_with_password(self, username: str, password: str) -> Dict[str, Any]:
        """密码登录"""
        try:
            await self._ensure_initialized()
            
            page = await self._create_login_page()
            
            # 访问登录页
            await page.goto("https://www.douyin.com/passport/web/login/", wait_until="networkidle")
            
            # 切换到密码登录
            password_tab = await page.query_selector('text="密码登录"')
            if password_tab:
                await password_tab.click()
                await page.wait_for_timeout(1000)
            
            # 输入用户名
            username_input = await page.query_selector('input[placeholder*="手机号"]')
            if not username_input:
                username_input = await page.query_selector('input[type="text"]')
            
            if username_input:
                await username_input.fill(username)
                await page.wait_for_timeout(500)
            
            # 输入密码
            password_input = await page.query_selector('input[type="password"]')
            if password_input:
                await password_input.fill(password)
                await page.wait_for_timeout(500)
            
            # 点击登录按钮
            login_button = await page.query_selector('button[type="submit"], .login-button, text="登录"')
            if login_button:
                await login_button.click()
            
            # 等待登录结果
            try:
                await page.wait_for_function(
                    "window.location.href.includes('douyin.com') && !window.location.href.includes('passport')",
                    timeout=10000
                )
                
                # 登录成功
                cookies = await page.context.cookies()
                await self._save_login_cookies(cookies)
                
                await page.close()
                
                return {
                    "success": True,
                    "message": "登录成功",
                    "cookies": cookies
                }
                
            except:
                # 检查是否需要验证码
                captcha_element = await page.query_selector('.captcha, .verify, .slider')
                if captcha_element:
                    return {
                        "success": False,
                        "message": "需要验证码验证",
                        "require_captcha": True
                    }
                
                # 检查错误信息
                error_element = await page.query_selector('.error-msg, .login-error')
                if error_element:
                    error_text = await error_element.inner_text()
                    return {
                        "success": False,
                        "message": error_text
                    }
                
                return {
                    "success": False,
                    "message": "登录失败，请检查用户名和密码"
                }
                
        except Exception as e:
            logger.error(f"密码登录失败: {e}")
            if 'page' in locals():
                await page.close()
            return {
                "success": False,
                "message": f"登录失败: {e}"
            }
    
    async def _save_login_cookies(self, cookies: List[Dict]) -> None:
        """保存登录Cookie"""
        try:
            # 创建存储目录
            storage_dir = "data/sessions"
            os.makedirs(storage_dir, exist_ok=True)
            
            # 保存cookie到文件（原子写入 + 收紧权限）
            cookie_file = os.path.join(storage_dir, "douyin_cookies.json")
            tmp_file = cookie_file + ".tmp"
            with open(tmp_file, 'w', encoding='utf-8') as f:
                json.dump(cookies, f, ensure_ascii=False, indent=2)
            self._restrict_file_permissions(tmp_file)
            os.replace(tmp_file, cookie_file)
            self._restrict_file_permissions(cookie_file)
            
            logger.info(f"Cookie保存成功: {len(cookies)} 个")
            
        except Exception as e:
            logger.error(f"保存Cookie失败: {e}")
    
    async def load_cookies_from_file(self, cookie_file: str = None) -> List[Dict]:
        """从文件加载Cookie"""
        try:
            if not cookie_file:
                cookie_file = "data/sessions/douyin_cookies.json"
            
            if not os.path.exists(cookie_file):
                logger.warning(f"Cookie文件不存在: {cookie_file}")
                return []
            
            with open(cookie_file, 'r', encoding='utf-8') as f:
                cookies = json.load(f)
            
            logger.info(f"Cookie加载成功: {len(cookies)} 个")
            return cookies
            
        except Exception as e:
            logger.error(f"加载Cookie失败: {e}")
            return []
    
    async def set_cookies(self, cookies: List[Dict]) -> None:
        """设置Cookie到浏览器"""
        try:
            await self._ensure_initialized()
            await self.context.add_cookies(cookies)
            logger.info("Cookie设置成功")
            
        except Exception as e:
            logger.error(f"设置Cookie失败: {e}")
    
    async def login_with_cookies(self, cookie_file: str = None) -> Dict[str, Any]:
        """使用Cookie登录"""
        try:
            await self._ensure_initialized()
            
            # 加载Cookie
            cookies = await self.load_cookies_from_file(cookie_file)
            if not cookies:
                return {
                    "success": False,
                    "message": "Cookie文件不存在或为空"
                }
            
            # 设置Cookie
            await self.set_cookies(cookies)
            
            # 验证登录状态
            is_valid = await self.validate_login_status()
            
            if is_valid:
                # 获取用户信息
                user_info = await self.get_user_info()
                return {
                    "success": True,
                    "message": "Cookie登录成功",
                    "user_info": user_info,
                    "cookies": cookies
                }
            else:
                return {
                    "success": False,
                    "message": "Cookie已失效或无效"
                }
                
        except Exception as e:
            logger.error(f"Cookie登录失败: {e}")
            return {
                "success": False,
                "message": f"Cookie登录失败: {e}"
            }

    async def validate_login_status(self) -> bool:
        """验证登录状态（通过内部 API 校验，不再依赖失效的 DOM 选择器）"""
        from ..core.web_client import DouyinWebClient, DouyinWebAPIError

        try:
            await self._ensure_initialized()
            if not self._session_cookie_map(await self.context.cookies()):
                return False
            page = await self.context.new_page()
            try:
                await page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=15000)
                await page.wait_for_timeout(1500)
                profile = await asyncio.wait_for(DouyinWebClient(page).get_user_profile(), timeout=15)
                return bool(profile.get("sec_uid") or profile.get("nickname"))
            except (DouyinWebAPIError, asyncio.TimeoutError):
                return False
            finally:
                if not page.is_closed():
                    await page.close()
        except Exception as e:
            logger.error(f"验证登录状态失败: {e}")
            return False

    async def get_user_info(self) -> Optional[Dict[str, Any]]:
        """获取当前登录用户信息（走内部 API）"""
        from ..core.web_client import DouyinWebClient, DouyinWebAPIError

        try:
            await self._ensure_initialized()
            page = await self.context.new_page()
            try:
                await page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=15000)
                await page.wait_for_timeout(1500)
                return await asyncio.wait_for(DouyinWebClient(page).get_user_profile(), timeout=15)
            except (DouyinWebAPIError, asyncio.TimeoutError):
                return None
            finally:
                if not page.is_closed():
                    await page.close()
        except Exception as e:
            logger.error(f"获取用户信息失败: {e}")
            return None
    
    def _parse_count(self, count_text: str) -> int:
        """解析数量字符串"""
        try:
            count_text = count_text.strip()
            if "万" in count_text:
                return int(float(count_text.replace("万", "")) * 10000)
            elif "千" in count_text:
                return int(float(count_text.replace("千", "")) * 1000)
            else:
                return int(count_text)
        except:
            return 0
    
    async def __aenter__(self):
        """异步上下文管理器入口"""
        await self.initialize()
        return self
    
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """异步上下文管理器出口"""
        await self.cleanup()
