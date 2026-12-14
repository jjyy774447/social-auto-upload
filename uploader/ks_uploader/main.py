# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import inspect
import os
from datetime import datetime
from pathlib import Path

from patchright.async_api import Page
from patchright.async_api import Playwright
from patchright.async_api import async_playwright

from conf import BASE_DIR, DEBUG_MODE, LOCAL_CHROME_HEADLESS, LOCAL_CHROME_PATH
from uploader.base_video import BaseVideoUploader
from utils.base_social_media import set_init_script
from utils.files_times import get_absolute_path
from utils.login_qrcode import build_login_qrcode_path
from utils.login_qrcode import decode_qrcode_from_path
from utils.login_qrcode import print_terminal_qrcode
from utils.login_qrcode import remove_qrcode_file
from utils.login_qrcode import save_data_url_image
from utils.log import kuaishou_logger

KUAISHOU_UPLOAD_URL = "https://cp.kuaishou.com/article/publish/video"
KUAISHOU_MANAGE_URL = "https://cp.kuaishou.com/article/manage/video?status=2&from=publish"
KUAISHOU_LOGIN_URL = "https://passport.kuaishou.com/pc/account/login/?sid=kuaishou.web.cp.api&callback=https%3A%2F%2Fcp.kuaishou.com%2Frest%2Finfra%2Fsts%3FfollowUrl%3Dhttps%253A%252F%252Fcp.kuaishou.com%252Farticle%252Fpublish%252Fvideo%26setRootDomain%3Dtrue"
KUAISHOU_UPLOAD_URL_PATTERN = "**/article/publish/video**"
KUAISHOU_MANAGE_URL_PATTERN = "**/article/manage/video?status=2&from=publish**"
KUAISHOU_COOKIE_INVALID_SELECTOR = "div.names div.container div.name:text('机构服务')"
KUAISHOU_PUBLISH_STRATEGY_IMMEDIATE = "immediate"
KUAISHOU_PUBLISH_STRATEGY_SCHEDULED = "scheduled"
KUAISHOU_UPLOAD_TIMEOUT_SECONDS = 480
KUAISHOU_PUBLISH_ATTEMPTS = 3


def _msg(emoji: str, text: str) -> str:
    return f"{emoji} {text}"


async def _dump_page_debug(page, tag: str) -> str:
    """出错时保存整页截图 + 当前 HTML，返回保存目录，便于对照新 DOM 修选择器。"""
    import time
    base = Path("ks_debug")
    base.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    try:
        await page.screenshot(path=str(base / f"{tag}_{ts}.png"), full_page=True)
    except Exception:
        pass
    try:
        (base / f"{tag}_{ts}.html").write_text(await page.content(), encoding="utf-8")
    except Exception:
        pass
    return str(base.resolve())


async def _focus_desc_editor(page) -> None:
    """定位并聚焦快手发布页的『描述』编辑区。

    快手创作者中心 DOM 时有改版，旧的
        get_by_text("描述").locator("xpath=following-sibling::div")
    一旦结构变化就会干等 30s 超时。这里按多种策略依次尝试（都锚定在「描述」
    标签附近，避免误点到标题框），每种短超时快速失败；全部失败则保存截图/HTML
    供排查后抛出明确错误，而不是无脑超时。
    """
    label = page.get_by_text("描述")  # 默认子串匹配，"作品描述" 等也能命中
    strategies = [
        # 旧结构：『描述』相邻 div
        lambda: label.locator("xpath=following-sibling::div"),
        # 新版描述区通常是紧随其后的富文本可编辑区
        lambda: label.locator("xpath=following::div[@contenteditable='true'][1]"),
        # 同容器内的可编辑区
        lambda: label.locator("xpath=ancestor::*[1]//div[@contenteditable='true'][1]"),
        # 兜底：其后第一个任意可编辑元素
        lambda: label.locator("xpath=following::*[@contenteditable='true'][1]"),
    ]
    last_err = None
    for i, make in enumerate(strategies):
        try:
            loc = make().first
            await loc.wait_for(state="visible", timeout=8000)
            await loc.click(force=True)
            if i > 0:
                kuaishou_logger.warning(_msg(
                    "⚠️", f"描述区改用回退策略#{i}定位成功（快手可能已改版，建议核对选择器）"))
            return
        except Exception as e:  # noqa: BLE001
            last_err = e
    dbg = await _dump_page_debug(page, "desc_not_found")
    raise RuntimeError(
        f"未能定位快手『描述』编辑区（疑似发布页改版）。已保存截图/HTML 到 {dbg}，"
        f"请据此更新选择器。最后错误: {last_err}")


async def _click_visible_publish_confirm(page: Page) -> bool:
    """Confirm an already-open Ant Design publish dialog before touching the page behind it."""
    modal = page.locator("div.ant-modal-confirm-centered:visible").first
    if not await modal.count():
        return False

    primary_button = modal.locator("button.ant-btn-primary:visible").first
    if not await primary_button.count():
        raise RuntimeError("快手发布确认弹窗已显示，但未找到可点击的主按钮")

    await primary_button.click(timeout=8000)
    return True


def _print_ks_qrcode(qrcode_content: str, qrcode_path: Path) -> None:
    try:
        print_terminal_qrcode(qrcode_content, qrcode_path, "快手APP", compact=False, border=2)
    except TypeError as exc:
        if "unexpected keyword argument 'compact'" not in str(exc):
            raise
        kuaishou_logger.warning(_msg("😵", "检测到旧版二维码打印函数，小人切回兼容模式继续登录"))
        print_terminal_qrcode(qrcode_content, qrcode_path, "快手APP")


async def _emit_qrcode_callback(qrcode_callback, payload: dict):
    if not qrcode_callback:
        return

    callback_result = qrcode_callback(payload)
    if inspect.isawaitable(callback_result):
        await callback_result


def _build_login_result(
    success: bool,
    status: str,
    message: str,
    account_file: str,
    qrcode: dict | None = None,
    current_url: str = "",
) -> dict:
    return {
        "success": success,
        "status": status,
        "message": message,
        "account_file": str(account_file),
        "qrcode": qrcode,
        "current_url": current_url,
    }


async def _is_ks_cookie_invalid(page: Page, timeout: int = 5000) -> bool:
    try:
        await page.wait_for_selector(KUAISHOU_COOKIE_INVALID_SELECTOR, timeout=timeout)
        return True
    except Exception:
        return False


