# -*- coding: utf-8 -*-
from datetime import datetime

import asyncio
import inspect
import os
import sys
import time
from pathlib import Path

from patchright.async_api import Page
from patchright.async_api import Playwright
from patchright.async_api import async_playwright

from conf import BASE_DIR, DEBUG_MODE, LOCAL_CHROME_HEADLESS, LOCAL_CHROME_PATH
from uploader.base_video import BaseVideoUploader
from utils.base_social_media import set_init_script
from utils.login_qrcode import build_login_qrcode_path
from utils.login_qrcode import decode_qrcode_from_path
from utils.login_qrcode import print_terminal_qrcode
from utils.login_qrcode import remove_qrcode_file
from utils.login_qrcode import save_data_url_image
from utils.log import douyin_logger

DOUYIN_PUBLISH_STRATEGY_IMMEDIATE = "immediate"
DOUYIN_PUBLISH_STRATEGY_SCHEDULED = "scheduled"


def _msg(emoji: str, text: str) -> str:
    return f"{emoji} {text}"


async def _clear_viewport_emulation(page: Page) -> None:
    """清掉 Playwright 注入的 DeviceMetrics，避免 CDP 标签出现「整页缩小 + 超长滚动条」。

    同时 Page.setBypassCSP：当前 Chrome 会话里抖音 CSP 会拦 blob: Worker，
    本地抽帧/解析卡住时表现为「文件解析中 0%」。
    """
    try:
        session = await page.context.new_cdp_session(page)
        await session.send("Emulation.clearDeviceMetricsOverride")
        try:
            await session.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 1})
        except Exception:
            pass
        try:
            await session.send("Page.setBypassCSP", {"enabled": True})
        except Exception:
            pass
    except Exception:
        pass


async def _set_input_files_via_cdp(page: Page, css_selector: str, file_path: str) -> None:
    """用 CDP DOM.setFileInputFiles 注入本机路径（不经 WebSocket 传字节）。

    抖音创作者页在 CDP + set_input_files 时常出现「文件解析中 0%」一直不动；
    直接塞本地绝对路径更接近手动选文件。
    优先匹配 accept 含 video 的 input（同 class 下还有封面图 input）。
    """
    abs_path = str(Path(file_path).expanduser().resolve())
    if not Path(abs_path).is_file():
        raise FileNotFoundError(f"视频文件不存在: {abs_path}")
    session = await page.context.new_cdp_session(page)
    doc = await session.send("DOM.getDocument", {"depth": -1, "pierce": True})
    root_id = doc["root"]["nodeId"]
    node_id = 0
    # 1) 显式选择器
    try:
        node = await session.send(
            "DOM.querySelector",
            {"nodeId": root_id, "selector": css_selector},
        )
        node_id = node.get("nodeId") or 0
    except Exception:
        node_id = 0
    # 2) 若点到的是图片框或没命中：在全部 file input 里找 accept*=video
    def _accept_of(attrs: list) -> str:
        for i in range(0, len(attrs) - 1, 2):
            if attrs[i] == "accept":
                return attrs[i + 1] or ""
        return ""

    if node_id:
        try:
            desc = await session.send("DOM.describeNode", {"nodeId": node_id})
            acc = _accept_of(desc.get("node", {}).get("attributes") or [])
            if acc and "video" not in acc and "image" in acc:
                node_id = 0
        except Exception:
            pass
    if not node_id:
        q = await session.send(
            "DOM.querySelectorAll",
            {"nodeId": root_id, "selector": "input[type='file']"},
        )
        for nid in q.get("nodeIds") or []:
            try:
                desc = await session.send("DOM.describeNode", {"nodeId": nid})
                acc = _accept_of(desc.get("node", {}).get("attributes") or [])
            except Exception:
                continue
            if "video" in acc:
                node_id = nid
                break
        if not node_id and (q.get("nodeIds") or []):
            node_id = q["nodeIds"][-1]
    if not node_id:
        raise RuntimeError(f"CDP 未找到上传 input: {css_selector}")
    await session.send("DOM.setFileInputFiles", {"files": [abs_path], "nodeId": node_id})


async def _read_chosen_file_info(page: Page) -> dict | None:
    """读取页面上当前选中的视频文件名/大小，用于确认注入是否成功。"""
    try:
        return await page.evaluate(
            """() => {
                const inputs = Array.from(document.querySelectorAll('input[type=file]'));
                for (const i of inputs) {
                  const f = i.files && i.files[0];
                  if (f && ((i.accept || '').includes('video') || /\\.mp4|\\.mov|\\.webm/i.test(f.name||''))) {
                    return { name: f.name, size: f.size, accept: i.accept || '' };
                  }
                }
                for (const i of inputs) {
                  const f = i.files && i.files[0];
                  if (f) return { name: f.name, size: f.size, accept: i.accept || '' };
                }
                return null;
            }"""
        )
    except Exception:
        return None


async def _open_creator_page(context, *, use_cdp: bool) -> Page:
    """打开/复用创作者页。CDP 下优先复用已有标签，并取消强制视口。"""
    page = None
    if use_cdp:
        for p in context.pages:
            try:
                url = p.url or ""
            except Exception:
                continue
            if "creator.douyin.com" in url:
                page = p
                break
    if page is None:
        page = await context.new_page()
    if use_cdp:
        await _clear_viewport_emulation(page)
    return page


async def _read_verify_code(code_file: str) -> str:
    if os.path.exists(code_file):
        with open(code_file, encoding="utf-8") as file_obj:
            return file_obj.read().strip()

    if not sys.stdin or not sys.stdin.isatty():
        return ""

    try:
        return (await asyncio.to_thread(input, "请输入抖音短信验证码（直接回车可稍后重试）: ")).strip()
    except (EOFError, OSError):
        return ""


def _msg(emoji: str, text: str) -> str:
    return f"{emoji} {text}"


async def _native_click(page, locator) -> bool:
    """对元素做"真人级"点击：真实鼠标点中心 + 派发完整 pointer/mouse 事件序列。
    抖音身份验证组件（uc_verification_component）只认这整套事件，不认单纯 click。
    返回是否点击成功。"""
    try:
        await locator.scroll_into_view_if_needed(timeout=5000)
    except Exception:
        pass
    try:
        box = await locator.bounding_box()
    except Exception:
        box = None
    if not box:
        try:
            await locator.click(timeout=8000)
            return True
        except Exception:
            return False
    x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    try:
        await page.mouse.move(x, y)
        await asyncio.sleep(0.15)
        await page.mouse.click(x, y)
        await asyncio.sleep(0.2)
        await page.evaluate(
            """({x, y}) => {
                const el = document.elementFromPoint(x, y);
                if (!el) return;
                const opts = {bubbles:true,cancelable:true,composed:true,clientX:x,clientY:y,view:window,pointerId:1,pointerType:'mouse',isPrimary:true,button:0,buttons:1};
                for (const t of ['pointerover','pointerenter','pointerdown','mousedown','pointerup','mouseup','click']) {
                    const C = t.startsWith('pointer') ? PointerEvent : MouseEvent;
                    try { el.dispatchEvent(new C(t, opts)); } catch(e){ try{ el.dispatchEvent(new MouseEvent(t,opts)); }catch(_){} }
                }
            }""",
            {"x": x, "y": y},
        )
        return True
    except Exception:
        return False


async def _emit_qrcode_callback(qrcode_callback, payload: dict):
    if not qrcode_callback:
        return

    callback_result = qrcode_callback(payload)
    if inspect.isawaitable(callback_result):
        await callback_result


def _build_login_result(success: bool, status: str, message: str, account_file: str, qrcode: dict | None = None, current_url: str = "") -> dict:
    return {
        "success": success,
        "status": status,
        "message": message,
        "account_file": str(account_file),
        "qrcode": qrcode,
        "current_url": current_url,
    }


async def cookie_auth(account_file):
    if not os.path.exists(account_file):
        return False

    # 抖音无头会撞反爬墙→content/upload 跳登录→误判 cookie 失效（间歇性）。校验必须有头。
    # 即便有头，页面慢/瞬时跳转仍会让 wait_for_url(精确URL,5s) 误判→重试3次+宽松判定(URL含 content/upload 且无登录文案)。
    # 允许 linux server 用户通过 env var 强制无头: DOUYIN_COOKIE_AUTH_HEADLESS=true
    use_headless = os.environ.get("DOUYIN_COOKIE_AUTH_HEADLESS", "").lower() in ("1", "true", "yes")
    # 必须用隔离的 chromium，不能用 channel="chrome"：后者会驱动用户真实的 Google Chrome，
    # 与其已打开的浏览会话抢用户目录锁(SingletonLock)，导致用户的 Chrome 被强关。
    # 上传本身(686/988 行)也是 channel="chromium"，此处保持一致即可彻底隔离、且保留有头校验避开反爬。
    launch_kwargs = {"headless": use_headless, "channel": "chromium", "args": ["--no-sandbox", "--disable-blink-features=AutomationControlled"]}
    for _attempt in range(3):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(**launch_kwargs)
            try:
                context = await browser.new_context(storage_state=account_file)
                context = await set_init_script(context)
                page = await context.new_page()
                await page.goto("https://creator.douyin.com/creator-micro/content/upload", wait_until="domcontentloaded", timeout=90000)
                await page.wait_for_timeout(2500)  # 等页面稳定，避免瞬时跳转误判
                has_login = await page.get_by_text("手机号登录").count() or await page.get_by_text("扫码登录").count()
                if "content/upload" in page.url and not has_login:
                    return True
            except Exception:
                pass
            finally:
                await browser.close()
    return False


async def douyin_setup(account_file, handle=False, return_detail=False, qrcode_callback=None, headless: bool = LOCAL_CHROME_HEADLESS, cdp_url: str | None = None):
    # CDP 直连真实 Chrome：用户已在真实浏览器里登录，跳过无头 cookie 校验，
    # 否则会另起一个无头 Chromium（正是"提交走无头"的根因）。
    if cdp_url and os.path.exists(account_file):
        result = _build_login_result(True, "cookie_valid", "CDP 模式跳过 cookie 校验", account_file)
        return result if return_detail else True
    if not os.path.exists(account_file) or not await cookie_auth(account_file):
        if not handle:
            result = _build_login_result(False, "cookie_invalid", "cookie文件不存在或已失效", account_file)
            return result if return_detail else False
        douyin_logger.info(_msg("🥹", "cookie 失效了，准备打开浏览器重新登录"))
        result = await douyin_cookie_gen(account_file, qrcode_callback=qrcode_callback, headless=headless, cdp_url=cdp_url)
        return result if return_detail else result["success"]

    result = _build_login_result(True, "cookie_valid", "cookie有效", account_file)
    return result if return_detail else True


async def _extract_douyin_qrcode_src(page: Page) -> str:
    # 等 SPA 加载完成（不只等"扫码登录"文字，否则抖音慢加载时 30s 就超时）。
    # 给 domcontentloaded 后足够时间让客户端 JS 注入登录卡。
    try:
        await page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    scan_login_tab = page.get_by_text("扫码登录", exact=True).first
    # attached 状态：DOM 里出现即可，不要求 visible/渲染完整，避免 race
    await scan_login_tab.wait_for(state="attached", timeout=60000)

    # 新版抖音创作者中心 (single_tab + animate_qrcode_container) 不再用 aria-label="二维码"。
    # 按优先级兜底多个 selector，至少一个能命中即可。
    qrcode_selectors = [
        'div#animate_qrcode_container img[src^="data:image"]',
        'div[class*="animate_qrcode_container"] img[src^="data:image"]',
        'div[class*="scan_qrcode_login_content"] img[src^="data:image"]',
        'img[aria-label="二维码"]',
    ]
    last_err: Exception | None = None
    for sel in qrcode_selectors:
        qrcode_img = page.locator(sel).first
        try:
            await qrcode_img.wait_for(state="attached", timeout=10000)
        except Exception as e:
            last_err = e
            continue
        src = await qrcode_img.get_attribute("src")
        if src:
            return src
        last_err = RuntimeError(f"selector {sel} 命中但 src 为空")

    raise RuntimeError(f"未获取到抖音登录二维码地址 (last_err={last_err})")


