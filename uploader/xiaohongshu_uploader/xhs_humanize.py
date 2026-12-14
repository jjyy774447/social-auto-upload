# -*- coding: utf-8 -*-
"""小红书专用拟人化操作辅助。

只给 uploader/xiaohongshu_uploader 用，不影响抖音/快手。
核心目标：把「匀速脚本」变成「带随机停顿、带鼠标轨迹、带犹豫回退的人」。
"""
from __future__ import annotations

import asyncio
import random

# 全局节奏档位：小红书比抖音/快手更“慢一点、稳一点”
DELAY = {
    "micro": (0.1, 0.06, 0.05, 0.3),    # 点击后极小停顿
    "small": (0.3, 0.15, 0.1, 0.7),     # 单步之间的常规停顿
    "mid": (0.8, 0.35, 0.3, 1.6),       # 环节之间的停顿
    "type": (50, 170),                  # 逐字/逐块输入的按键间隔(ms)
}


async def human_delay(base: float = 0.3, sigma: float = 0.15,
                      min_wait: float = 0.1, max_wait: float = 2.0) -> None:
    """随机等待，模拟人类反应时间（正态分布截断）。"""
    val = random.gauss(base, sigma)
    val = max(min_wait, min(max_wait, val))
    await asyncio.sleep(val)


async def human_type_text(page, locator, text: str, delay_range=DELAY["type"],
                          focus_first: bool = True, chunk_sizes=(1, 1, 2, 2, 3)) -> None:
    """像人一样逐块输入文本。

    - focus_first=True 时先点击元素聚焦（用于空输入框）
    - focus_first=False 时不点击，直接在当前焦点处打字（用于已选中/Ctrl+A 后覆盖）
    - 偶尔停顿、偶尔打错回退，节奏不固定
    """
    if focus_first:
        await locator.click()

    n = len(text)
    i = 0
    while i < n:
        step = random.choice(chunk_sizes)
        chunk = text[i:i + step]
        await page.keyboard.type(chunk, delay=random.randint(*delay_range))
        i += step
        # 7% 概率中途停顿（像在想词）
        if random.random() < 0.07:
            await human_delay(0.25, 0.12, 0.1, 0.7)
        # 2% 概率偶发打错，退一格重打
        elif random.random() < 0.02 and i > 0:
            await page.keyboard.press("Backspace")
            await human_delay(0.12, 0.06)
            await page.keyboard.type(chunk[-1:], delay=random.randint(*delay_range))
    # 结尾小停顿，像最后检查一眼
    await human_delay(0.4, 0.2, 0.2, 1.0)


async def human_click(page, locator, hover_first: bool = True) -> None:
    """先带抖动移动鼠标悬停，再点击，模拟真实指针轨迹。"""
    box = await locator.bounding_box()
    if box and hover_first:
        tx = box["x"] + box["width"] * random.uniform(0.35, 0.65)
        ty = box["y"] + box["height"] * random.uniform(0.35, 0.65)
        # 分两段移动 + 抖动，避免直线精准命中
        await page.mouse.move(tx + random.randint(-10, 10), ty + random.randint(-8, 8))
        await human_delay(0.15, 0.08, 0.05, 0.4)
        await page.mouse.move(tx, ty)
        await human_delay(0.1, 0.05, 0.05, 0.3)
    await locator.click()
    await human_delay(*DELAY["micro"])


async def human_scroll(page, y_range=(150, 500)) -> None:
    """随机方向、随机幅度滚动，模拟浏览内容。"""
    direction = random.choice([-1, 1])
    amount = random.randint(*y_range)
    await page.evaluate(f"window.scrollBy(0, {direction * amount})")
    await human_delay(0.5, 0.2, 0.2, 1.0)