async def _extract_ks_qrcode_src(page: Page) -> str:
    login_form = page.locator("main#login-form").first
    await login_form.wait_for(state="visible", timeout=30000)

    qrcode_img = login_form.locator('div.qr-login img[alt="qrcode"]').first
    try:
        if not await qrcode_img.count() or not await qrcode_img.is_visible():
            platform_switch = login_form.locator("div.platform-switch").first
            await platform_switch.wait_for(state="visible", timeout=10000)
            await platform_switch.click()
            await asyncio.sleep(1)
    except Exception:
        platform_switch = login_form.locator("div.platform-switch").first
        await platform_switch.wait_for(state="visible", timeout=10000)
        await platform_switch.click()
        await asyncio.sleep(1)

    await qrcode_img.wait_for(state="visible", timeout=15000)

    qrcode_src = await qrcode_img.get_attribute("src")
    if not qrcode_src:
        raise RuntimeError("未获取到快手登录二维码地址")

    return qrcode_src


async def _save_ks_qrcode(page: Page, account_file: str, previous_qrcode_path: Path | None = None, qrcode_callback=None) -> dict:
    qrcode_src = await _extract_ks_qrcode_src(page)
    qrcode_path = save_data_url_image(qrcode_src, build_login_qrcode_path(account_file, suffix="ks_login_qrcode"))

    if previous_qrcode_path and previous_qrcode_path != qrcode_path:
        if remove_qrcode_file(previous_qrcode_path):
            kuaishou_logger.info(_msg("🧹", f"临时二维码文件已清理: {previous_qrcode_path}"))

    kuaishou_logger.info(_msg("🖼️", f"二维码已经准备好啦，已保存到: {qrcode_path}"))
    qrcode_content = decode_qrcode_from_path(qrcode_path)
    if qrcode_content:
        _print_ks_qrcode(qrcode_content, qrcode_path)
    else:
        kuaishou_logger.warning(_msg("😵", f"终端没法完整显示二维码，请打开 {qrcode_path} 扫码"))

    qrcode_info = {
        "image_path": str(qrcode_path),
        "image_data_url": qrcode_src,
    }
    await _emit_qrcode_callback(qrcode_callback, qrcode_info)
    return qrcode_info


async def _is_ks_qrcode_expired(page: Page) -> bool:
    expired_box = page.locator("div.qrcode-status.qrcode-status-timeout").first
    try:
        if not await expired_box.count():
            return False
        return await expired_box.is_visible()
    except Exception:
        return False


async def _is_ks_login_page_gone(page: Page) -> bool:
    try:
        login_form = page.locator("main#login-form").first
        if not await login_form.count():
            return True
        return not await login_form.is_visible()
    except Exception:
        return True


async def cookie_auth(account_file):
    async with async_playwright() as playwright:
        if LOCAL_CHROME_PATH:
            browser = await playwright.chromium.launch(headless=True, executable_path=LOCAL_CHROME_PATH)
        else:
            browser = await playwright.chromium.launch(headless=True, channel="chromium")
        try:
            context = await browser.new_context(storage_state=account_file)
            context = await set_init_script(context)
            page = await context.new_page()
            await page.goto(KUAISHOU_UPLOAD_URL)
            await page.wait_for_timeout(3000)

            # 检查是否被重定向到登录页
            if "passport.kuaishou.com" in page.url:
                kuaishou_logger.info(_msg("🥹", "cookie 已失效（跳到登录页）"))
                return False

            # 检查是否停留在介绍页（未登录状态显示"立即登录"按钮）
            login_btn = page.get_by_text("立即登录")
            if await login_btn.count() > 0:
                kuaishou_logger.info(_msg("🥹", "cookie 已失效（介绍页）"))
                return False

            # 正向证明：上传按钮存在 = 真正已登录
            try:
                upload_btn = page.locator("button[class^='_upload-btn']")
                await upload_btn.wait_for(state="visible", timeout=10000)
                kuaishou_logger.success(_msg("🥳", "cookie 有效"))
                return True
            except Exception:
                # 兜底：旧版检测（"机构服务"元素出现在未登录介绍页）
                if await _is_ks_cookie_invalid(page):
                    kuaishou_logger.info(_msg("🥹", "cookie 已失效（机构服务页）"))
                    return False
                # 都没命中：保守判定为失效，避免假阳性
                kuaishou_logger.warning(_msg("😵", "无法确认 cookie 有效性，按失效处理"))
                return False
        except Exception as exc:
            kuaishou_logger.warning(_msg("😵", f"cookie 校验时出错，按失效处理: {exc}"))
            return False
        finally:
            await browser.close()


async def ks_setup(account_file, handle=False, return_detail=False, qrcode_callback=None, headless: bool = LOCAL_CHROME_HEADLESS, cdp_url: str | None = None):
    account_file = get_absolute_path(account_file, "ks_uploader")
    # CDP 直连真实 Chrome：用户已在真实浏览器里登录，跳过无头 cookie 校验，
    # 否则会另起一个无头 Chromium（正是"提交走无头"的根源）。
    if cdp_url:
        result = _build_login_result(True, "cookie_valid", "CDP 模式跳过 cookie 校验", account_file)
        return result if return_detail else True
    if not os.path.exists(account_file) or not await cookie_auth(account_file):
        if not handle:
            result = _build_login_result(False, "cookie_invalid", "cookie文件不存在或已失效", account_file)
            return result if return_detail else False
        kuaishou_logger.info(_msg("🥹", "cookie 失效了，准备重新登录快手创作者平台"))
        result = await get_ks_cookie(account_file, qrcode_callback=qrcode_callback, headless=headless, cdp_url=cdp_url)
        return result if return_detail else result["success"]

    result = _build_login_result(True, "cookie_valid", "cookie有效", account_file)
    return result if return_detail else True