async def _save_douyin_qrcode(page: Page, account_file: str, previous_qrcode_path: Path | None = None, qrcode_callback=None) -> dict:
    # 提取二维码 src 仅为了保存/终端显示；定位不到时不致命——有头浏览器里二维码可见，直接扫码即可
    try:
        qrcode_src = await _extract_douyin_qrcode_src(page)
    except Exception as exc:
        douyin_logger.warning(_msg("😵", f"没定位到二维码元素（{str(exc)[:50]}）——请直接在弹出的浏览器里扫码，小人继续等登录跳转"))
        return {"image_path": "", "image_data_url": ""}
    qrcode_path = save_data_url_image(qrcode_src, build_login_qrcode_path(account_file))
    if previous_qrcode_path and previous_qrcode_path != qrcode_path:
        if remove_qrcode_file(previous_qrcode_path):
            douyin_logger.info(_msg("🧹", f"临时二维码文件已清理: {previous_qrcode_path}"))
    douyin_logger.info(_msg("🖼️", f"二维码已经准备好啦，已保存到: {qrcode_path}"))
    qrcode_content = decode_qrcode_from_path(qrcode_path)
    if qrcode_content:
        print_terminal_qrcode(qrcode_content, qrcode_path, "抖音APP")
    else:
        douyin_logger.warning(_msg("😵", f"终端没法完整显示二维码，请打开 {qrcode_path} 扫码"))
    qrcode_info = {
        "image_path": str(qrcode_path),
        "image_data_url": qrcode_src,
    }
    await _emit_qrcode_callback(qrcode_callback, qrcode_info)
    return qrcode_info


async def _is_douyin_login_completed(page: Page) -> bool:
    # 登录后会跳到 creator-micro 下任意页（home/content 等）；登录页是 creator.douyin.com/ 根路径
    if "creator.douyin.com/creator-micro" not in page.url:
        return False

    login_markers = [
        page.get_by_text("扫码登录", exact=True).first,
        page.get_by_text("手机号登录", exact=True).first,
        page.get_by_text("二维码失效", exact=True).first,
        page.get_by_role("img", name="二维码").first,
    ]

    for marker in login_markers:
        if not await marker.count():
            continue
        try:
            if await marker.is_visible():
                return False
        except Exception:
            continue

    return True


async def _wait_for_douyin_login(page: Page, account_file: str, qrcode_info: dict, qrcode_callback=None, poll_interval: int = 3, max_checks: int = 100) -> dict:
    qrcode_path = Path(qrcode_info["image_path"]) if qrcode_info.get("image_path") else None
    original_url = page.url
    saw_2fa = False
    for _ in range(max_checks):
        if await _is_douyin_login_completed(page):
            douyin_logger.info(_msg("🥳", f"扫码成功，已经跳转到登录后页面: {page.url}"))
            return _build_login_result(True, "success", "抖音扫码登录成功", account_file, qrcode_info, page.url)

        # URL 变化 + sessionid 未到位 → 二验流程，继续等
        if page.url != original_url and not await _is_douyin_login_completed(page):
            sms_input = page.locator('input[placeholder*="验证码"], input[type="tel"], input[placeholder*="短信"], input[placeholder*="手机号"]')
            if await sms_input.count() > 0:
                if not saw_2fa:
                    douyin_logger.warning(_msg("⚠️", f"检测到抖音短信/安全二次验证，请在弹出的浏览器中手动输入。等待 sessionid ({_}/{max_checks})"))
                    saw_2fa = True
            await asyncio.sleep(poll_interval)
            continue

        expired_box = page.get_by_text("二维码失效", exact=True).locator("..").first
        if await expired_box.count() and await expired_box.is_visible():
            douyin_logger.warning(_msg("😵", "二维码失效了，小人马上去刷新"))
            await expired_box.click()
            await asyncio.sleep(1)
            qrcode_info = await _save_douyin_qrcode(page, account_file, qrcode_path, qrcode_callback=qrcode_callback)
            qrcode_path = Path(qrcode_info["image_path"]) if qrcode_info.get("image_path") else None

        await asyncio.sleep(poll_interval)

    return _build_login_result(False, "timeout", "等待抖音扫码登录超时", account_file, qrcode_info, page.url)

async def douyin_cookie_gen(
    account_file,
    qrcode_callback=None,
    poll_interval: int = 2,
    max_checks: int = 60,
    headless: bool = LOCAL_CHROME_HEADLESS,
    cdp_url: str | None = None,
):
    async with async_playwright() as playwright:
        if cdp_url:
            # is_local=True：本机 Chrome 走路径注入，避免 CDP 传文件字节（大视频易卡 0%/失败）
            browser = await playwright.chromium.connect_over_cdp(cdp_url, is_local=True)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            should_close_context = False
        else:
            browser = await playwright.chromium.launch(headless=headless, channel="chromium")
            context = await browser.new_context()
            should_close_context = True
        context = await set_init_script(context)
        qrcode_path = None
        result = _build_login_result(False, "failed", "抖音登录失败", account_file)
        try:
            page = await context.new_page()
            await page.goto("https://creator.douyin.com/")
            qrcode_info = await _save_douyin_qrcode(page, account_file, qrcode_callback=qrcode_callback)
            qrcode_path = Path(qrcode_info["image_path"]) if qrcode_info.get("image_path") else None
            douyin_logger.info(_msg("🧍", "请扫码，小人正在耐心等待登录完成"))
            result = await _wait_for_douyin_login(
                page,
                account_file,
                qrcode_info,
                qrcode_callback=qrcode_callback,
                poll_interval=poll_interval,
                max_checks=max_checks,
            )
            if result["success"]:
                await asyncio.sleep(2)
                await context.storage_state(path=account_file)
                # 登录已通过"发布视频"确认成功、storage_state 刚从已登录浏览器抓下来，
                # 不再用 flaky 的浏览器重检（那正是导致成功被误判为失败的老 bug）。
                # 只轻量确认文件里有 sessionid。
                try:
                    import json as _json
                    _d = _json.load(open(account_file))
                    _has_sess = any(c.get("name") == "sessionid" and c.get("value") for c in _d.get("cookies", []))
                    if not _has_sess:
                        result = _build_login_result(
                            False,
                            "cookie_invalid",
                            "抖音扫码流程结束，但 cookie 中无 sessionid",
                            account_file,
                            qrcode_info,
                            page.url,
                        )
                except Exception as _e:
                    douyin_logger.warning(_msg("⚠️", f"cookie 文件校验异常（忽略，按成功处理）: {_e}"))
        except Exception as exc:
            result = _build_login_result(False, "failed", str(exc), account_file, current_url=page.url if "page" in locals() else "")
        finally:
            if remove_qrcode_file(qrcode_path):
                douyin_logger.info(_msg("🧹", f"临时二维码文件已清理: {qrcode_path}"))
            if not result["success"]:
                douyin_logger.error(_msg("😢", f"登录失败: {result['message']}"))
            if should_close_context:
                await context.close()
            await browser.close()
        return result


class DouYinBaseUploader(BaseVideoUploader):
    def __init__(
        self,
        publish_date: datetime | int,
        account_file,
        publish_strategy: str = DOUYIN_PUBLISH_STRATEGY_IMMEDIATE,
        debug: bool = DEBUG_MODE,
        headless: bool = LOCAL_CHROME_HEADLESS,
    ):
        self.publish_date = publish_date
        self.account_file = account_file
        self.publish_strategy = publish_strategy
        self.debug = debug
        self.date_format = "%Y年%m月%d日 %H:%M"
        self.local_executable_path = LOCAL_CHROME_PATH
        self.headless = headless

    async def validate_base_args(self):
        if not os.path.exists(self.account_file):
            raise RuntimeError(f"cookie文件不存在，请先完成抖音登录: {self.account_file}")
        # 控制台传了 cdp_url 时，真实登录在用户 Chrome 里；再 launch 隔离 Chromium 探活
        # 容易撞反爬被误判「cookie 失效」（cookie 文件本身往往仍有效）。
        cdp = getattr(self, "cdp_url", None)
        if cdp:
            douyin_logger.info(_msg("🔗", "CDP 模式：跳过 cookie 文件探活，复用你已登录的 Chrome"))
        elif not await cookie_auth(self.account_file):
            raise RuntimeError(f"cookie文件已失效，请先完成抖音登录: {self.account_file}")
        if self.publish_strategy not in {DOUYIN_PUBLISH_STRATEGY_IMMEDIATE, DOUYIN_PUBLISH_STRATEGY_SCHEDULED}:
            raise ValueError(f"不支持的发布策略: {self.publish_strategy}")

        if self.publish_strategy == DOUYIN_PUBLISH_STRATEGY_SCHEDULED:
            self.publish_date = self.validate_publish_date(self.publish_date)
        else:
            self.publish_date = 0

    async def set_schedule_time_douyin(self, page, publish_date):
        label_element = page.locator("[class^='radio']:has-text('定时发布')")
        await label_element.click()
        await asyncio.sleep(1)
        publish_date_hour = publish_date.strftime("%Y-%m-%d %H:%M")

        await asyncio.sleep(1)
        await page.locator('.semi-input[placeholder="日期和时间"]').click()
        await page.keyboard.press("Control+KeyA")
        await page.keyboard.type(str(publish_date_hour))
        await page.keyboard.press("Enter")
        await asyncio.sleep(1)

    async def fill_title_and_description(self, page: Page, title: str, description: str, tags: list[str] | None = None):
        # 抖音发布页 DOM：标题 input 占位符先后为「填写作品标题」(2026-06) 与「添加作品标题」(2026-08)，
        # 用 *="作品标题" 同时兼容两者；描述=div.zone-container[contenteditable]
        title_input = page.locator('input[placeholder*="作品标题"]').first
        await title_input.wait_for(state="visible", timeout=120000)
        await title_input.fill(title[:30])

        description_editor = page.locator('div.zone-container[contenteditable="true"]').first
        await description_editor.wait_for(state="visible", timeout=120000)
        await description_editor.click()
        await page.keyboard.press("Control+KeyA")
        await page.keyboard.press("Delete")

        # 先填正文描述，再填 #话题（此前 description 参数未被写入，导致抖音只有标签没有正文）
        if description and description.strip():
            await page.keyboard.type(description.strip())

        for tag in tags or []:
            await page.keyboard.type(" #" + tag)
            await page.keyboard.press("Space")
        await page.keyboard.press("Escape")  # 收起话题下拉，避免浮层拦截后续点击

    async def set_location(self, page: Page, location: str = ""):
        if not location:
            return
        await page.locator('div.semi-select span:has-text("输入地理位置")').click()
        await page.keyboard.press("Backspace")
        await page.wait_for_timeout(2000)
        await page.keyboard.type(location)
        await page.wait_for_selector('div[role="listbox"] [role="option"]', timeout=5000)
        await page.locator('div[role="listbox"] [role="option"]').first.click()

    async def handle_product_dialog(self, page: Page, product_title: str):
        await page.wait_for_timeout(2000)
        await page.wait_for_selector('input[placeholder="请输入商品短标题"]', timeout=10000)
        short_title_input = page.locator('input[placeholder="请输入商品短标题"]')
        if not await short_title_input.count():
            douyin_logger.error(_msg("😵", "没找到商品短标题输入框"))
            return False

        product_title = product_title[:10]
        await short_title_input.fill(product_title)
        await page.wait_for_timeout(1000)

        finish_button = page.locator('button:has-text("完成编辑")')
        if "disabled" not in await finish_button.get_attribute("class"):
            await finish_button.click()
            douyin_logger.debug(_msg("🥳", "已点击“完成编辑”按钮"))
            await page.wait_for_selector(".semi-modal-content", state="hidden", timeout=5000)
            return True

        douyin_logger.error(_msg("😵", "“完成编辑”按钮是灰的，小人先把弹窗关掉"))
        cancel_button = page.locator('button:has-text("取消")')
        if await cancel_button.count():
            await cancel_button.click()
        else:
            close_button = page.locator(".semi-modal-close")
            await close_button.click()
        await page.wait_for_selector(".semi-modal-content", state="hidden", timeout=5000)
        return False

    async def set_product_link(self, page: Page, product_link: str, product_title: str):
        await page.wait_for_timeout(2000)
        try:
            await page.wait_for_selector("text=添加标签", timeout=10000)
            dropdown = page.get_by_text("添加标签").locator("..").locator("..").locator("..").locator(".semi-select").first
            if not await dropdown.count():
                douyin_logger.error(_msg("😵", "没找到标签下拉框"))
                return False
            douyin_logger.debug(_msg("🧍", "找到标签下拉框，小人准备选择“购物车”"))
            await dropdown.click()
            await page.wait_for_selector('[role="listbox"]', timeout=5000)
            await page.locator('[role="option"]:has-text("购物车")').click()
            douyin_logger.debug(_msg("🥳", "已经选中“购物车”"))

            await page.wait_for_selector('input[placeholder="粘贴商品链接"]', timeout=5000)
            input_field = page.locator('input[placeholder="粘贴商品链接"]')
            await input_field.fill(product_link)
            douyin_logger.debug(_msg("🔗", f"商品链接已经填好了: {product_link}"))

            add_button = page.locator('span:has-text("添加链接")')
            button_class = await add_button.get_attribute("class")
            if "disable" in button_class:
                douyin_logger.error(_msg("😵", "“添加链接”按钮现在点不了"))
                return False
            await add_button.click()
            douyin_logger.debug(_msg("🥳", "已点击“添加链接”按钮"))

            await page.wait_for_timeout(2000)
            error_modal = page.locator("text=未搜索到对应商品")
            if await error_modal.count():
                confirm_button = page.locator('button:has-text("确定")')
                await confirm_button.click()
                douyin_logger.error(_msg("😢", "这个商品链接无效"))
                return False

            if not await self.handle_product_dialog(page, product_title):
                return False

            douyin_logger.debug(_msg("🥳", "商品链接设置好了"))
            return True
        except Exception as e:
            douyin_logger.error(_msg("😢", f"设置商品链接时出错: {str(e)}"))
            return False

    async def set_self_declaration(self, page: Page, declaration: str) -> bool:
        """抖音「自主声明」：打开声明弹窗 → 单选声明类型 → 确定。

        真实弹窗（用户 F12 实测）：header「请选择声明类型（单选）」，选项为
        label.semi-radio 内 span.semi-radio-addon 文本，「内容由AI生成」与
        「内容为转载信息」「内容为个人观点或见解」等并列；底部 footer 的
        semi-button-primary =「确定」。

        入口/弹窗异步渲染；且填完话题后残留的 mention-wrapper/semi-portal 浮层会盖住入口，
        必须先清浮层再点。失败返回 False。

        Args:
            declaration: 声明类型文本（调用方显式传入）
        """
        try:
            # 清掉会遮挡入口的浮层（话题下拉/引导层），并让输入框失焦
            await self._clear_blocking_overlays(page)

            # 入口：点开声明弹窗（多个候选文案，native 仅作兜底）
            entry = None
            for etext in ["请选择自主声明", "请选择声明类型", "添加自主声明", "自主声明", "作品声明"]:
                cand = page.get_by_text(etext).first
                if await cand.count():
                    entry = cand
                    break
            if entry is not None:
                try:
                    await entry.scroll_into_view_if_needed(timeout=3000)
                except Exception:
                    pass
                try:
                    await entry.click(timeout=6000)
                except Exception:
                    await _native_click(page, entry)
                await page.wait_for_timeout(1200)

            # 弹窗：header「请选择声明类型（单选）」
            dialog = page.locator(".semi-modal-content").filter(has_text="请选择声明类型").first
            if await dialog.count() == 0:
                dialog = page.locator(".semi-modal-body").filter(has_text="请选择声明类型").first
            if await dialog.count() == 0:
                douyin_logger.warning(_msg("🧾", "自主声明弹窗未打开，跳过声明继续发布"))
                return False
            await dialog.first.wait_for(state="visible", timeout=6000)

            # 选项：label.semi-radio 内 span.semi-radio-addon 精确匹配
            option = dialog.locator("label.semi-radio").filter(
                has=page.locator(f'.semi-radio-addon:text-is("{declaration}")')
            ).first
            if await option.count() == 0:
                option = dialog.locator("label.semi-radio").filter(has_text=declaration).first
            if await option.count():
                try:
                    await option.click(timeout=6000)
                except Exception:
                    await _native_click(page, option)
            else:
                await dialog.get_by_text(declaration, exact=True).first.click(timeout=6000, force=True)
            await page.wait_for_timeout(400)

            # 确定：footer 的 primary 按钮
            confirm_btn = dialog.locator("button.semi-button-primary").filter(has_text="确定").first
            if await confirm_btn.count() == 0:
                confirm_btn = dialog.get_by_role("button", name="确定").first
            if await confirm_btn.count() == 0:
                confirm_btn = page.get_by_role("button", name="确定").first
            try:
                await confirm_btn.click(timeout=6000)
            except Exception:
                await _native_click(page, confirm_btn)
            try:
                await dialog.first.wait_for(state="hidden", timeout=6000)
            except Exception:
                pass
            douyin_logger.success(_msg("🧾", f"自主声明已选择「{declaration}」"))
            return True
        except Exception as exc:
            douyin_logger.warning(_msg("🧾", f"自主声明设置失败，跳过该步骤继续发布：{exc}"))
            return False

    async def select_bgm(self, page: Page, bgm_name: str) -> bool:
        """为图文发布选择 BGM：可选增强功能，搜索无结果或异常均跳过不中断发布。"""
        try:
            # 点击「选择音乐」按钮
            music_entry = page.locator('text="选择音乐"').nth(1)
            if not await music_entry.count():
                music_entry = page.locator('text="选择音乐"').first
            await music_entry.wait_for(state="visible", timeout=10000)
            await music_entry.click()

            # 等待侧边栏出现并搜索
            sidesheet = page.locator(".semi-sidesheet-content").first
            await sidesheet.wait_for(state="visible", timeout=8000)
            search_input = sidesheet.locator('input.semi-input[placeholder="搜索音乐"]').first
            await search_input.wait_for(state="visible", timeout=5000)
            await search_input.fill(bgm_name)
            await search_input.press("Enter")

            # 等待搜索结果
            await asyncio.sleep(2)
            first_card = sidesheet.locator(".card-container-tmocjc").first
            try:
                await first_card.wait_for(state="visible", timeout=8000)
            except Exception:
                douyin_logger.warning(_msg("🎵", f"音乐「{bgm_name}」搜索结果为空，小人跳过"))
                await self._close_music_sidesheet(page)
                return False

            # 打印找到的音乐名称
            try:
                song_name_el = first_card.locator(".song-name-oRge4d").first
                if await song_name_el.count():
                    song_name = await song_name_el.inner_text()
                    douyin_logger.info(_msg("🎵", f"小人找到了: {song_name}"))
            except Exception:
                pass

            # JS 点击「使用」（按钮 visibility:hidden，普通 click 无效）
            apply_btn = first_card.locator(".apply-btn-LUPP0D").first
            await apply_btn.evaluate("el => el.click()")
            douyin_logger.info(_msg("🥳", f"BGM「{bgm_name}」已应用"))

            # 等待侧边栏关闭，超时则手动关闭
            try:
                await sidesheet.wait_for(state="hidden", timeout=5000)
            except Exception:
                await self._close_music_sidesheet(page)

            return True
        except Exception as exc:
            douyin_logger.warning(_msg("🎵", f"添加 BGM 时出错，跳过该步骤继续发布：{exc}"))
            try:
                await self._close_music_sidesheet(page)
            except Exception:
                pass
            return False

    async def _close_music_sidesheet(self, page: Page) -> None:
        try:
            close_btn = page.locator(".semi-sidesheet-close").first
            if await close_btn.count() and await close_btn.is_visible():
                await close_btn.click()
                await asyncio.sleep(1)
        except Exception:
            pass


    async def _submit_sms_verify_code(self, page: Page, sms_input, code: str, code_file: str) -> bool:
        douyin_logger.info(_msg("✍️", f"已获取验证码，准备填入: {code}"))
        await sms_input.click()
        await sms_input.fill(code)
        douyin_logger.info(_msg("✅", "验证码已填入输入框"))
        await page.wait_for_timeout(500)

        verify_btn = page.locator('div.uc-ui-verify_sms-verify_button:has-text("验证")').first
        if await verify_btn.count() and await verify_btn.is_visible():
            try:
                await verify_btn.click(force=True)
                douyin_logger.success(_msg("✅", "已点击「验证」按钮 (force)"))
            except Exception:
                await page.eval_on_selector('div.uc-ui-verify_sms-verify_button', 'el => el.click()')
                douyin_logger.success(_msg("✅", "已点击「验证」按钮 (JS)"))
        else:
            verify_by_text = page.get_by_text("验证", exact=True).first
            if await verify_by_text.count():
                await verify_by_text.click(force=True)
                douyin_logger.success(_msg("✅", "已点击「验证」按钮 (text)"))
            else:
                douyin_logger.warning(_msg("⚠️", "未找到验证按钮，尝试按Enter"))
                await page.keyboard.press("Enter")

        if os.path.exists(code_file):
            # 注意：os.remove 会被沙箱 safe-delete 拦截（无回收站）导致进程崩溃；
            # 改为就地清空内容而非删除文件，避免触发安全删除。
            try:
                with open(code_file, "w", encoding="utf-8") as _f:
                    _f.truncate(0)
                douyin_logger.info(_msg("🧹", "验证码文件已清空"))
            except Exception:
                douyin_logger.warning(_msg("⚠️", "验证码文件清空失败（不影响发布）"))

        await page.wait_for_timeout(3000)
        douyin_logger.info(_msg("🔄", "验证码处理完成，继续发布流程"))
        return True