async def get_ks_cookie(
    account_file,
    qrcode_callback=None,
    headless: bool = LOCAL_CHROME_HEADLESS,
    poll_interval: int = 3,
    max_checks: int = 100,
    cdp_url: str | None = None,
):
    if headless:
        kuaishou_logger.info(_msg("🖼️", "快手登录将以无头模式运行，小人会输出终端二维码并保存本地二维码图片"))

    async with async_playwright() as playwright:
        if cdp_url:
            browser = await playwright.chromium.connect_over_cdp(cdp_url)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            should_close_context = False
        else:
            if LOCAL_CHROME_PATH:
                browser = await playwright.chromium.launch(headless=headless, executable_path=LOCAL_CHROME_PATH)
            else:
                browser = await playwright.chromium.launch(headless=headless, channel="chromium")
            context = await browser.new_context()
            should_close_context = True
        context = await set_init_script(context)
        qrcode_path = None
        qrcode_info = None
        result = _build_login_result(False, "failed", "快手登录失败", account_file)
        try:
            page = await context.new_page()
            await page.goto(KUAISHOU_LOGIN_URL)
            kuaishou_logger.info(_msg("🧍", "请在浏览器里扫码登录快手，小人正在耐心等待"))

            qrcode_info = await _save_ks_qrcode(page, account_file, qrcode_callback=qrcode_callback)
            qrcode_path = Path(qrcode_info["image_path"])

            for _ in range(max_checks):
                if page.url.startswith(KUAISHOU_UPLOAD_URL) or await _is_ks_login_page_gone(page):
                    await context.storage_state(path=account_file)
                    if await cookie_auth(account_file):
                        kuaishou_logger.success(_msg("🥳", "快手扫码登录成功，小人开心收工"))
                        result = _build_login_result(True, "success", "快手扫码登录成功", account_file, qrcode_info, page.url)
                    else:
                        kuaishou_logger.error(_msg("😢", "快手扫码完成了，但 cookie 校验失败"))
                        result = _build_login_result(
                            False,
                            "cookie_invalid",
                            "快手扫码流程结束，但 cookie 校验失败",
                            account_file,
                            qrcode_info,
                            page.url,
                        )
                    return result

                if qrcode_info and await _is_ks_qrcode_expired(page):
                    kuaishou_logger.warning(_msg("😵", "二维码失效了，小人马上去刷新"))
                    refresh_button = page.locator("p.qrcode-refresh").first
                    if await refresh_button.count():
                        await refresh_button.click()
                        await asyncio.sleep(1)
                    qrcode_info = await _save_ks_qrcode(
                        page,
                        account_file,
                        qrcode_path,
                        qrcode_callback=qrcode_callback,
                    )
                    qrcode_path = Path(qrcode_info["image_path"])

                await asyncio.sleep(poll_interval)

            result = _build_login_result(
                False,
                "timeout",
                "等待快手扫码登录超时",
                account_file,
                qrcode_info,
                page.url,
            )
        except Exception as exc:
            result = _build_login_result(False, "failed", str(exc), account_file, current_url=page.url if "page" in locals() else "")
        finally:
            if remove_qrcode_file(qrcode_path):
                kuaishou_logger.info(_msg("🧹", f"临时二维码文件已清理: {qrcode_path}"))
            if not result["success"]:
                kuaishou_logger.error(_msg("😢", f"登录失败: {result['message']}"))
            if should_close_context:
                await context.close()
            await browser.close()

    return result