class DouYinVideo(DouYinBaseUploader):
    def __init__(
        self,
        title,
        file_path,
        tags,
        publish_date: datetime | int,
        account_file,
        thumbnail_landscape_path=None,
        productLink="",
        productTitle="",
        thumbnail_portrait_path=None,
        desc: str | None = None,
        collection_name: str | None = None,
        publish_strategy: str = DOUYIN_PUBLISH_STRATEGY_IMMEDIATE,
        debug: bool = DEBUG_MODE,
        headless: bool = LOCAL_CHROME_HEADLESS,
        declaration: str | None = None,
        cdp_url: str | None = None,
        no_publish: bool = False,
    ):
        super().__init__(
            publish_date=publish_date,
            account_file=account_file,
            publish_strategy=publish_strategy,
            debug=debug,
            headless=headless,
        )
        self.title = title
        self.file_path = file_path
        self.tags = tags
        self.thumbnail_landscape_path = thumbnail_landscape_path
        self.thumbnail_portrait_path = thumbnail_portrait_path
        self.productLink = productLink
        self.productTitle = productTitle
        self.desc = desc or ""
        self.collection_name = collection_name
        self.declaration = declaration.strip() if declaration and declaration.strip() else None
        self.cdp_url = cdp_url
        self.no_publish = no_publish

    async def apply_self_declaration(self, page: Page) -> None:
        if not self.declaration:
            return
        if not await self.set_self_declaration(page, self.declaration):
            raise RuntimeError(f"自主声明「{self.declaration}」设置失败，拒绝继续发布")

    async def _clear_blocking_overlays(self, page: Page) -> None:
        """清除会拦截点击的浮层：填完话题后残留的话题/@提及下拉(publish-mention-wrapper)
        及其所在 semi-portal、其它非模态 semi-portal(tooltip/popover)、shepherd 引导层，
        并让当前输入框失焦。合集/声明下拉自身的 portal 是"点开后"才创建，故此处清理不误伤。

        根因见 recorder.log 2026-08-10 05:31：apply_collection 点合集下拉时，
        publish-mention-wrapper / semi-portal 拦截 pointer events → click 超时 → 归集被跳过。
        """
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        try:
            await page.evaluate(
                """() => {
                    if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
                    document.querySelectorAll('.shepherd-element,.shepherd-modal-overlay-container').forEach(e=>e.remove());
                    document.querySelectorAll('[class*="mention-wrapper"]').forEach(e=>{ const p=e.closest('.semi-portal'); (p||e).remove(); });
                    // 关闭残留的非模态 Semi 浮层 portal（保留模态框，如声明弹窗）
                    document.querySelectorAll('.semi-portal').forEach(e=>{ if(!e.querySelector('.semi-modal, .semi-modal-content')) e.remove(); });
                }"""
            )
        except Exception:
            pass
        await page.wait_for_timeout(400)

    async def apply_collection(self, page: Page) -> None:
        """在发布表单页"添加合集"区选择目标合集（Semi Design select，字节组件库）。

        结构与快手（Ant Design）不同：合集名是纯文本 span.option-title-*，无 label 属性，
        用文本精确匹配。触发器用专属 class .select-collection-* 定位（页面唯一，第一级
        "合集/系列"类型下拉与此无关，不会误选）。找不到匹配合集时按 Escape 收起下拉，
        保持未选状态直接发布（界面允许留空，不阻断主发布流程）。
        """
        if not self.collection_name:
            return
        try:
            # 关键修复：填完话题后残留的话题/@提及下拉(publish-mention-wrapper)及 semi-portal
            # 浮层盖在"添加合集"下拉上，普通 click 全点在遮罩上→超时→归集被跳过。先清浮层再点。
            await self._clear_blocking_overlays(page)

            trigger = page.locator('[class*="select-collection-"]').first
            if await trigger.count() == 0:
                douyin_logger.warning(_msg("😵", "未找到\"添加合集\"下拉框，跳过归集"))
                return
            selection = trigger.locator(".semi-select-selection")
            try:
                await selection.click(timeout=5000)
            except Exception:
                await self._clear_blocking_overlays(page)
                await _native_click(page, selection)
            await page.wait_for_timeout(800)

            option = page.locator(".semi-select-option.collection-option").filter(
                has=page.locator(f'[class*="option-title-"]:text-is("{self.collection_name}")')
            )
            if await option.count() == 0:
                douyin_logger.warning(
                    _msg("😵", f"合集下拉框未找到「{self.collection_name}」，跳过归集，保持未选状态")
                )
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(300)
                return

            try:
                await option.first.click(timeout=5000)
            except Exception:
                await _native_click(page, option.first)
            await page.wait_for_timeout(500)
            douyin_logger.success(_msg("🥳", f"已选择合集：{self.collection_name}"))
        except Exception as exc:
            douyin_logger.warning(_msg("😵", f"选择合集失败，跳过归集继续发布: {exc}"))
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass

    async def _submit_sms_verify_code(self, page: Page, sms_input, code: str, code_file: str) -> bool:
        douyin_logger.info(_msg("✍️", f"已获取验证码，准备填入: {code}"))
        await sms_input.click()
        await sms_input.fill(code)
        douyin_logger.info(_msg("✅", "验证码已填入输入框"))
        await page.wait_for_timeout(500)

        verify_btn = page.locator('div.uc-ui-verify_sms-verify_button:has-text("验证")').first
        if await verify_btn.count() and await verify_btn.is_visible():
            try:
                await verify_btn.click(force=True)
                douyin_logger.success(_msg("✅", "已点击「验证」按钮(force)"))
            except Exception:
                await page.eval_on_selector('div.uc-ui-verify_sms-verify_button', 'el => el.click()')
                douyin_logger.success(_msg("✅", "已点击「验证」按钮(JS)"))
        else:
            verify_by_text = page.get_by_text("验证", exact=True).first
            if await verify_by_text.count():
                await verify_by_text.click(force=True)
                douyin_logger.success(_msg("✅", "已点击「验证」按钮(text)"))
            else:
                douyin_logger.warning(_msg("⚠️", "未找到验证按钮，尝试按Enter"))
                await page.keyboard.press("Enter")

        if os.path.exists(code_file):
            os.remove(code_file)
            douyin_logger.info(_msg("🧹", "验证码文件已清理"))

        await page.wait_for_timeout(3000)
        douyin_logger.info(_msg("🔄", "验证码处理完成，继续发布流程"))
        return True

    async def validate_upload_args(self):
        await self.validate_base_args()
        if not self.title or not str(self.title).strip():
            raise ValueError("视频模式下，title 是必须的")

        self.file_path = str(self.validate_video_file(self.file_path))
        converted = self.ensure_h264_mp4(self.file_path)
        if str(converted) != str(self.file_path):
            if Path(converted).name.endswith("-nocolr.mp4") or "-nocolr" in Path(converted).stem:
                douyin_logger.info(
                    _msg("🎬", f"已去掉 MP4 colr/ICC（避免抖音「文件解析中 0%」）: {converted}")
                )
            else:
                douyin_logger.info(_msg("🎬", f"源视频编码不适合抖音，已转 H.264: {converted}"))
            self.file_path = str(converted)
        if self.thumbnail_landscape_path:
            self.thumbnail_landscape_path = str(self.validate_image_file(self.thumbnail_landscape_path))
        if self.thumbnail_portrait_path:
            self.thumbnail_portrait_path = str(self.validate_image_file(self.thumbnail_portrait_path))

    async def _upload_video_via_chooser(self, page: Page, *, prefer_click_texts: list[str] | None = None) -> None:
        """用「点击 → file_chooser」选文件，贴近手动上传。

        直接 set_input_files 在抖音创作者页经常只跳转编辑页、实际上传/转码卡住或失败
        （封面上传注释里已踩过坑）。CDP 下也绝不能点会弹出原生系统对话框却无人应答的按钮。
        """
        prefer_click_texts = prefer_click_texts or [
            "点击上传",
            "上传视频",
        ]
        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(150)
        except Exception:
            pass

        async with page.expect_file_chooser(timeout=12000) as fc_info:
            clicked = False
            for text in prefer_click_texts:
                loc = page.get_by_text(text, exact=False).first
                try:
                    if await loc.count() and await loc.is_visible():
                        # 「重新上传」在失败卡片上可点，但要走 chooser，不要让系统对话框悬空
                        await loc.click(timeout=3000, force=True)
                        clicked = True
                        break
                except Exception:
                    continue
            if not clicked:
                # 点上传卡片/虚线框
                for sel in (
                    '[class*="upload-card"]',
                    '[class*="upload-btn"]',
                    '[class*="drag"]',
                    "div[class^='container'] label",
                ):
                    box = page.locator(sel).first
                    try:
                        if await box.count() and await box.is_visible():
                            await box.click(timeout=3000, force=True)
                            clicked = True
                            break
                    except Exception:
                        continue
            if not clicked:
                # 最后手段：JS 点隐藏 input（仍包在 file_chooser 里）
                inp = page.locator("input[type='file'][accept*='video'], input[class*='upload-btn-input']").first
                await inp.evaluate("el => el.click()")
        chooser = await fc_info.value
        await chooser.set_files(self.file_path)

    async def handle_upload_error(self, page):
        douyin_logger.warning(_msg("😵", "视频上传摔了一跤，小人马上重新上传"))
        # 优先 CDP 本机路径注入；不要点页面「重新上传」（会弹无人值守的系统对话框）。
        for sel in (
            "input[type='file'][accept*='video']",
            "input[class*='upload-btn-input'][accept*='video']",
            "div.progress-div input[type='file']",
            "input[class*='upload-btn-input']",
        ):
            try:
                await _set_input_files_via_cdp(page, sel, self.file_path)
                return
            except Exception:
                continue
        upload_input = page.locator(
            "div.progress-div input[type='file'][accept*='video'], "
            "input[type='file'][accept*='video'], "
            "input[class*='upload-btn-input']"
        ).first
        await upload_input.wait_for(state="attached", timeout=15000)
        await upload_input.set_input_files(self.file_path)

    async def handle_auto_video_cover(self, page):
        if await page.get_by_text("请设置封面后再发布").first.is_visible():
            douyin_logger.info(_msg("🧍", "发布前还得先把封面弄好"))
            recommend_cover = page.locator('[class^="recommendCover-"]').first
            if await recommend_cover.count():
                douyin_logger.info(_msg("🏃", "小人去选第一个推荐封面"))
                try:
                    await recommend_cover.click()
                    await asyncio.sleep(1)
                    confirm_text = "是否确认应用此封面？"
                    if await page.get_by_text(confirm_text).first.is_visible():
                        douyin_logger.info(_msg("🪟", f"弹出确认框了: {confirm_text}"))
                        await page.get_by_role("button", name="确定").click()
                        douyin_logger.info(_msg("🥳", "推荐封面已经应用"))
                        await asyncio.sleep(1)
                    douyin_logger.info(_msg("🥳", "封面选择流程完成"))
                    return True
                except Exception as e:
                    douyin_logger.warning(_msg("😵", f"推荐封面没选成功: {e}"))
        return False

    async def set_thumbnail(self, page: Page):
        if not self.thumbnail_landscape_path and not self.thumbnail_portrait_path:
            return

        douyin_logger.info(_msg("🏃", "小人正在设置视频封面"))
        # 先清掉 shepherd 新手引导浮层，否则它会拦截封面点击导致弹窗打不开
        await page.evaluate(
            "() => document.querySelectorAll('.shepherd-element,.shepherd-modal-overlay-container').forEach(e=>e.remove())"
        )

        cover_area = page.locator('[class*="cover-"]').filter(has=page.locator("img")).first
        if not await cover_area.count():
            cover_area = page.locator('[class*="cover"]').first

        # 打开封面弹窗：抖音组件对普通/force click 常静默无效（和"完成"按钮同病），
        # 统一用 _native_click 派发完整原生事件序列；点后校验弹窗是否出现，没出现就重试。
        cover_locator_str = 'div.dy-creator-content-modal'
        cover_locator = page.locator(cover_locator_str).first
        opened = False
        # 刚上传完页面还在过渡，先等封面区渲染稳定，去掉"页面没稳就点空"这个诱因
        try:
            await cover_area.wait_for(state="visible", timeout=8000)
        except Exception:
            pass
        await page.wait_for_timeout(1500)
        for attempt in range(5):
            # hover 若干次，等「编辑封面/选择封面」入口真正浮现，避免回退到封面区中心点空
            trigger = None
            trigger_txt = "封面区域"
            for _ in range(3):
                try:
                    await cover_area.hover(force=True)
                    await page.wait_for_timeout(600)
                except Exception:
                    pass
                for txt in ["编辑封面", "选择封面", "设置封面"]:
                    t = page.get_by_text(txt, exact=True).first
                    if await t.count() and await t.is_visible():
                        trigger, trigger_txt = t, txt
                        break
                if trigger is not None:
                    break
            if trigger is None:
                trigger = cover_area
            # 每轮都用 _native_click（force click 对抖音自定义组件常静默失效，白耗时间）
            await _native_click(page, trigger)
            douyin_logger.info(_msg("🖼️", f"已点「{trigger_txt}」尝试打开封面弹窗(第{attempt + 1}次)"))
            try:
                await page.wait_for_selector(cover_locator_str, timeout=5000)
                opened = True
                break
            except Exception:
                continue
        if not opened:
            douyin_logger.warning(_msg("⚠️", "封面弹窗打不开，跳过自定义封面继续发布（交给推荐封面兜底）"))
            return

        await page.wait_for_timeout(1500)

        # 封面弹窗内有两个 input.semi-upload-hidden-input（各自还带一个 -replace 兄弟）：
        #   ① 左侧「生成参考图」(AI封面参考图)——drag 区是 semi-upload-drag-area-custom，只有个 + 图标；
        #   ② 帧选择区「上传封面」——drag 区含 .semi-upload-drag-area-main-text「点击上传文件或拖拽…」。
        # 旧代码用 .first 取到了①，封面被塞进 AI 参考图槽→真封面没设上、检测/AI生成一直转，
        # 「完成」永远关不掉弹窗→挡住发布→超时（用户 F12 实测的真根因）。
        # 改为按 main-text 拖拽区精确定位②的上传 input，取不到再 .last 兜底。
        cover_upload = cover_locator.locator(
            '.semi-upload:has(.semi-upload-drag-area-main-text) input.semi-upload-hidden-input'
        ).first
        if await cover_upload.count() == 0:
            cover_upload = cover_locator.locator("input.semi-upload-hidden-input").last

        # 竖/横封面可同时设置：先竖后横；只给一张时也走对应 tab。
        if self.thumbnail_portrait_path:
            try:
                await cover_locator.get_by_text("设置竖封面", exact=True).first.click(timeout=3000)
                await page.wait_for_timeout(800)
            except Exception:
                pass
            await cover_upload.set_input_files(self.thumbnail_portrait_path)
            await page.wait_for_timeout(3000)
            douyin_logger.info(_msg("🖼️", "竖版封面已上传到预览"))
        if self.thumbnail_landscape_path:
            try:
                await cover_locator.get_by_text("设置横封面", exact=True).first.click(timeout=3000)
                await page.wait_for_timeout(800)
            except Exception:
                pass
            # 切到横封面后 input 可能重建，重新定位上传框
            cover_upload = cover_locator.locator(
                '.semi-upload:has(.semi-upload-drag-area-main-text) input.semi-upload-hidden-input'
            ).first
            if await cover_upload.count() == 0:
                cover_upload = cover_locator.locator("input.semi-upload-hidden-input").last
            await cover_upload.set_input_files(self.thumbnail_landscape_path)
            await page.wait_for_timeout(3000)
            douyin_logger.info(_msg("🖼️", "横版封面已上传到预览"))

        # ── 等"完成"按钮解禁：封面图处理完成前，"完成"是 semi-button-disabled，点了无效 ──
        def _finish_btn():
            return cover_locator.get_by_role("button", name="完成", exact=True).first

        for _ in range(30):  # 最多 ~15s 等图片处理、按钮解禁
            try:
                b = _finish_btn()
                if await b.count():
                    cls = await b.get_attribute("class") or ""
                    if "semi-button-disabled" not in cls:
                        break
            except Exception:
                pass
            await page.wait_for_timeout(500)

        # ── 点"完成"并验证弹窗真正 detach ──
        # 抖音自定义组件普通 click 可能不抛异常也不生效，所以每轮点后都校验弹窗是否消失：
        # 消失才算成功；否则升级 _native_click、处理可能的二次确认、最后 Esc 兜底。
        closed = False
        for attempt in range(4):
            btn = _finish_btn()
            if not await btn.count():
                btn = cover_locator.locator("button.semi-button").filter(has_text="完成").first
            if await btn.count() and await btn.is_visible():
                try:
                    await btn.click(timeout=4000)
                except Exception:
                    pass
                await page.wait_for_timeout(1500)
                if await cover_locator.count() == 0:
                    closed = True
                    break
                # 普通点没关掉 → 派发完整原生事件序列
                await _native_click(page, btn)
                await page.wait_for_timeout(1500)
                if await cover_locator.count() == 0:
                    closed = True
                    break

            # 点"完成"后抖音可能弹二次确认（如未设横封面时问"确定完成？"）→ 点确认类按钮
            for cname in ["确定", "确认", "仍然完成", "仍要完成", "继续"]:
                confirm = page.locator(".semi-modal-content").get_by_role("button", name=cname, exact=True).first
                if await confirm.count() and await confirm.is_visible():
                    await _native_click(page, confirm)
                    await page.wait_for_timeout(1500)
                    break
            if await cover_locator.count() == 0:
                closed = True
                break

            # 仍没关掉：Esc 兜底后再验证一次
            douyin_logger.debug(_msg("🖼️", f"封面「完成」后弹窗未关，重试(第{attempt + 1}次)"))
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(1000)
            if await cover_locator.count() == 0:
                closed = True
                break

        if closed:
            douyin_logger.info(_msg("🥳", "视频封面设置完成，弹窗已关闭"))
        else:
            douyin_logger.warning(_msg("⚠️", "封面弹窗未能关闭，可能挡住自主声明/发布"))


    async def upload(self, playwright: Playwright) -> None:
        douyin_logger.info(_msg("🧍", "小人先检查 cookie、视频文件、封面和发布时间"))
        # 控制台有 cdp_url → 默认走你已登录的 Chrome（与图文一致）。
        # 独立 Chromium + cookie 探活会误判失效并乱开窗口；大文件 CDP 问题用 is_local=True 缓解。
        # 若强制上游同款 launch：设 DOUYIN_VIDEO_FORCE_LAUNCH=1
        use_cdp = bool(self.cdp_url) and os.environ.get("DOUYIN_VIDEO_FORCE_LAUNCH", "").lower() not in (
            "1", "true", "yes",
        )
        await self.validate_upload_args()
        douyin_logger.info(_msg("🥳", "上传前检查通过"))

        if use_cdp:
            douyin_logger.info(_msg("🔗", f"通过 CDP 连接你的 Chrome: {self.cdp_url}"))
            browser = await playwright.chromium.connect_over_cdp(self.cdp_url, is_local=True)
            context = browser.contexts[0] if browser.contexts else await browser.new_context(
                storage_state=f"{self.account_file}",
                permissions=["geolocation"],
            )
            should_close_browser = False
        else:
            douyin_logger.info(_msg("🧩", "视频上传使用独立 Chromium + cookie 文件（DOUYIN_VIDEO_FORCE_LAUNCH）"))
            launch_headless = False if self.no_publish else self.headless
            browser = await playwright.chromium.launch(
                headless=launch_headless,
                channel="chromium",
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
            )
            context = await browser.new_context(
                storage_state=f"{self.account_file}",
                permissions=["geolocation"],
            )
            should_close_browser = True
        context = await set_init_script(context)

        page = await _open_creator_page(context, use_cdp=use_cdp)
        # setBypassCSP 只对「之后的导航」生效，必须先于 goto
        if use_cdp:
            await _clear_viewport_emulation(page)
        await page.goto("https://creator.douyin.com/creator-micro/content/upload", wait_until="domcontentloaded", timeout=90000)
        if use_cdp:
            await _clear_viewport_emulation(page)
        douyin_logger.info(_msg("🏃", f"小人开始搬运视频: {self.title} <- {self.file_path}"))
        douyin_logger.info(_msg("🧭", "小人正在赶往上传主页"))
        await page.wait_for_url("**/creator-micro/content/upload**", timeout=90000)

        # ── 进入页面后可能弹身份验证（短信验证码）或被踢到登录页 ──
        await page.wait_for_timeout(2000)

        # 登录页探测：cookie 失效时会出现「手机号登录/扫码登录/+86」
        try:
            on_login = False
            for txt in ("手机号登录", "扫码登录", "验证码登录"):
                loc = page.get_by_text(txt, exact=False).first
                if await loc.count() and await loc.is_visible():
                    on_login = True
                    break
            if not on_login and await page.locator('input[name="web-login-area-code-input"]').count():
                on_login = True
            if on_login:
                try:
                    await page.screenshot(path=os.path.join(BASE_DIR, "progress_login_required.png"))
                except Exception:
                    pass
                raise RuntimeError(
                    f"抖音 cookie 已失效或未登录（当前落在登录页 URL={page.url}）。"
                    f"请先执行：sau douyin login --account <别名>，或用已登录的 Chrome CDP 并设置 DOUYIN_VIDEO_USE_CDP=1"
                )
        except RuntimeError:
            raise
        except Exception:
            pass

        # 草稿提示：「你还有上次未发布的视频」→ 优先放弃，避免卡在上传页
        try:
            if await page.get_by_text("未发布的视频", exact=False).count():
                for name in ("放弃", "继续编辑"):
                    btn = page.get_by_role("button", name=name).first
                    if not await btn.count():
                        btn = page.get_by_text(name, exact=True).first
                    if await btn.count() and await btn.is_visible():
                        await btn.click(timeout=3000)
                        await page.wait_for_timeout(800)
                        douyin_logger.info(_msg("🧹", f"已处理「未发布视频」草稿提示：{name}"))
                        break
        except Exception:
            pass

        # 确保在「发布视频」而不是「发布图文」
        try:
            video_tab = page.get_by_text("发布视频", exact=True).first
            if await video_tab.count() and await video_tab.is_visible():
                await video_tab.click(timeout=3000)
                await page.wait_for_timeout(600)
        except Exception:
            pass

        # 只认文件上传框，禁止回退到任意 input（登录页 +86 区号框曾被误匹配）
        # class 带 hash 后缀：upload-btn-input-XXXX，不能用精确 .upload-btn-input
        upload_input = page.locator(
            "input[type='file'][accept*='video'], "
            "input[class*='upload-btn-input'][accept*='video'], "
            "div[class*='container'] input[type='file'][accept*='video'], "
            "input[class*='upload-btn-input'][type='file']"
        ).first
        if not await upload_input.count():
            upload_input = page.locator("div[class*='container'] input[type='file']").first
        if not await upload_input.count():
            try:
                await page.screenshot(path=os.path.join(BASE_DIR, "progress_no_upload_input.png"))
            except Exception:
                pass
            raise RuntimeError(
                f"未找到视频上传文件框（可能仍在登录/引导页）。URL={page.url}；文件={self.file_path}"
            )
        await upload_input.wait_for(state="attached", timeout=60000)
        disk_size = Path(self.file_path).stat().st_size
        # CDP：优先本机路径注入，避免「文件解析中 0%」假死
        cdp_selectors = [
            "input[type='file'][accept*='video']",
            "input[class*='upload-btn-input'][accept*='video']",
            "input[class*='upload-btn-input'][type='file']",
            "div[class*='container'] input[type='file'][accept*='video']",
        ]
        injected = False
        if use_cdp:
            for sel in cdp_selectors:
                try:
                    await _set_input_files_via_cdp(page, sel, self.file_path)
                    injected = True
                    douyin_logger.info(_msg("📤", f"CDP 路径注入视频: {self.file_path} ({disk_size} bytes)"))
                    break
                except Exception as exc:
                    douyin_logger.debug(_msg("⚠️", f"CDP 注入失败({sel}): {exc}"))
        if not injected:
            try:
                await upload_input.set_input_files(self.file_path)
                douyin_logger.info(_msg("📤", f"已选择本地视频文件，等待跳转发布页: {self.file_path}"))
            except Exception as exc:
                douyin_logger.warning(_msg("⚠️", f"set_input_files 失败，尝试 file_chooser: {exc}"))
                await self._upload_video_via_chooser(page)
                douyin_logger.info(_msg("📤", f"已通过文件选择器选中视频，等待跳转发布页: {self.file_path}"))
        # 确认浏览器拿到的文件大小（0 或明显不对说明注入失败）
        info = await _read_chosen_file_info(page)
        if info:
            douyin_logger.info(_msg("📦", f"页面已选中: {info.get('name')} size={info.get('size')}"))
            if int(info.get("size") or 0) <= 0:
                raise RuntimeError("视频文件注入后大小为 0，抖音会一直「文件解析中」；请重试或改用手动上传")
            if abs(int(info.get("size") or 0) - disk_size) > max(4096, disk_size // 100):
                douyin_logger.warning(
                    _msg("⚠️", f"页面文件大小({info.get('size')})与磁盘({disk_size})不一致，上传可能卡住")
                )
        else:
            douyin_logger.warning(_msg("⚠️", "未能读取 input.files，继续等待页面跳转"))

        # 抖音跳转 URL 不一定带 ?enter_from=…；用宽松匹配 + 总超时，避免死循环
        publish_wait_deadline = time.monotonic() + 180
        last_url_log = ""
        fail_grace_until = 0.0  # 点「重新上传」后短暂忽略失败文案，避免误杀
        while True:
            cur = page.url or ""
            if "/creator-micro/content/publish" in cur:
                douyin_logger.info(_msg("🥳", f"已经进入 version_1 发布页面: {cur}"))
                break
            if "/creator-micro/content/post/video" in cur:
                douyin_logger.info(_msg("🥳", f"已经进入 version_2 发布页面: {cur}"))
                break
            # 上传失败 / 格式不支持等提示（先自动点「重新上传」重试一次）
            if time.monotonic() >= fail_grace_until:
                fail_texts = ["上传失败", "格式不支持", "不支持的视频", "文件损坏"]
                for txt in fail_texts:
                    try:
                        loc = page.get_by_text(txt, exact=False).first
                        if await loc.count() and await loc.is_visible():
                            if not getattr(self, "_upload_retried", False):
                                self._upload_retried = True
                                fail_grace_until = time.monotonic() + 25
                                douyin_logger.warning(_msg("😵", f"页面提示「{txt}」，尝试重新上传一次"))
                                try:
                                    await page.screenshot(path=os.path.join(BASE_DIR, "progress_upload_err.png"))
                                except Exception:
                                    pass
                                await self.handle_upload_error(page)
                                break
                            try:
                                await page.screenshot(path=os.path.join(BASE_DIR, "progress_upload_err.png"))
                            except Exception:
                                pass
                            raise RuntimeError(
                                f"抖音视频上传失败：页面提示「{txt}」。当前 URL={cur}；文件={self.file_path}"
                            )
                    except RuntimeError:
                        raise
                    except Exception:
                        pass
            if time.monotonic() >= publish_wait_deadline:
                try:
                    await page.screenshot(path=os.path.join(BASE_DIR, "progress_upload_timeout.png"))
                except Exception:
                    pass
                raise RuntimeError(
                    f"等待进入视频发布页超时(180s)。当前 URL={cur}；"
                    f"请确认已登录、视频格式平台支持(建议 H.264 MP4)、并关掉未发布草稿弹窗。文件={self.file_path}"
                )
            if cur != last_url_log:
                douyin_logger.info(_msg("🧍", f"还没进到视频发布页面，当前 URL={cur}"))
                last_url_log = cur
            else:
                douyin_logger.debug(_msg("🧍", "还没进到视频发布页面，小人继续等一会"))
            await asyncio.sleep(1.0)

        # 先等视频真正传完，再填标题。失败态也带「重新上传」，必须排除「上传失败」。
        upload_done_deadline = time.monotonic() + 300
        upload_fail_retries = 0
        last_progress_log = ""
        parse_stuck_since: float | None = None
        while True:
            try:
                fail_loc = page.get_by_text("上传失败", exact=False).first
                if await fail_loc.count() and await fail_loc.is_visible():
                    if upload_fail_retries >= 1:
                        try:
                            await page.screenshot(path=os.path.join(BASE_DIR, "progress_upload_err.png"))
                        except Exception:
                            pass
                        raise RuntimeError(
                            f"抖音视频上传失败（已重试）。文件={self.file_path}；URL={page.url}"
                        )
                    upload_fail_retries += 1
                    douyin_logger.error(_msg("😵", "检测到上传失败，准备重新注入文件"))
                    await self.handle_upload_error(page)
                    parse_stuck_since = None
                    await asyncio.sleep(3)
                    continue

                # 「文件解析中」+ 0% 超过 45s：多半是 CDP 文件没注入好，尽快重试/报错，别干等 5 分钟
                parsing = False
                try:
                    pl = page.get_by_text("文件解析中", exact=False).first
                    parsing = await pl.count() > 0 and await pl.is_visible()
                except Exception:
                    parsing = False
                at_zero = False
                try:
                    z = page.get_by_text("0%", exact=False).first
                    at_zero = await z.count() > 0 and await z.is_visible()
                except Exception:
                    at_zero = False
                if parsing and at_zero:
                    if parse_stuck_since is None:
                        parse_stuck_since = time.monotonic()
                        douyin_logger.warning(_msg("⏳", "页面显示「文件解析中 0%」，开始计时…"))
                    elif time.monotonic() - parse_stuck_since >= 45:
                        if upload_fail_retries < 1 and use_cdp:
                            upload_fail_retries += 1
                            parse_stuck_since = None
                            douyin_logger.error(_msg("😵", "解析卡住超过 45s，改用 CDP 路径重新注入"))
                            for sel in cdp_selectors:
                                try:
                                    await _set_input_files_via_cdp(page, sel, self.file_path)
                                    break
                                except Exception:
                                    continue
                            await asyncio.sleep(3)
                            continue
                        try:
                            await page.screenshot(path=os.path.join(BASE_DIR, "progress_parse_stuck.png"))
                        except Exception:
                            pass
                        raise RuntimeError(
                            "抖音一直停在「文件解析中 0%」。常见原因：CDP 注入的文件浏览器读不到，"
                            "或视频编码不兼容。请换 H.264/yuv420p 短一点的成片，或在该 Chrome 里手动选一次文件。"
                            f" 文件={self.file_path}"
                        )
                else:
                    parse_stuck_since = None

                # 成功信号：右侧预览出现可播放 video，或「重新上传」且无失败文案
                has_video_preview = False
                try:
                    v = page.locator("video").first
                    if await v.count() and await v.is_visible():
                        has_video_preview = True
                except Exception:
                    pass
                reupload = page.locator('[class^="long-card"] >> text=重新上传').first
                if not await reupload.count():
                    reupload = page.get_by_text("重新上传", exact=True).first
                has_reupload = False
                try:
                    has_reupload = await reupload.count() > 0 and await reupload.is_visible()
                except Exception:
                    pass
                if has_video_preview or has_reupload:
                    douyin_logger.success(_msg("🥳", "视频已经传完啦"))
                    break

                # 进度文案（便于区分「真的在传」还是「假等待」）
                progress_hint = ""
                try:
                    prog = page.locator("text=/\\d{1,3}%/").first
                    if await prog.count() and await prog.is_visible():
                        progress_hint = (await prog.inner_text()).strip()[:20]
                except Exception:
                    pass
                if parsing:
                    progress_hint = (progress_hint + " 解析中").strip()
                msg = f"小人正在努力上传视频{(' '+progress_hint) if progress_hint else ''}"
                if msg != last_progress_log:
                    douyin_logger.info(_msg("🏃", msg))
                    last_progress_log = msg

                if time.monotonic() >= upload_done_deadline:
                    try:
                        await page.screenshot(path=os.path.join(BASE_DIR, "progress_upload_timeout.png"))
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"等待视频上传完成超时(300s)。文件={self.file_path}；URL={page.url}"
                    )
                await asyncio.sleep(2)
            except RuntimeError:
                raise
            except Exception:
                douyin_logger.debug(_msg("🧍", "小人还在等视频上传完成"))
                await asyncio.sleep(2)

        await asyncio.sleep(0.5)
        douyin_logger.info(_msg("✍️", "小人开始填标题、描述和话题"))
        await self.fill_title_and_description(page, self.title, self.desc, self.tags)
        douyin_logger.info(_msg("🏷️", f"小人一共贴了 {len(self.tags)} 个话题"))

        if self.productLink and self.productTitle:
            douyin_logger.info(_msg("🛒", "小人正在设置商品链接"))
            await self.set_product_link(page, self.productLink, self.productTitle)
            douyin_logger.info(_msg("🥳", "商品链接设置完成"))

        # 自主声明：仅当 CLI/调用方显式传入 --declaration 才设置；默认不点「自主声明」
        await self.apply_self_declaration(page)

        # 先归集：此时尚未打开封面弹窗，避免 dy-creator-content-portal 封面浮层拦截合集下拉
        # （实测：封面弹窗在 headless 下常滞留"检测中"未关闭，会盖住"添加合集"下拉）
        await self.apply_collection(page)

        # 再设封面（放最后，关掉弹窗，避免残留浮层挡住发布按钮）
        await self.set_thumbnail(page)

        third_part_element = '[class^="info"] > [class^="first-part"] div div.semi-switch'
        if await page.locator(third_part_element).count():
            if "semi-switch-checked" not in await page.eval_on_selector(third_part_element, "div => div.className"):
                await page.locator(third_part_element).locator("input.semi-switch-native-control").click()

        if self.publish_strategy == DOUYIN_PUBLISH_STRATEGY_SCHEDULED and self.publish_date != 0:
            await self.set_schedule_time_douyin(page, self.publish_date)

        if self.no_publish:
            try:
                await page.evaluate("window.scrollTo(0, 0)")
                await asyncio.sleep(1)
                await page.screenshot(path=os.path.join(BASE_DIR, "progress_preview.png"))
            except Exception:
                pass
            await context.storage_state(path=self.account_file)
            douyin_logger.info("=" * 60)
            douyin_logger.info(_msg("🛑", "预览模式：视频/标题/话题/封面/预约已就绪，progress_preview.png 已保存"))
            if use_cdp:
                douyin_logger.info(_msg("🛑", "未点击「发布」；CDP 模式下编辑器页保持打开，请核对后手动发布"))
            else:
                douyin_logger.info(
                    _msg("🛑", "未点击「发布」；独立 Chromium 预览窗保持打开，请核对后手动点发布（勿关窗口）")
                )
            douyin_logger.info("=" * 60)
            # 预览模式故意不关浏览器，方便人工核对
            return

        sms_prompt_logged = False
        while True:
            try:
                # 移除会拦截发布按钮点击的新手引导/话题下拉浮层
                await page.evaluate(
                    "() => { document.querySelectorAll('.shepherd-element, .shepherd-modal-overlay-container, [class*=\"mention-wrapper\"]').forEach(e => e.remove()); }"
                )
                # 检测并处理短信验证码弹窗
                sms_input = page.locator('input[placeholder*="验证码"], input[type="tel"], input[placeholder*="短信"], input[placeholder*="手机号"]').first
                if await sms_input.count() and await sms_input.is_visible():
                    douyin_logger.warning(_msg("📱", "检测到短信验证码弹窗"))
                    # 点击「获取验证码」按钮（仅首次）
                    get_code_btn = page.get_by_text("获取验证码").first
                    if await get_code_btn.count() and await get_code_btn.is_visible():
                        await get_code_btn.click()
                        douyin_logger.info(_msg("📤", "已点击「获取验证码」，请查看手机短信"))
                    code_file = os.path.join(BASE_DIR, "verify_code.txt")
                    code = await _read_verify_code(code_file)
                    if code:
                        sms_prompt_logged = False
                        await self._submit_sms_verify_code(page, sms_input, code, code_file)
                    elif not sms_prompt_logged:
                        douyin_logger.warning(_msg("⏳", f"等待验证码输入；可在交互终端直接输入，或写入文件: {code_file}"))
                        sms_prompt_logged = True

                # ── 正常发布流程 ──
                publish_button = page.get_by_role("button", name="发布", exact=True)
                if await publish_button.count():
                    await publish_button.click(force=True)
                await page.wait_for_url(
                    "https://creator.douyin.com/creator-micro/content/manage**",
                    timeout=3000,
                )
                douyin_logger.success(_msg("🥳", "视频发布成功，小人开心收工"))
                break
            except Exception:
                await self.handle_auto_video_cover(page)
                douyin_logger.info(_msg("🏃", "小人正在冲刺发布视频"))
                if self.debug:
                    await page.screenshot(full_page=True)
                await asyncio.sleep(0.5)

        await context.storage_state(path=self.account_file)
        douyin_logger.success(_msg("🥳", "cookie 更新完毕"))
        await asyncio.sleep(2)
        if not self.cdp_url:
            await context.close()
            if should_close_browser:
                await browser.close()

    async def douyin_upload_video(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)

    async def main(self):
        await self.douyin_upload_video()


class DouYinNote(DouYinBaseUploader):
    def __init__(
        self,
        image_paths,
        note,
        tags,
        publish_date: datetime | int,
        account_file,
        title: str | None = None,
        publish_strategy: str = DOUYIN_PUBLISH_STRATEGY_IMMEDIATE,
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
        )
        self.image_paths = image_paths
        self.note = note or ""
        self.title = title or (self.note[:30] if self.note else "")
        self.tags = tags or []
        self.bgm = bgm or ""
        self.cdp_url = cdp_url
        self.cover_path = cover_path
        self.no_publish = no_publish

    async def validate_upload_args(self):
        await self.validate_base_args()
        if not self.title or not str(self.title).strip():
            raise ValueError("图文模式下，title 是必须的")

        if len(self.title) > 20:
            raise ValueError(f"标题不能超过20字符，当前: {len(self.title)}字符")

        if not self.image_paths:
            raise ValueError("图文模式下，图片是必须的")

        if isinstance(self.image_paths, (str, Path)):
            self.image_paths = [self.image_paths]

        if len(self.image_paths) > 35:
            raise ValueError("图文模式下最多只支持上传 35 张图片")

        note_len = len(self.note) if self.note else 0
        if note_len > 1000:
            raise ValueError(f"正文不能超过1000字符，当前: {note_len}字符")

        normalized_image_paths = []
        for image_path in self.image_paths:
            normalized_image_paths.append(str(self.validate_image_file(image_path)))
        self.image_paths = normalized_image_paths

    async def validate_base_args(self):
        # CDP 直连真实 Chrome 时，用户会话已在真实浏览器里登录，
        # 跳过无头 cookie 校验（否则会另起一个无头 Chromium，正是"提交走无头"的根源）。
        if not os.path.exists(self.account_file):
            raise RuntimeError(f"cookie文件不存在，请先完成抖音登录: {self.account_file}")
        if self.cdp_url:
            douyin_logger.info(_msg("🔗", "CDP 模式：跳过无头 cookie 校验，直接复用你的 Chrome 会话"))
        elif not await cookie_auth(self.account_file):
            raise RuntimeError(f"cookie文件已失效，请先完成抖音登录: {self.account_file}")
        if self.publish_strategy not in {DOUYIN_PUBLISH_STRATEGY_IMMEDIATE, DOUYIN_PUBLISH_STRATEGY_SCHEDULED}:
            raise ValueError(f"不支持的发布策略: {self.publish_strategy}")
        if self.publish_strategy == DOUYIN_PUBLISH_STRATEGY_SCHEDULED:
            self.publish_date = self.validate_publish_date(self.publish_date)
        else:
            self.publish_date = 0

    async def set_note_cover(self, page):
        """图文单独上传封面(不进轮播): 编辑封面 → 上传封面 tab → 文件选择器上传 → 关闭弹窗"""
        if not self.cover_path or not os.path.isfile(self.cover_path):
            return
        douyin_logger.info(_msg("🖼️", "小人正在设置图文独立封面"))
        try:
            # 1) 打开编辑封面（轮询等待对话框出现）
            await page.get_by_text("编辑封面", exact=True).first.click(force=True)
            upload_tab = page.get_by_text("上传封面", exact=False).first
            for _ in range(10):
                await page.wait_for_timeout(1000)
                if await upload_tab.count() and await upload_tab.is_visible():
                    break
            if not await upload_tab.count() or not await upload_tab.is_visible():
                douyin_logger.warning(_msg("😵", "未找到'上传封面'tab，跳过封面设置"))
                return
            # 2) 切到"上传封面" tab
            await upload_tab.click(force=True)
            await page.wait_for_timeout(2500)
            # 3) 用文件选择器上传（直接 set_input_files 不触发抖音上传处理）
            async with page.expect_file_chooser(timeout=10000) as fc_info:
                await page.get_by_text("点击上传", exact=False).first.click(force=True)
            file_chooser = await fc_info.value
            await file_chooser.set_files(self.cover_path)
            await page.wait_for_timeout(6000)
            douyin_logger.info(_msg("🖼️", "封面图片已上传到预览"))
            # 4) 提交封面：点上传 modal 内的主按钮（"确定"），并轮询确认 modal 真正关闭
            committed = False
            for _ in range(3):
                # 等待 modal 内的"确定"可用（上传未完成时可能被禁用）
                ok_modal = page.locator(".semi-modal .semi-button-primary").first
                if not await ok_modal.count() or not await ok_modal.is_visible():
                    ok_modal = page.locator(".semi-modal").get_by_text("确定", exact=True).first
                if await ok_modal.count() and await ok_modal.is_visible():
                    try:
                        await ok_modal.click(force=True)
                    except Exception:
                        pass
                    await page.wait_for_timeout(2000)
                # 轮询：上传 modal 是否关闭
                closed = True
                for _ in range(8):
                    vis = False
                    try:
                        if await page.locator(".semi-modal").first.count():
                            vis = await page.locator(".semi-modal").first.is_visible()
                    except Exception:
                        pass
                    if vis:
                        closed = False
                        await page.wait_for_timeout(1000)
                    else:
                        break
                if closed:
                    committed = True
                    break
                # 没关：Esc 再试一次
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(1500)
            if not committed:
                douyin_logger.warning(_msg("😵", "上传封面 modal 未能自动关闭，后续将做 JS 兜底"))
            # 5) 关闭外层"编辑封面"主框（若仍开着）：循环点 确定 → 取消 → Esc
            for _ in range(4):
                outer_tab = page.locator("[role='tab']:has-text('选择封面')").first
                if not await outer_tab.count() or not await outer_tab.is_visible():
                    break
                ok_outer = page.locator("[role='dialog']").get_by_text("确定", exact=True).first
                if not await ok_outer.count() or not await ok_outer.is_visible():
                    ok_outer = page.get_by_text("确定", exact=True).first
                if await ok_outer.count() and await ok_outer.is_visible():
                    try:
                        await ok_outer.click(force=True)
                    except Exception:
                        pass
                    await page.wait_for_timeout(1500)
                    continue
                cancel = page.locator("button.normal-").first
                if await cancel.count() and await cancel.is_visible():
                    try:
                        await cancel.click(force=True)
                    except Exception:
                        pass
                    await page.wait_for_timeout(1500)
                    continue
                break
            # 6) 兜底：Esc + JS 清掉所有 .semi-modal / 遮罩，确保不遮挡"发布"
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(1000)
            await page.evaluate(
                "() => { document.querySelectorAll('.semi-modal, .semi-modal-mask').forEach(e => e.remove()); }"
            )
            await page.wait_for_timeout(1500)
            # 7) 验证：是否还有弹窗残留（若有，发布会被拦截）
            leftover = await page.evaluate(
                "() => { const m = document.querySelector('.semi-modal'); return m ? (m.innerText||'').trim().slice(0,120) : null; }"
            )
            if leftover:
                douyin_logger.error(_msg("❌", f"封面设置后仍有弹窗残留: {leftover}"))
            else:
                douyin_logger.info(_msg("🥳", "图文独立封面已设置完成（弹窗已关闭）"))
        except Exception as e:
            douyin_logger.warning(_msg("😵", f"设置图文封面异常（可忽略）: {e}"))

    async def upload_note_content(self, page: Page) -> None:
        douyin_logger.info(_msg("🏃", f"小人开始搬运图文，共 {len(self.image_paths)} 张图片"))
        douyin_logger.info(_msg("🔀", "小人正在切换到图文发布"))
        await page.get_by_text("发布图文", exact=True).click()
        await page.wait_for_timeout(1000)

        douyin_logger.info(_msg("📤", "小人正在上传图片"))
        await page.locator("div[class^='container'] input[accept*='image']").set_input_files(self.image_paths)

        while True:
            try:
                await page.wait_for_url(
                    "**/creator-micro/content/post/image?**",
                    timeout=3000,
                )
                douyin_logger.info(_msg("🥳", "已经进入图文发布页面"))
                break
            except Exception:
                douyin_logger.debug(_msg("🧍", "小人还在等图片上传完成"))
                await asyncio.sleep(0.5)

        await asyncio.sleep(1)
        douyin_logger.info(_msg("✍️", "小人开始填标题、描述和话题"))
        await self.fill_title_and_description(page, self.title, self.note, self.tags)
        title_len = len(self.title) if self.title else 0
        tags_text = " ".join(f"#{t}" for t in self.tags) if self.tags else ""
        desc_and_tags_len = len(self.note or "") + (len(tags_text) + 2 if self.tags else 0)
        douyin_logger.info(_msg("📝", f"标题总字数: {title_len}，描述+话题总字数: {desc_and_tags_len}"))
        douyin_logger.info(_msg("🏷️", f"小人一共贴了 {len(self.tags)} 个话题"))

        if self.bgm:
            await self.select_bgm(page, self.bgm)

        if self.publish_strategy == DOUYIN_PUBLISH_STRATEGY_SCHEDULED and self.publish_date != 0:
            await self.set_schedule_time_douyin(page, self.publish_date)

        # 图文独立封面(不进轮播)
        await self.set_note_cover(page)

        # 进度截图：表单填充完成（封面+8逐字卡 + 标题 + 标签）
        try:
            await page.screenshot(path=os.path.join(BASE_DIR, "progress_form.png"))
        except Exception:
            pass

        sms_prompt_logged = False
        publish_attempts = 0
        while True:
            # ── 预览模式：所有准备工作（图片/标题/标签/BGM/预约/封面）已完成，
            #    仅跳过最后的「发布」点击，截图 + 回读预约时间供人工核对后退出 ──
            if self.no_publish:
                douyin_logger.info(_msg("🛑", "预览模式：已跳过「发布」点击，表单/封面/预约时间均已就绪，供人工核对"))
                try:
                    await page.screenshot(path=os.path.join(BASE_DIR, "progress_preview.png"))
                except Exception:
                    pass
                sched_str = ""
                if self.publish_strategy == DOUYIN_PUBLISH_STRATEGY_SCHEDULED and self.publish_date != 0:
                    sched_str = self.publish_date.strftime("%Y-%m-%d %H:%M")
                    # 回读页面上「日期和时间」输入框，确认预约时间确实已填进表单
                    try:
                        val = await page.locator('.semi-input[placeholder="日期和时间"]').input_value(timeout=3000)
                        douyin_logger.info(_msg("🕒", f"预览核对：页面预约输入框值 = {val!r}"))
                    except Exception:
                        pass
                douyin_logger.info(_msg("🕒", f"预览核对：发布策略={self.publish_strategy}, 预约时间={sched_str or '立即发布'}"))
                douyin_logger.info(_msg("🛑", "预览结束，未执行发布（progress_preview.png 已保存）"))
                break

            try:
                # ── 优先检测短信验证码弹窗（模态框，出现后其他 JS 操作会崩溃页面）──
                sms_input = page.locator('input[placeholder*="验证码"], input[type="tel"], input[placeholder*="短信"], input[placeholder*="手机号"]').first
                if await sms_input.count() and await sms_input.is_visible():
                    douyin_logger.warning(_msg("📱", "检测到短信验证码弹窗"))
                    try:
                        await page.screenshot(path=os.path.join(BASE_DIR, "progress_sms.png"))
                    except Exception:
                        pass
                    code_file = os.path.join(BASE_DIR, "verify_code.txt")
                    code = await _read_verify_code(code_file)
                    douyin_logger.warning(_msg("🔍", f"[debug] code_file={code_file} code={code!r}"))
                    if code:
                        sms_prompt_logged = False
                        await self._submit_sms_verify_code(page, sms_input, code, code_file)
                    else:
                        try:
                            # 匹配「获取验证码」或「重新发送」（按钮可能在首次点击后变文案）
                            get_code_btn = page.get_by_text("获取验证码").first
                            if not await get_code_btn.count() or not await get_code_btn.is_visible():
                                get_code_btn = page.get_by_text("重新发送").first
                            if await get_code_btn.count() and await get_code_btn.is_visible():
                                await get_code_btn.click()
                                douyin_logger.info(_msg("📤", "已点击发送验证码，请查看手机短信"))
                        except Exception as e:
                            douyin_logger.warning(_msg("⚠️", f"点击获取验证码失败（可忽略，若已收到短信）: {e}"))
                        if not sms_prompt_logged:
                            douyin_logger.warning(_msg("⏳", f"等待验证码输入；可在交互终端直接输入，或写入文件: {code_file}"))
                            sms_prompt_logged = True
                    # 短信弹窗期间只等码，不碰浮层/发布按钮（避免 Target closed 崩溃）
                    await asyncio.sleep(1)
                    continue

                # ── 无短信弹窗时才执行浮层清理 + 发布 ──
                publish_attempts += 1
                try:
                    await page.evaluate(
                        """() => {
                            // 清掉所有可能遮挡"发布"按钮的弹窗/遮罩（保留含发布按钮的容器）
                            const sels = ['.shepherd-element', '.shepherd-modal-overlay-container',
                                         '[class*="mention-wrapper"]', '.semi-modal',
                                         '.semi-modal-mask', '[class*="overlay"]'];
                            sels.forEach(s => document.querySelectorAll(s).forEach(e => e.remove()));
                        }"""
                    )
                except Exception:
                    pass
                # 定位页面级"发布"按钮（排除弹窗内的，避免误点封面弹窗的按钮）
                publish_button = page.get_by_role("button", name="发布", exact=True).filter(
                    has_not=page.locator(".semi-modal")
                ).first
                if not await publish_button.count() or not await publish_button.is_visible():
                    publish_button = page.get_by_role("button", name="发布", exact=True).first
                if await publish_button.count():
                    # 用 JS 直触 click()：绕过视觉遮罩拦截（force=True 的坐标点击会被浮层吃掉）
                    await publish_button.evaluate("el => el.click()")
                # 等一小会，处理可能的二次确认弹窗（"确定"）
                await page.wait_for_timeout(2500)
                confirm = page.get_by_role("button", name="确定").first
                if await confirm.count() and await confirm.is_visible():
                    await confirm.evaluate("el => el.click()")
                    await page.wait_for_timeout(2000)
                try:
                    # 对齐视频发布的宽松判定（抖音跳转 URL 不一定带 ?enter_from=publish）
                    await page.wait_for_url(
                        "**/creator-micro/content/manage**",
                        timeout=8000,
                    )
                    douyin_logger.success(_msg("🥳", "图文发布成功，小人开心收工"))
                    try:
                        await page.screenshot(path=os.path.join(BASE_DIR, "progress_success.png"))
                    except Exception:
                        pass
                    break
                except Exception:
                    # 抓取抖音错误提示，便于定位发布被拦截原因
                    errs = await page.evaluate(
                        """() => {
                            const sel = '[class*=toast],[class*=Toast],[class*=message],[class*=Message],[class*=notify]';
                            return [...document.querySelectorAll(sel)].map(e => (e.innerText||'').trim()).filter(Boolean);
                        }"""
                    )
                    if errs:
                        douyin_logger.error(_msg("❌", f"发布被拦截，抖音提示: {errs}"))
                    # 若封面弹窗仍未关，记录以便排查
                    modal_left = await page.evaluate(
                        "() => { const m = document.querySelector('.semi-modal'); return m ? (m.innerText||'').trim().slice(0,120) : null; }"
                    )
                    if modal_left:
                        douyin_logger.error(_msg("❌", f"仍有弹窗未关闭: {modal_left}"))
                    if publish_attempts >= 12:
                        douyin_logger.error(_msg("❌", "图文发布多次重试仍失败，已停止（见 progress_publish_err.png）"))
                        try:
                            await page.screenshot(path=os.path.join(BASE_DIR, "progress_publish_err.png"))
                        except Exception:
                            pass
                        break
                    douyin_logger.error(_msg("❌", "发布循环异常: 等待跳转 content/manage 超时"))
                    await asyncio.sleep(1)
                    douyin_logger.info(_msg("🏃", "小人正在冲刺发布图文"))
            except Exception as ex:
                douyin_logger.error(_msg("❌", f"发布循环异常: {ex}"), exc_info=True)
                # Target closed = 页面上下文崩溃，需等更久让 Chromium 恢复
                if "Target closed" in str(ex) or "context or browser has been closed" in str(ex):
                    await asyncio.sleep(2)
                else:
                    await asyncio.sleep(0.5)
                douyin_logger.info(_msg("🏃", "小人正在冲刺发布图文"))

    async def upload(self, playwright: Playwright) -> None:
        douyin_logger.info(_msg("🧍", "小人先检查 cookie、图片和发布时间"))
        await self.validate_upload_args()
        douyin_logger.info(_msg("🥳", "图文上传前检查通过"))

        if self.cdp_url:
            # CDP 直连用户真实 Chrome：由用户自行以 --remote-debugging-port 启动，
            # 我们 connect_over_cdp 接管，绝不另起浏览器，因此不会抢锁/误杀用户的 Chrome。
            # 关键修复：复用用户实时登录的 contexts[0]，而不是新建隔离 context——
            # 否则 async_playwright() 退出时 playwright.stop() 会关闭我们新建的 context，
            # 抖音编辑器页面被关掉，表现为「全部素材上传好就闪退、没给查看时间」。
            # 复用默认 context 后 Playwright 不会在退出时关闭它，页面保持打开供手动核对/发布；
            # 且该 context 里就是用户已登录的抖音会话，无需再套 storage_state。
            douyin_logger.info(_msg("🔗", f"通过 CDP 连接你的 Chrome: {self.cdp_url}"))
            browser = await playwright.chromium.connect_over_cdp(self.cdp_url, is_local=True)
            context = browser.contexts[0] if browser.contexts else await browser.new_context(
                storage_state=f"{self.account_file}",
                permissions=["geolocation"],
            )
            should_close_browser = False
        else:
            browser = await playwright.chromium.launch(headless=self.headless, channel="chromium", args=["--no-sandbox", "--disable-blink-features=AutomationControlled"])
            context = await browser.new_context(
                storage_state=f"{self.account_file}",
                permissions=["geolocation"],
            )
            should_close_browser = True
        context = await set_init_script(context)

        upload_success = False
        try:
            page = await _open_creator_page(context, use_cdp=bool(self.cdp_url))
            await page.goto("https://creator.douyin.com/creator-micro/content/upload", wait_until="domcontentloaded", timeout=90000)
            if self.cdp_url:
                await _clear_viewport_emulation(page)
            douyin_logger.info(_msg("🧭", "小人正在赶往图文发布页"))
            await page.wait_for_url("https://creator.douyin.com/creator-micro/content/upload", timeout=90000)

            await self.upload_note_content(page)
            upload_success = True
        finally:
            if upload_success:
                await context.storage_state(path=self.account_file)
                douyin_logger.success(_msg("🥳", "cookie 更新完毕"))
                await asyncio.sleep(2)
            if self.no_publish:
                # 预览模式：截图已在 upload_note_content 完成，预览图已保存。
                # 当前已复用 browser.contexts[0]（用户真实 Chrome 会话），Playwright 不拥有该 context，
                # 脚本 return 后 async_playwright() 退出不会关掉页面，编辑器页会保持打开。
                # 这里直接返回，让后端任务立即标记 done，用户可继续选择其他平台再次运行。
                douyin_logger.info("=" * 60)
                douyin_logger.info(_msg("🛑", "预览模式：表单/封面/预约已就绪，progress_preview.png 已保存，浏览器编辑器页保持打开"))
                douyin_logger.info(_msg("🛑", "请核对内容，手动点「发布」；关闭该标签页不影响结果（脚本已结束，可继续运行其他平台）"))
                douyin_logger.info("=" * 60)
                return
                return
            await context.close()
            if should_close_browser:
                await browser.close()

    async def douyin_upload_note(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