class KSBaseUploader(BaseVideoUploader):
    def __init__(
        self,
        publish_date: datetime | int,
        account_file,
        publish_strategy: str | None = None,
        debug: bool = DEBUG_MODE,
        headless: bool = LOCAL_CHROME_HEADLESS,
        cdp_url: str | None = None,
        no_publish: bool = False,
    ):
        self.publish_date = publish_date
        self.account_file = str(account_file)
        self.publish_strategy = publish_strategy
        self.debug = debug
        self.headless = headless
        self.local_executable_path = LOCAL_CHROME_PATH
        self.date_format = "%Y-%m-%d %H:%M"
        self.cdp_url = cdp_url
        self.no_publish = no_publish

    async def validate_base_args(self):
        if not self.cdp_url and not os.path.exists(self.account_file):
            raise RuntimeError(f"cookie文件不存在，请先完成快手登录: {self.account_file}")
        # CDP 直连真实 Chrome 时，用户会话已在真实浏览器里登录，
        # 跳过无头 cookie 校验（否则会另起一个无头 Chromium，正是"提交走无头"的根源）。
        if self.cdp_url:
            kuaishou_logger.info(_msg("🔗", "CDP 模式：跳过无头 cookie 校验，直接复用你的 Chrome 会话"))
        elif not await cookie_auth(self.account_file):
            raise RuntimeError(f"cookie文件已失效，请先完成快手登录: {self.account_file}")

        if self.publish_strategy is None:
            self.publish_strategy = (
                KUAISHOU_PUBLISH_STRATEGY_SCHEDULED
                if self.publish_date != 0
                else KUAISHOU_PUBLISH_STRATEGY_IMMEDIATE
            )

        if self.publish_strategy not in {
            KUAISHOU_PUBLISH_STRATEGY_IMMEDIATE,
            KUAISHOU_PUBLISH_STRATEGY_SCHEDULED,
        }:
            raise ValueError(f"不支持的发布策略: {self.publish_strategy}")

        if self.publish_strategy == KUAISHOU_PUBLISH_STRATEGY_SCHEDULED:
            self.publish_date = self.validate_publish_date(self.publish_date)
        else:
            self.publish_date = 0

    async def set_schedule_time(self, page: Page, publish_date: datetime):
        kuaishou_logger.info(_msg("🕒", "小人准备设置定时发布时间"))
        publish_date_str = publish_date.strftime("%Y-%m-%d %H:%M:%S")
        try:
            # 1. 切换到"定时发布"radio
            await page.locator('label.ant-radio-wrapper', has_text="定时发布").click()
            await asyncio.sleep(1.5)

            # 2. 等待时间输入框出现（antd DatePicker: input[placeholder="选择日期时间"], readonly）
            picker = page.locator('input[placeholder="选择日期时间"]')
            await picker.wait_for(state="visible", timeout=8000)
            await picker.click()
            await asyncio.sleep(0.5)

            # 3. 用 React 兼容方式写入（readonly 输入框不能用 .fill()，需用 native setter + 派发事件）
            js_code = """
            (newValue) => {
                const input = document.querySelector('input[placeholder="选择日期时间"]');
                if (!input) return false;
                const nativeSetter = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value'
                ).set;
                nativeSetter.call(input, newValue);
                input.dispatchEvent(new Event('input', { bubbles: true }));
                input.dispatchEvent(new Event('change', { bubbles: true }));
                return true;
            }
            """
            ok = await page.evaluate(js_code, publish_date_str)
            if not ok:
                kuaishou_logger.error("❌ 找不到时间选择器输入框")
                return

            await asyncio.sleep(1)
            # 4. 按 Enter 确认
            await page.keyboard.press("Enter")
            await asyncio.sleep(2)
            kuaishou_logger.info(_msg("✅", f"定时发布时间已设置为 {publish_date_str}"))
        except Exception as exc:
            kuaishou_logger.warning(_msg("🕒", f"设置定时发布失败（可忽略）: {exc}"))

    async def close_guide_overlay(self, page: Page) -> bool:
        """关闭快手创作者平台的 Joyride 引导遮罩。

        Joyride 有两个关键元素：
        1. tooltip (alertdialog) — 引导提示框，有关闭按钮
        2. spotlight (react-joyride__spotlight) — 聚光灯遮罩层，拦截点击事件
        两者可能独立存在。必须都关掉才能正常操作页面。
        """
        closed = False

        # 方式1：点击 tooltip 的关闭/跳过按钮
        joyride_tooltip = page.locator('div[id^="react-joyride-step"] div[role="alertdialog"]')
        if await joyride_tooltip.count() > 0 and await joyride_tooltip.first.is_visible():
            print("检测到 Joyride 引导遮罩，正在关闭...")
            # 尝试多种关闭按钮 selector
            close_selectors = [
                '[aria-label="Skip"], [data-action="skip"], button[title="Skip"]',
                'button:text("跳过")',
                'button:text("我知道了")',
                'button:text("关闭")',
                'button:text("下一步")',  # 有时需要多步跳过
            ]
            for sel in close_selectors:
                btn = page.locator('div[role="alertdialog"]').locator(sel)
                if await btn.count() > 0:
                    await btn.first.click(force=True)
                    await asyncio.sleep(0.5)
                    break
            closed = True

        # 方式2：直接移除 Joyride portal（兜底，确保 spotlight 不再拦截）
        joyride_portal = page.locator('div#react-joyride-portal')
        if await joyride_portal.count() > 0:
            try:
                await page.evaluate("document.getElementById('react-joyride-portal')?.remove()")
                print("✅ 已移除 Joyride portal 遮罩")
                closed = True
            except Exception:
                pass

        # 方式3：移除 spotlight 元素
        spotlight = page.locator('div.react-joyride__spotlight')
        if await spotlight.count() > 0:
            try:
                await page.evaluate("document.querySelectorAll('.react-joyride__spotlight').forEach(e => e.remove())")
                print("✅ 已移除 Joyride spotlight")
                closed = True
            except Exception:
                pass

        if not closed:
            print("未检测到 Joyride 遮罩，继续执行")
        else:
            await asyncio.sleep(0.5)

    async def select_bgm(self, page: Page, bgm_name: str) -> bool:
        """为快手图文选择配乐。

        实测：编辑器里的入口文案是「添加音乐」，但页面上同时存在同名 <label>（表单标签，
        点击无效）与真正的可点击按钮（div._button）。因此点击时须排除 LABEL。
        真正的配乐面板是一个 .ant-drawer「选择音乐」抽屉，内含 placeholder="搜索音乐" 的
        搜索框与每首歌对应的「添加」按钮（div[class*='button-primary']）。
        未命中 / 异常均跳过，不中断发布。
        """
        try:
            # 1) 点击「添加音乐」按钮（排除 <label>，否则点到表单标签不生效）
            opened = await page.evaluate(
                """() => {
                    const els = Array.from(document.querySelectorAll('*')).filter(
                        el => (el.innerText || '').trim() === '添加音乐'
                            && el.offsetParent !== null
                            && el.tagName !== 'LABEL'
                    );
                    if (els.length) { els[0].click(); return true; }
                    return false;
                }"""
            )
            if not opened:
                kuaishou_logger.warning(_msg("🎵", "未找到「添加音乐」按钮，跳过 BGM 设置"))
                return False

            # 2) 等待「选择音乐」抽屉与搜索框出现
            try:
                await page.locator(".ant-drawer-open input[placeholder='搜索音乐']").wait_for(timeout=8000)
            except Exception:
                kuaishou_logger.warning(_msg("🎵", "未打开「选择音乐」抽屉，跳过 BGM 设置"))
                return False

            # 3) 在抽屉内搜索
            search = page.locator(".ant-drawer-open input[placeholder='搜索音乐']")
            await search.click()
            await search.fill(bgm_name)
            await page.keyboard.press("Enter")
            await asyncio.sleep(3)

            # 4) 点击第一首结果的「添加」按钮（button-primary）
            add = page.locator(".ant-drawer-open div[class*='button-primary']").first
            if not (await add.count()):
                kuaishou_logger.warning(_msg("🎵", f"未找到「{bgm_name}」的添加按钮，跳过 BGM"))
                return False
            await add.click(timeout=6000, force=True)
            await asyncio.sleep(2)

            # 5) 校验：抽屉自动关闭，且「作品未添加音乐」消失
            attached = await page.evaluate(
                "() => !document.body.innerText.includes('作品未添加音乐')"
            )
            if attached:
                kuaishou_logger.info(_msg("🥳", f"BGM「{bgm_name}」已添加"))
                return True
            kuaishou_logger.warning(_msg("🎵", f"BGM「{bgm_name}」似乎未成功添加，请预览中确认"))
            return False
        except Exception as exc:
            kuaishou_logger.warning(_msg("🎵", f"添加快手 BGM 时出错，跳过该步骤继续发布：{exc}"))
            return False

    async def set_note_cover(self, page: Page, cover_path: str) -> None:
        """快手图文自定义封面：打开封面编辑器 → 切到「上传封面」→ set_input_files 上传 → 完成。

        实测：封面设置入口是「编辑封面」（并非「预览封面」预览页签）；点击后弹出 ant-modal，
        内含「封面截取 / 上传封面」两个页签。选「上传封面」后弹层内出现**真实的 <input type=file>**，
        和视频封面上传机制一致，直接 `set_input_files()` 即可。
        上传后裁剪区加载出图片，再点弹层内可见的「完成」按钮应用封面。

        ⚠️ 成功判定以「弹层关闭后，笔记主界面出现『已自定义封面』」为准，避免弹层内占位文本误报。
        未命中入口 / 异常均跳过，不中断发布。
        """
        if not cover_path:
            return
        try:
            # 已是自定义封面则跳过（幂等，重跑不重复弹层）
            if await page.evaluate("() => document.body.innerText.includes('已自定义封面')"):
                kuaishou_logger.info(_msg("🖼️", "已是自定义封面，跳过封面设置"))
                return

            # 1) 打开封面编辑器
            entry = page.get_by_text("编辑封面", exact=True).first
            if not (await entry.count() and await entry.is_visible()):
                kuaishou_logger.warning(_msg("🖼️", "未找到「编辑封面」入口，跳过封面"))
                return
            await entry.click()
            modal = page.locator(".ant-modal").first
            await modal.wait_for(state="visible", timeout=10000)

            async def try_upload() -> bool:
                # 切到「上传封面」页签
                tab = modal.get_by_text("上传封面", exact=True).first
                if await tab.count() and await tab.is_visible():
                    await tab.click()
                    await asyncio.sleep(2)
                # 直接对弹层内的 file input 传文件
                file_input = modal.locator("input[type=file]").first
                if not (await file_input.count()):
                    return False
                await file_input.wait_for(state="attached", timeout=10000)
                await file_input.set_input_files(cover_path)
                # 等待封面图加载到裁剪区
                await asyncio.sleep(6)
                # 点弹层内可见的「完成」按钮（图文封面的确认按钮文案为「完成」）
                for label in ("完成", "确认"):
                    btns = await modal.get_by_text(label, exact=True).all()
                    for d in btns:
                        try:
                            if await d.is_visible():
                                await d.click()
                                await asyncio.sleep(2.5)
                                return True
                        except Exception:
                            continue
                return False

            await try_upload()
            # 弹层关闭后，以主界面是否出现「已自定义封面」判定
            await asyncio.sleep(1)
            custom = await page.evaluate("() => document.body.innerText.includes('已自定义封面')")
            if not custom:
                # 重试一次：先关可能残留的弹层，再重开重传
                kuaishou_logger.warning(_msg("🖼️", "封面首次未生效，重试一次"))
                close = modal.locator("[class*='header-close']").first
                if await close.count():
                    await close.click()
                    await asyncio.sleep(1.5)
                await entry.click()
                await modal.wait_for(state="visible", timeout=10000)
                await try_upload()
                await asyncio.sleep(1)
                custom = await page.evaluate("() => document.body.innerText.includes('已自定义封面')")
            if custom:
                kuaishou_logger.info(_msg("🖼️", "快手图文自定义封面已设置"))
            else:
                kuaishou_logger.warning(_msg("🖼️", "自定义封面可能未生效，请预览中确认"))
        except Exception as exc:
            kuaishou_logger.warning(_msg("🖼️", f"设置快手图文封面异常（可忽略）: {exc}"))


class KSVideo(KSBaseUploader):
    def __init__(
        self,
        title,
        file_path,
        tags,
        publish_date: datetime | int,
        account_file,
        publish_strategy: str | None = None,
        debug: bool = DEBUG_MODE,
        headless: bool = LOCAL_CHROME_HEADLESS,
        thumbnail_path=None,
        desc: str | None = None,
        collection_name: str | None = None,
        cdp_url: str | None = None,
        no_publish: bool = False,
    ):
        super().__init__(
            publish_date=publish_date,
            account_file=account_file,
            publish_strategy=publish_strategy,
            debug=debug,
            headless=headless,
            cdp_url=cdp_url,
            no_publish=no_publish,
        )
        self.title = title
        self.file_path = file_path
        self.tags = tags or []
        self.thumbnail_path = thumbnail_path
        self.desc = desc or ""
        self.collection_name = collection_name

    async def apply_collection(self, page: Page) -> None:
        """在发布表单页选择"加入合集"下拉框（Ant Design Select，label 属性=合集名）。

        锚点用 label 文字"加入合集"精确定位紧邻的 ant-select 容器，避免误选页面上
        其它下拉框（服务类型/关联热点/作者声明/添加地点，同页面还有好几个 ant-select）。
        找不到匹配名字的合集选项时按 Escape 收起下拉，保持未选状态直接发布（界面允许留空，
        不阻断主发布流程）。
        """
        if not self.collection_name:
            return
        try:
            trigger = page.locator(
                'label:text-is("加入合集")'
            ).locator("xpath=following-sibling::div[contains(@class,'ant-select')]").first
            if await trigger.count() == 0:
                kuaishou_logger.warning(_msg("😵", "未找到\"加入合集\"下拉框，跳过归集"))
                return
            await trigger.locator(".ant-select-selector").click(timeout=8000)
            await page.wait_for_timeout(800)

            option = page.locator(f'div.ant-select-item-option[label="{self.collection_name}"]')
            if await option.count() == 0:
                kuaishou_logger.warning(
                    _msg("😵", f"合集下拉框未找到「{self.collection_name}」，跳过归集，保持未选状态")
                )
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(300)
                return

            await option.first.click(timeout=8000)
            await page.wait_for_timeout(500)
            kuaishou_logger.success(_msg("🥳", f"已选择合集：{self.collection_name}"))
        except Exception as exc:
            kuaishou_logger.warning(_msg("😵", f"选择合集失败，跳过归集继续发布: {exc}"))
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass

    async def validate_upload_args(self):
        await self.validate_base_args()
        if not self.title or not str(self.title).strip():
            raise ValueError("快手视频上传时，title 是必须的")
        self.file_path = str(self.validate_video_file(self.file_path))
        if self.thumbnail_path:
            self.thumbnail_path = str(self.validate_image_file(self.thumbnail_path))

    async def handle_upload_error(self, page: Page):
        kuaishou_logger.warning(_msg("😵", "视频上传摔了一跤，小人马上重新上传"))
        await page.locator('div.progress-div [class^="upload-btn-input"]').set_input_files(self.file_path)

    async def set_thumbnail(self, page: Page):
        if not self.thumbnail_path:
            return

        kuaishou_logger.info(_msg("🖼️", "小人准备设置封面"))

        cover_label = page.locator("span").filter(has_text="封面设置")
        await cover_label.wait_for(state="visible", timeout=30000)
        await cover_label.locator("xpath=../following-sibling::div[1]").locator('div').nth(0).click()

        modal = page.locator('div[role="document"].ant-modal')
        await modal.wait_for(state="visible", timeout=30000)

        upload_cover_tab = modal.get_by_text("上传封面", exact=True)
        await upload_cover_tab.wait_for(state="visible", timeout=10000)
        await upload_cover_tab.click()

        file_input = modal.locator('input[type="file"]')
        await file_input.wait_for(state="attached", timeout=30000)
        await file_input.set_input_files(self.thumbnail_path)
        await asyncio.sleep(1)

        confirm_button = modal.get_by_role("button", name="确认", exact=True)
        await confirm_button.wait_for(state="visible", timeout=10000)
        await confirm_button.click()

        await modal.wait_for(state="hidden", timeout=30000)
        kuaishou_logger.success(_msg("🥳", "封面已经设置完成"))

    async def upload(self, playwright: Playwright) -> None:
        kuaishou_logger.info(_msg("🧍", "小人先检查 cookie、视频文件、封面和发布时间"))
        await self.validate_upload_args()
        kuaishou_logger.info(_msg("🥳", "上传前检查通过"))

        if self.cdp_url:
            # CDP 直连用户真实 Chrome：由用户自行以 --remote-debugging-port 启动，
            # 我们 connect_over_cdp 接管，绝不另起浏览器，因此不会抢锁/误杀用户的 Chrome。
            # 关键：复用用户实时登录的 contexts[0]，而不是新建隔离 context——
            # 否则用户刚在 Chrome 里手动登录的快手会话不会带进上传 context，会卡在登录页。
            kuaishou_logger.info(_msg("🔗", f"通过 CDP 连接你的 Chrome: {self.cdp_url}"))
            browser = await playwright.chromium.connect_over_cdp(self.cdp_url)
            context = browser.contexts[0] if browser.contexts else await browser.new_context(
                storage_state=self.account_file,
                permissions=["geolocation"],
            )
            should_close_browser = False
        elif self.local_executable_path:
            browser = await playwright.chromium.launch(
                headless=self.headless,
                executable_path=self.local_executable_path,
            )
            context = await browser.new_context(storage_state=self.account_file)
            should_close_browser = True
        else:
            browser = await playwright.chromium.launch(
                headless=self.headless,
                channel="chromium",
            )
            context = await browser.new_context(storage_state=self.account_file)
            should_close_browser = True
        context = await set_init_script(context)

        upload_success = False
        try:
            page = await context.new_page()
            await page.goto(KUAISHOU_UPLOAD_URL)
            kuaishou_logger.info(_msg("🏃", f"小人开始搬运视频: {self.title}.mp4"))
            kuaishou_logger.info(_msg("🧭", "小人正在赶往快手上传主页"))
            await page.wait_for_url(KUAISHOU_UPLOAD_URL_PATTERN)

            upload_button = page.locator("button[class^='_upload-btn']")
            await upload_button.wait_for(state="visible", timeout=10000)

            async with page.expect_file_chooser() as fc_info:
                await upload_button.click()
            file_chooser = await fc_info.value
            await file_chooser.set_files(self.file_path)

            await asyncio.sleep(2)

            know_button = page.locator('button[type="button"] span:text("我知道了")').first
            try:
                if await know_button.count() and await know_button.is_visible():
                    await know_button.click()
            except Exception:
                pass

            await self.close_guide_overlay(page)

            kuaishou_logger.info(_msg("✍️", "小人开始填描述和话题"))
            # 再次检查并关闭 Joyride（可能在文件上传后才弹出）
            await self.close_guide_overlay(page)
            await _focus_desc_editor(page)
            await page.keyboard.press("Backspace")
            await page.keyboard.press("Control+KeyA")
            await page.keyboard.press("Delete")
            await page.keyboard.type(self.desc or self.title)
            await page.keyboard.press("Enter")

            for index, tag in enumerate(self.tags[:3], start=1):
                kuaishou_logger.info(_msg("🏷️", f"小人正在添加第 {index} 个话题: #{tag}"))
                await page.keyboard.type(f"#{tag} ")
                await asyncio.sleep(2)

            loop = asyncio.get_running_loop()
            upload_deadline = loop.time() + KUAISHOU_UPLOAD_TIMEOUT_SECONDS
            retry_count = 0
            while loop.time() < upload_deadline:
                try:
                    number = await page.locator("text=上传中").count()
                    if number == 0:
                        kuaishou_logger.success(_msg("🥳", "视频已经传完啦"))
                        break

                    if retry_count % 5 == 0:
                        kuaishou_logger.info(_msg("🏃", "小人正在努力上传视频"))

                    if await page.locator("text=上传失败").count():
                        await self.handle_upload_error(page)

                    await asyncio.sleep(2)
                except Exception as exc:
                    kuaishou_logger.warning(_msg("😵", f"检查上传状态时出错，小人继续重试: {exc}"))
                    await asyncio.sleep(2)
                retry_count += 1
            else:
                raise TimeoutError(
                    f"等待快手视频上传完成超时（>{KUAISHOU_UPLOAD_TIMEOUT_SECONDS}秒），已停止发布"
                )

            await self.set_thumbnail(page)

            await self.apply_collection(page)

            if self.publish_strategy == KUAISHOU_PUBLISH_STRATEGY_SCHEDULED and self.publish_date != 0:
                await self.set_schedule_time(page, self.publish_date)

            # ── 预览模式：所有准备（视频/描述/标签/封面/预约）已完成，
            #    仅跳过「发布」点击，截图 + 回读预约时间供人工核对 ──
            if self.no_publish:
                kuaishou_logger.info(_msg("🛑", "预览模式：已跳过「发布」点击，表单/封面/预约时间均已就绪，供人工核对"))
                try:
                    await page.evaluate("window.scrollTo(0, 0)")
                    await asyncio.sleep(1)
                    await page.screenshot(path=os.path.join(BASE_DIR, "progress_preview.png"))
                    await page.screenshot(path=os.path.join(BASE_DIR, "progress_preview_top.png"))
                except Exception:
                    pass
                sched_str = ""
                if self.publish_strategy == KUAISHOU_PUBLISH_STRATEGY_SCHEDULED and self.publish_date != 0:
                    sched_str = self.publish_date.strftime("%Y-%m-%d %H:%M")
                    try:
                        val = await page.locator('input[placeholder="选择日期时间"]').input_value(timeout=3000)
                        kuaishou_logger.info(_msg("🕒", f"预览核对：页面预约输入框值 = {val!r}"))
                    except Exception:
                        pass
                kuaishou_logger.info(_msg("🕒", f"预览核对：发布策略={self.publish_strategy}, 预约时间={sched_str or '立即发布'}"))
                kuaishou_logger.info(_msg("🛑", "预览结束，未执行发布（progress_preview.png 已保存）"))
                upload_success = True
                return

            last_publish_error = None
            for attempt in range(1, KUAISHOU_PUBLISH_ATTEMPTS + 1):

                try:
                    confirmed = await _click_visible_publish_confirm(page)
                    if not confirmed:
                        publish_button = page.get_by_text("发布", exact=True)
                        if await publish_button.count() == 0:
                            raise RuntimeError("未找到快手发布按钮")
                        await publish_button.click()

                    await asyncio.sleep(1)
                    await _click_visible_publish_confirm(page)

                    await page.wait_for_url(KUAISHOU_MANAGE_URL_PATTERN, timeout=5000)
                    kuaishou_logger.success(_msg("🥳", "视频发布成功，小人开心收工"))
                    break
                except Exception as exc:
                    last_publish_error = exc
                    kuaishou_logger.info(_msg(
                        "🏃", f"小人正在冲刺发布视频（{attempt}/{KUAISHOU_PUBLISH_ATTEMPTS}）: {exc}"
                    ))
                    if self.debug:
                        await page.screenshot(full_page=True)
                    await asyncio.sleep(1)
            else:
                raise RuntimeError(
                    f"快手发布连续失败 {KUAISHOU_PUBLISH_ATTEMPTS} 次，已停止重试: {last_publish_error}"
                )

            upload_success = True
        finally:
            if upload_success:
                await context.storage_state(path=self.account_file)
                kuaishou_logger.success(_msg("🥳", "cookie 更新完毕"))
                await asyncio.sleep(2)
            if self.no_publish:
                # 预览模式：保持浏览器/页面打开，交给用户主动关闭（方便慢慢核对显示）。
                # 关键：必须等用户真正关闭页面后才 return，否则 async_playwright() 退出时
                # playwright.stop() 会关闭我们通过 connect_over_cdp 新建的 context，页面就被关掉了。
                kuaishou_logger.info("=" * 60)
                kuaishou_logger.info(_msg("🛑", "预览模式：表单/封面/预约已就绪，浏览器保持打开，请核对后手动关闭该 Chrome 标签页/窗口"))
                kuaishou_logger.info(_msg("🛑", "（关闭页面后脚本自动退出；在您关闭之前，页面不会被脚本关闭）"))
                kuaishou_logger.info("=" * 60)
                page_ref = locals().get("page")
                if page_ref is not None:
                    try:
                        await page_ref.wait_for_event("close", timeout=1800_000)  # 最多等 30 分钟
                        kuaishou_logger.info(_msg("🛑", "检测到页面已关闭，预览结束，脚本退出"))
                    except Exception:
                        kuaishou_logger.info(_msg("🛑", "预览等待超时（30 分钟），自动结束"))
                return
            if not self.cdp_url:
                await context.close()
            if should_close_browser:
                await browser.close()

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)


class KSNote(KSBaseUploader):
    def __init__(
        self,
        image_paths,
        note,
        tags,
        publish_date: datetime | int,
        account_file,
        title: str | None = None,
        publish_strategy: str | None = None,
        debug: bool = DEBUG_MODE,
        headless: bool = LOCAL_CHROME_HEADLESS,
        bgm: str = "",
        cdp_url: str | None = None,
        cover_path: str | None = None,
        no_publish: bool = False,
    ):
        super().__init__(
            publish_date=publish_date,
            account_file=account_file,
            publish_strategy=publish_strategy,
            debug=debug,
            headless=headless,
            cdp_url=cdp_url,
            no_publish=no_publish,
        )
        self.image_paths = image_paths
        self.note = note or ""
        self.title = title or (self.note[:20] if self.note else "")
        self.tags = tags or []
        self.bgm = bgm or ""
        self.cover_path = cover_path

    async def validate_upload_args(self):
        await self.validate_base_args()
        if not self.title or not str(self.title).strip():
            raise ValueError("快手图文上传时，title 是必须的")
        if not self.image_paths:
            raise ValueError("快手图文上传时，图片是必须的")

        if isinstance(self.image_paths, (str, Path)):
            self.image_paths = [self.image_paths]

        normalized_image_paths = []
        for image_path in self.image_paths:
            normalized_image_paths.append(str(self.validate_image_file(image_path)))
        self.image_paths = normalized_image_paths

        if self.cover_path:
            self.cover_path = str(self.validate_image_file(self.cover_path))

    async def upload_note_content(self, page: Page) -> None:
        kuaishou_logger.info(_msg("🏃", f"小人开始搬运图文，共 {len(self.image_paths)} 张图片"))
        kuaishou_logger.info(_msg("🔀", "小人正在切换到图文发布"))
        await page.locator('div[role="tablist"] div[role="tab"]:has-text("图文")').click()
        await page.wait_for_timeout(1000)

        # 处理草稿恢复弹窗：若存在「继续编辑 / 放弃」，优先点「放弃」以得到干净编辑器再重新上传，
        # 避免恢复旧草稿后又重复上传导致图片翻倍。
        for dlg_label in ("放弃", "继续编辑"):
            dlg = page.get_by_text(dlg_label, exact=True).first
            if await dlg.count() and await dlg.is_visible():
                kuaishou_logger.info(_msg("🗂️", f"检测到草稿恢复弹窗，点击「{dlg_label}」"))
                await dlg.click()
                await page.wait_for_timeout(1500)
                break

        kuaishou_logger.info(_msg("📤", "小人正在上传图片"))
        upload_button = page.locator("button[class^='_upload-btn']").filter(has_text="上传图片")
        await upload_button.wait_for(state="visible", timeout=10000)

        async with page.expect_file_chooser() as fc_info:
            await upload_button.click()
        file_chooser = await fc_info.value
        await file_chooser.set_files(self.image_paths)

        know_button = page.locator('button[type="button"] span:text("我知道了")').first
        try:
            if await know_button.count() and await know_button.is_visible():
                await know_button.click()
        except Exception:
            pass

        await self.close_guide_overlay(page)

        kuaishou_logger.info(_msg("✍️", "小人开始填写图文内容和话题"))
        await _focus_desc_editor(page)
        await page.keyboard.press("Backspace")
        await page.keyboard.press("Control+KeyA")
        await page.keyboard.press("Delete")
        await page.keyboard.type(self.note)
        await page.keyboard.press("Enter")

        for index, tag in enumerate(self.tags[:3], start=1):
            kuaishou_logger.info(_msg("🏷️", f"小人正在添加第 {index} 个话题: #{tag}"))
            await page.keyboard.type(f"#{tag} ")
            await asyncio.sleep(2)

        max_retries = 60
        retry_count = 0
        while retry_count < max_retries:
            try:
                number = await page.locator("text=上传中").count()
                if number == 0:
                    kuaishou_logger.success(_msg("🥳", "图文素材已经传完啦"))
                    break

                if retry_count % 5 == 0:
                    kuaishou_logger.info(_msg("🏃", "小人正在努力上传图文素材"))

                if await page.locator("text=上传失败").count():
                    kuaishou_logger.warning(_msg("😵", "图文素材上传摔了一跤，小人马上重新上传"))
                    await page.locator('div.progress-div [class^="upload-btn-input"]').set_input_files(self.image_paths)

                await asyncio.sleep(2)
            except Exception as exc:
                kuaishou_logger.warning(_msg("😵", f"检查图文上传状态时出错，小人继续重试: {exc}"))
                await asyncio.sleep(2)
            retry_count += 1

        if retry_count == max_retries:
            kuaishou_logger.warning(_msg("😵", "超过最大重试次数，图文上传可能未完成"))

        # 配乐（尽力而为，搜不到/异常均跳过不中断）
        if self.bgm:
            try:
                await self.select_bgm(page, self.bgm)
            except Exception as exc:
                kuaishou_logger.warning(_msg("🎵", f"配乐设置出错，跳过该步骤: {exc}"))

        # 图文独立封面（从已上传图片中选，尽力而为）
        try:
            await self.set_note_cover(page, self.cover_path)
        except Exception as exc:
            kuaishou_logger.warning(_msg("🖼️", f"封面设置出错，跳过该步骤: {exc}"))

        if self.publish_strategy == KUAISHOU_PUBLISH_STRATEGY_SCHEDULED and self.publish_date != 0:
            try:
                await self.set_schedule_time(page, self.publish_date)
            except Exception as exc:
                kuaishou_logger.warning(_msg("🕒", f"预约设置出错，跳过该步骤: {exc}"))

        # ── 预览模式：所有准备（图片/标题/标签/配乐/封面/预约）已完成，
        #    仅跳过「发布」点击，截图 + 回读预约时间供人工核对 ──
        if self.no_publish:
            kuaishou_logger.info(_msg("🛑", "预览模式：已跳过「发布」点击，表单/封面/预约时间均已就绪，供人工核对"))
            try:
                await page.screenshot(path=os.path.join(BASE_DIR, "progress_preview.png"))
            except Exception:
                pass
            sched_str = ""
            if self.publish_strategy == KUAISHOU_PUBLISH_STRATEGY_SCHEDULED and self.publish_date != 0:
                sched_str = self.publish_date.strftime("%Y-%m-%d %H:%M")
                try:
                    val = await page.locator('input[placeholder="选择日期时间"]').input_value(timeout=3000)
                    kuaishou_logger.info(_msg("🕒", f"预览核对：页面预约输入框值 = {val!r}"))
                except Exception:
                    pass
            kuaishou_logger.info(_msg("🕒", f"预览核对：发布策略={self.publish_strategy}, 预约时间={sched_str or '立即发布'}"))
            kuaishou_logger.info(_msg("🛑", "预览结束，未执行发布（progress_preview.png 已保存）"))
            return

        while True:
            try:
                publish_button = page.get_by_text("发布", exact=True)
                if await publish_button.count() > 0:
                    await publish_button.click()

                await asyncio.sleep(1)
                confirm_button = page.get_by_text("确认发布")
                if await confirm_button.count() > 0:
                    await confirm_button.click()

                await page.wait_for_url(KUAISHOU_MANAGE_URL_PATTERN, timeout=5000)
                kuaishou_logger.success(_msg("🥳", "图文发布成功，小人开心收工"))
                break
            except Exception as exc:
                kuaishou_logger.info(_msg("🏃", f"小人正在冲刺发布图文: {exc}"))
                if self.debug:
                    await page.screenshot(full_page=True)
                await asyncio.sleep(1)

    async def upload(self, playwright: Playwright) -> None:
        kuaishou_logger.info(_msg("🧍", "小人先检查 cookie、图片和发布时间"))
        await self.validate_upload_args()
        kuaishou_logger.info(_msg("🥳", "图文上传前检查通过"))

        if self.cdp_url:
            # CDP 直连用户真实 Chrome：由用户自行以 --remote-debugging-port 启动，
            # 我们 connect_over_cdp 接管，绝不另起浏览器，因此不会抢锁/误杀用户的 Chrome。
            # 关键：复用用户实时登录的 contexts[0]，而不是新建隔离 context——
            # 否则用户刚在 Chrome 里手动登录的快手会话不会带进上传 context，会卡在登录页。
            kuaishou_logger.info(_msg("🔗", f"通过 CDP 连接你的 Chrome: {self.cdp_url}"))
            browser = await playwright.chromium.connect_over_cdp(self.cdp_url)
            context = browser.contexts[0] if browser.contexts else await browser.new_context(
                storage_state=self.account_file,
                permissions=["geolocation"],
            )
            should_close_browser = False
        elif self.local_executable_path:
            browser = await playwright.chromium.launch(
                headless=self.headless,
                executable_path=self.local_executable_path,
            )
            context = await browser.new_context(storage_state=self.account_file)
            should_close_browser = True
        else:
            browser = await playwright.chromium.launch(
                headless=self.headless,
                channel="chromium",
            )
            context = await browser.new_context(storage_state=self.account_file)
            should_close_browser = True
        context = await set_init_script(context)

        upload_success = False
        try:
            page = await context.new_page()
            await page.goto(KUAISHOU_UPLOAD_URL)
            kuaishou_logger.info(_msg("🧭", "小人正在赶往快手图文发布页"))
            await page.wait_for_url(KUAISHOU_UPLOAD_URL_PATTERN)

            await self.upload_note_content(page)
            upload_success = True
        finally:
            if upload_success:
                await context.storage_state(path=self.account_file)
                kuaishou_logger.success(_msg("🥳", "cookie 更新完毕"))
                await asyncio.sleep(2)
            if self.no_publish:
                # 预览模式：保持浏览器/页面打开，交给用户主动关闭（方便慢慢核对显示）。
                # 关键：必须等用户真正关闭页面后才 return，否则 async_playwright() 退出时
                # playwright.stop() 会关闭我们通过 connect_over_cdp 新建的 context，页面就被关掉了。
                kuaishou_logger.info("=" * 60)
                kuaishou_logger.info(_msg("🛑", "预览模式：表单/封面/预约已就绪，浏览器保持打开，请核对后手动关闭该 Chrome 标签页/窗口"))
                kuaishou_logger.info(_msg("🛑", "（关闭页面后脚本自动退出；在您关闭之前，页面不会被脚本关闭）"))
                kuaishou_logger.info("=" * 60)
                page_ref = locals().get("page")
                if page_ref is not None:
                    try:
                        await page_ref.wait_for_event("close", timeout=1800_000)  # 最多等 30 分钟
                        kuaishou_logger.info(_msg("🛑", "检测到页面已关闭，预览结束，脚本退出"))
                    except Exception:
                        kuaishou_logger.info(_msg("🛑", "预览等待超时（30 分钟），自动结束"))
                return
            if not self.cdp_url:
                await context.close()
            if should_close_browser:
                await browser.close()

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
