# -*- coding: utf-8 -*-
"""
图文上传可视化控制台（零依赖，仅用标准库）。

启动： .venv/Scripts/python.exe web_runner.py
默认端口 5410，浏览器打开 http://127.0.0.1:5410

职责：
- 提供一个网页：粘贴 JSON -> 生成任务列表 -> 每张卡选平台(抖音/快手/小红书) -> 运行
- 后端把任务翻译成 `sau_cli.py <platform> upload-note ... --cdp-url <9222> --no-publish`
  调用已登录的真实 Chrome（CDP 直连），流式回传日志，等待结果返回
- 预览截图（progress_preview.png）回传到页面供核对
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
import random
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

# 去掉 loguru/ANSI 色码，避免网页日志里出现 [38;2;...m
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# ── 编码加固（关键）────────────────────────────────────────────────────
# 本服务启动时会打印中文（如「图文上传控制台已启动」）。若控制台处于某些代码页
# （例如 bat 里执行了 chcp 65001），Python 输出中文可能抛 UnicodeEncodeError，
# 导致进程在绑定端口之后直接崩掉——表现为浏览器「127.0.0.1 拒绝连接」。
# 这里把 stdout/stderr 强制为 UTF-8，且无法编码的字符用 ? 替代，确保永不因
# 打印而中断服务。
# 只把错误处理方式改成 replace（保留控制台原有编码，避免强行改编码导致乱码），
# 这样遇到无法编码的字符也只是替换成 ?，不会抛异常中断进程。
for _stream_name in ("stdout", "stderr"):
    _stream = getattr(sys, _stream_name, None)
    try:
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(errors="replace")
    except Exception:
        pass

BASE_DIR = Path(__file__).resolve().parent
PREVIEW_DIR = BASE_DIR / "previews"
PREVIEW_DIR.mkdir(exist_ok=True)
# 已导入/生成任务的持久化文件（刷新页面后仍能显示，可勾选操作）
TASKS_FILE = BASE_DIR / "tasks.json"
# 任务列表页只展示近 N 天（全量仍保存在 tasks.json，避免误删历史）
TASK_LIST_RECENT_DAYS = 7

# 允许浏览器预览的本地素材根目录（防止任意路径穿越）
ALLOWED_IMG_ROOTS = [
    BASE_DIR,
    Path(r"C:/Users/Administrator/.workbuddy/skills/cover-text-filler/scripts"),
    Path(r"D:/Users/Administrator/Desktop/test_movie"),
]
COVER_PNG_CANDIDATES = [
    "progress_preview.png",
    "progress_form.png",
    "progress_success.png",
    "ai-cover.png",
]

PLATFORM_MAP = {
    "抖音": "douyin",
    "快手": "kuaishou",
    "小红书": "xiaohongshu",
    "douyin": "douyin",
    "kuaishou": "kuaishou",
    "xiaohongshu": "xiaohongshu",
}

# cover-text-filler 技能脚本目录（生成识字卡 + 封面图）
COVER_SKILL_DIR = Path(r"C:/Users/Administrator/.workbuddy/skills/cover-text-filler/scripts")
# 调用 cover 脚本使用的 Python（需含 Pillow/numpy/pypinyin；用绝对路径避免 venv PATH 干扰）
# 系统 python 3.14.3 已装齐这三个依赖，绝对路径最稳。
COVER_PYTHON = r"C:\Users\Administrator\.workbuddy\binaries\python\versions\3.14.3\python.exe"
# 图库素材目录（识字卡优先从此匹配；缺失才复制）。对应 build_char_cards.py 的 --source。
IMAGE_WORD_DIR = r"D:\other\images_word"

# 全局配置（可被页面读取/覆盖）
# 注意：不要再用 9222。Windows 会把一段端口划入“排除范围”留给 Hyper-V/Docker/WSL，
# 落在区间内的端口任何程序都 bind 不了（Chrome 报 WSAEACCES / Cannot start http server
# for devtools）。本机实测排除区间含 9153-9252，9222/9223/9333 全部中招。
# 9500 不在任何排除区间内。真实可用端口由 pick_cdp_port() 运行时探测决定。
DEFAULT_CDP_URL = "http://127.0.0.1:9500"
# 依次尝试的候选端口（首个可绑定的胜出）
CDP_PORT_CANDIDATES = [9500, 9501, 9502, 9555, 9600, 9333, 9222]
DEFAULT_ACCOUNT = "default"

tasks: dict[str, "Task"] = {}
tasks_lock = threading.Lock()


class Task:
    def __init__(self, task_id: str, platform: str, label: str):
        self.task_id = task_id
        self.platform = platform
        self.label = label
        self.logs: list[str] = []
        self.status = "running"  # running | preview_ready | success | error
        self.done = False
        self.returncode = None
        self.preview: str | None = None
        self.proc: subprocess.Popen | None = None
        self.lock = threading.RLock()
        # 只认本次任务启动后新生成的预览图，避免把上次图文截图误挂到视频任务上
        self.started_at = time.time()


def _copy_preview_if_any(task: Task) -> None:
    """把 BASE_DIR 下「本次任务启动后」最新的预览截图拷到 previews/<task_id>.png。"""
    newest = None
    newest_mtime = 0.0
    # 允许 2s 时钟误差；早于任务启动的旧 progress_preview.png 一律忽略
    cutoff = getattr(task, "started_at", 0) - 2
    for name in COVER_PNG_CANDIDATES:
        p = BASE_DIR / name
        if p.exists():
            m = p.stat().st_mtime
            if m >= cutoff and m > newest_mtime:
                newest_mtime = m
                newest = p
    if newest is None:
        return
    dst = PREVIEW_DIR / f"{task.task_id}.png"
    try:
        shutil.copyfile(newest, dst)
        with task.lock:
            task.preview = f"/api/preview/{task.task_id}"
    except Exception:
        pass


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _reader(task: Task) -> None:
    assert task.proc is not None
    assert task.proc.stdout is not None
    for raw in task.proc.stdout:
        line = raw.rstrip("\n") if isinstance(raw, str) else raw.decode("utf-8", "replace").rstrip("\n")
        line = _strip_ansi(line)
        if not line:
            continue
        with task.lock:
            task.logs.append(line)
            low = line
            if "预览" in low or "progress_preview" in low:
                _copy_preview_if_any(task)
            if "预览结束" in low or "未执行发布" in low or "预览模式" in low:
                if task.status == "running":
                    task.status = "preview_ready"
    rc = task.proc.wait()
    # 进程结束后最后一次尝试拷贝预览图
    _copy_preview_if_any(task)
    with task.lock:
        task.done = True
        task.returncode = rc
        if task.status not in ("preview_ready",):
            task.status = "success" if rc == 0 else "error"
    # 持久化结果，便于轮询（SSE 断开也不丢）
    _persist_status(task)


def build_command(platform: str, task: dict, account: str, cdp_url: str, publish: bool = False) -> tuple[list[str], str | None]:
    """把 JSON 任务拼成 sau_cli 命令行。返回 (cmd, err)。

    task 带 video 字段 → upload-video（视频上传）；否则 upload-note（图文上传）。
    publish=False（默认）→ 加 --no-publish，只填好内容停在发布前，由用户手动点发布；
    publish=True            → 直接自动发布。
    """
    title = (task.get("title") or "").strip()
    if not title:
        return [], "title 不能为空"

    note = task.get("note") or ""
    tags = task.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip().lstrip("#") for t in tags.split(",") if t.strip()]
    schedule = (task.get("schedule") or "").strip()
    if schedule:
        ok, sched_err = validate_schedule(schedule)
        if not ok:
            return [], sched_err
    cover = (task.get("cover") or "").strip()

    video = (task.get("video") or "").strip()
    if video:
        # ── 视频上传：sau_cli <platform> upload-video（三平台参数一致）──
        vp = Path(video)
        if not vp.is_file():
            return [], f"视频文件不存在: {video}"
        # 有 project_name 时：标题强制项目名，正文去掉开头项目名（防表单/缓存旧值）
        try:
            vcfg = load_video_config(vp)
        except Exception:
            vcfg = {}
        project = (vcfg.get("project_name") or vcfg.get("name") or task.get("project_name") or "").strip()
        if project:
            title = project
            note = _strip_leading_project_name(note if isinstance(note, str) else str(note or ""), project)
        cover_portrait = (task.get("cover_portrait") or "").strip()
        cover_landscape = (task.get("cover_landscape") or "").strip()
        # 只给一张源封面时，运行前自动裁出横竖两种
        if cover and Path(cover).is_file() and (not cover_portrait or not cover_landscape):
            variants = adapt_video_covers(Path(cover), vp.stem, vp.parent)
            cover_portrait = cover_portrait or variants.get("portrait") or cover
            cover_landscape = cover_landscape or variants.get("landscape") or cover
        for label, path in (("封面", cover), ("竖封面", cover_portrait), ("横封面", cover_landscape)):
            if path and not Path(path).is_file():
                return [], f"{label}图片不存在: {path}"
        thumb = cover_portrait or cover  # 快手/小红书只收一张，优先竖版
        cmd = [
            os.sys.executable,
            str(BASE_DIR / "sau_cli.py"),
            platform,
            "upload-video",
            "--account", account,
            "--file", str(vp),
            "--title", title,
            "--desc", note,
            "--tags", ",".join(tags),
            "--cdp-url", cdp_url,
        ]
        if not publish:
            cmd += ["--no-publish"]
        if platform == "douyin":
            if cover_portrait:
                cmd += ["--thumbnail-portrait", cover_portrait]
            elif thumb:
                cmd += ["--thumbnail", thumb]
            if cover_landscape:
                cmd += ["--thumbnail-landscape", cover_landscape]
        elif thumb:
            cmd += ["--thumbnail", thumb]
        if schedule:
            cmd += ["--schedule", schedule]
        return cmd, None

    # ── 图文上传：sau_cli <platform> upload-note ──
    images = task.get("images") or []
    if not isinstance(images, list) or not images:
        return [], "images 必须是非空数组（逐字卡图片路径）"
    missing = [str(p) for p in images if not Path(p).is_file()]
    if missing:
        return [], "以下图片文件不存在: " + "; ".join(missing[:3])
    if cover and not Path(cover).is_file():
        return [], f"cover 图片不存在: {cover}"
    bgm = (task.get("bgm") or "").strip()
    if bgm == "__random__":
        # 随机音乐：每次运行都从 bgm_keywords.txt 真随机取一项
        choices = _bgm_choices()
        bgm = random.choice(choices) if choices else ""
    cmd = [
        os.sys.executable,
        str(BASE_DIR / "sau_cli.py"),
        platform,
        "upload-note",
        "--account", account,
        "--images", *[str(p) for p in images],
        "--title", title,
        "--note", note,
        "--tags", ",".join(tags),
        "--cdp-url", cdp_url,
    ]
    # 预览模式（默认）不自动发布；勾选「直接发布」才去掉 --no-publish
    if not publish:
        cmd += ["--no-publish"]
    # 小红书 upload-note 不支持 --bgm，仅抖音/快手支持
    if platform in ("douyin", "kuaishou") and bgm:
        cmd += ["--bgm", bgm]
    if cover:
        cmd += ["--cover", cover]
    if schedule:
        cmd += ["--schedule", schedule]
    return cmd, None


def prepare_source_json(raw_json: str) -> dict:
    """
    解析用户原始 JSON（含 title/warm_phrase/power_sentence/douyin_tags/tone），
    调用 cover-text-filler 脚本生成识字卡 + 封面图，检测详情图缺失，
    返回一条结构化 upload 记录。

    返回 dict:
      {
        "ok": bool,
        "errors": [str],            # 异常/缺失提示
        "record": {                 # 可直接喂给 /api/run 的任务结构
            "title", "note", "tags", "images":[...], "cover",
            "warm_phrase", "power_sentence"
        },
        "cards_dir": str,           # 识字卡目录（可打开）
        "cover_path": str,          # 封面图路径（可打开）
        "log": [str]
      }
    """
    try:
        cfg = json.loads(raw_json)
    except Exception as e:
        return {"ok": False, "errors": [f"JSON 解析失败: {e}"], "record": None,
                "cards_dir": None, "cover_path": None, "log": []}

    if not isinstance(cfg, dict):
        return {"ok": False, "errors": ["源 JSON 必须是一个对象 {…}"], "record": None,
                "cards_dir": None, "cover_path": None, "log": []}

    warm = (cfg.get("warm_phrase") or "").strip()
    if not warm:
        return {"ok": False, "errors": ["缺少必填字段 warm_phrase（暖心短语，用于生成封面与识字卡）"],
                "record": None, "cards_dir": None, "cover_path": None, "log": []}

    log = []
    errors = []

    # 子进程需干净环境：剥离 venv / uv 注入的 PYTHONPATH、VIRTUAL_ENV、sitecustomize，
    # 否则 3.14.3 解释器会误加载 uv 3.12 的 stdlib 导致 SRE module mismatch。
    clean_env = dict(os.environ)
    for k in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONSTARTUP", "PYTHONHOME",
              "PYTHONNOUSERSITE", "UV_PYTHON", "PYTHONVERBOSE"):
        clean_env.pop(k, None)
    clean_env["PYTHONIOENCODING"] = "utf-8"

    # ---- 1) 生成识字卡（逐字图）----
    cards_dir = COVER_SKILL_DIR / "cards" / warm
    try:
        c1 = [COVER_PYTHON, str(COVER_SKILL_DIR / "build_char_cards.py"),
              "--json", raw_json, "--out-dir", str(COVER_SKILL_DIR / "cards"),
              "--source", IMAGE_WORD_DIR]
        r1 = subprocess.run(c1, cwd=str(COVER_SKILL_DIR), capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=120,
                            env=clean_env)
        log += [l for l in (r1.stdout + r1.stderr).splitlines() if l.strip()]
        if r1.returncode != 0:
            errors.append("识字卡生成失败（详见日志）")
    except Exception as e:
        errors.append(f"识字卡生成异常: {e}")

    # ---- 2) 生成封面图 ----
    cover_path = COVER_SKILL_DIR / f"{warm}-mashanzheng.png"
    try:
        c2 = [COVER_PYTHON, str(COVER_SKILL_DIR / "fill_from_json.py"),
              "--json", raw_json]
        r2 = subprocess.run(c2, cwd=str(COVER_SKILL_DIR), capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=180,
                            env=clean_env)
        log += [l for l in (r2.stdout + r2.stderr).splitlines() if l.strip()]
        if r2.returncode != 0:
            errors.append("封面图生成失败（详见日志）")
    except Exception as e:
        errors.append(f"封面图生成异常: {e}")

    # ---- 3) 检测详情图 ----
    # 缺失（图库无素材且占位兜底失败）= 硬错误，阻断；
    # 图库无素材（占位兜底成功，状态=占位）= 也报错列出汉字+拼音，因用户要求「图库没图也要报错」。
    missing_chars = []      # 汉字（无素材且占位失败）
    source_missing = []     # (汉字, 拼音)（图库无素材，已用占位图兜底）
    manifest = cards_dir / "manifest.csv"
    if manifest.is_file():
        try:
            import csv
            with open(manifest, encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    st = row.get("状态", "")
                    ch = row.get("汉字", "?") or "?"
                    py = (row.get("拼音", "") or "").strip()
                    if st == "缺失":
                        missing_chars.append(ch)
                    elif st == "占位":
                        # 图库无该字素材：占位兜底成功，但仍需报错提示
                        source_missing.append((ch, py))
        except Exception:
            pass
    if missing_chars:
        errors.append(f"详情图缺失 {len(missing_chars)} 个字（图库无素材且占位失败）: "
                      + " ".join(missing_chars) + f"（目录 {cards_dir}）")

    # 识字卡图片列表（按文件名排序，排除 manifest）
    images = []
    if cards_dir.is_dir():
        for fn in sorted(os.listdir(cards_dir)):
            if fn.lower().endswith((".png", ".jpg", ".jpeg")) and "MISSING" not in fn:
                images.append(str(cards_dir / fn))

    # ---- 4) 组装 upload 记录 ----
    tags = cfg.get("douyin_tags") or []
    if isinstance(tags, str):
        tags = [t.strip().lstrip("#") for t in tags.split(",") if t.strip()]
    record = {
        # 发布用的标题：优先用暖心短语（如「识字追蝶忙，笑语满园香」），
        # 其次才退到 title 字段（如「蝶香童趣」）。
        "title": (warm or cfg.get("title") or "").strip(),
        # 便于辨识的工作标题（原 title 字段），仅卡片展示用，不用于上传。
        "work_title": (cfg.get("title") or warm or "").strip(),
        "note": (cfg.get("power_sentence") or ""),
        "tags": tags,
        "images": images,
        "cover": str(cover_path) if cover_path.is_file() else "",
        "warm_phrase": warm,
        "power_sentence": cfg.get("power_sentence", ""),
        "_raw_json": raw_json,
    }
    ok = (not errors) and cover_path.is_file() and len(images) > 0
    source_missing_pairs = [f"{ch}({py})" for ch, py in source_missing] if source_missing else []
    # 规则：解析返回任何报错（生成失败、图库缺素材等）都不允许入库——
    # record 置 None，前端只展示错误详情，任务列表不新增数据。
    blocked = bool(errors) or bool(source_missing_pairs)
    return {
        "ok": ok and not blocked,
        "errors": errors,
        # 图库缺素材（已用占位图兜底）也作为报错提示返回，前端红色标出汉字+拼音
        "source_missing": source_missing_pairs,
        "warnings": [],
        "record": record if (cover_path.is_file() and len(images) > 0 and not blocked) else None,
        "cards_dir": str(cards_dir) if cards_dir.is_dir() else None,
        "cover_path": str(cover_path) if cover_path.is_file() else None,
        "log": log,
    }


def load_tasks() -> list:
    """读取已持久化的任务列表（逆序：最新在前）。"""
    try:
        if TASKS_FILE.is_file():
            return json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return []


def _task_created_at(item: dict) -> datetime | None:
    """解析任务创建时间：优先 _created_at，其次封面/字卡/图片文件 mtime。"""
    raw = item.get("_created_at")
    if isinstance(raw, str) and raw.strip():
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw.strip()[:19], fmt)
            except ValueError:
                continue
    for key in ("_cover_path", "cover", "_cards_dir"):
        p = item.get(key) or ""
        if p and Path(p).exists():
            try:
                return datetime.fromtimestamp(Path(p).stat().st_mtime)
            except OSError:
                pass
    for img in (item.get("images") or []):
        if img and Path(img).exists():
            try:
                return datetime.fromtimestamp(Path(img).stat().st_mtime)
            except OSError:
                pass
    return None


def list_recent_tasks(days: int = TASK_LIST_RECENT_DAYS) -> list:
    """供页面展示：只返回近 N 天的任务（无时间戳且素材已丢失的视为过期，不展示）。"""
    cutoff = datetime.now() - timedelta(days=days)
    recent = []
    for t in load_tasks():
        created = _task_created_at(t)
        if created is not None and created >= cutoff:
            recent.append(t)
    return recent


def save_task(item: dict) -> None:
    """把一条任务追加到持久化文件（置顶，按 title+warm_phrase 去重）。"""
    try:
        if not item.get("_created_at"):
            item["_created_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tasks = load_tasks()
        key = (item.get("title") or "", item.get("warm_phrase") or "")
        tasks = [t for t in tasks
                 if (t.get("title") or "", t.get("warm_phrase") or "") != key]
        tasks.insert(0, item)
        TASKS_FILE.write_text(json.dumps(tasks, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    except Exception:
        pass


def open_directory(path: str) -> dict:
    """用资源管理器打开指定目录（或文件所在目录）。"""
    p = Path(path)
    target = p if p.is_dir() else (p.parent if p.parent.is_dir() else None)
    if not target:
        return {"ok": False, "error": "路径不存在"}
    try:
        os.startfile(str(target)) if os.name == "nt" else webbrowser.open(str(target))
        return {"ok": True, "path": str(target)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _persist_status(task: Task) -> None:
    """把任务结果写到 previews/<tid>.json，供轮询接口使用。"""
    try:
        with task.lock:
            payload = {
                "task_id": task.task_id,
                "platform": task.platform,
                "label": task.label,
                "status": task.status,
                "done": task.done,
                "returncode": task.returncode,
                "preview": task.preview,
                "logs": task.logs[-50:],
            }
        (PREVIEW_DIR / f"{task.task_id}.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        pass


def run_task(platform: str, task: dict, account: str, cdp_url: str, publish: bool = False) -> tuple[str, str | None]:
    cmd, err = build_command(platform, task, account, cdp_url, publish=publish)
    if err:
        return "", err
    task_id = uuid.uuid4().hex[:12]
    t = Task(task_id, platform, task.get("title", ""))
    with tasks_lock:
        tasks[task_id] = t
    try:
        t.proc = subprocess.Popen(
            cmd,
            cwd=str(BASE_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            encoding="utf-8",
            errors="replace",
        )
    except Exception as e:
        with tasks_lock:
            tasks[task_id] = t
        with t.lock:
            t.logs.append(f"启动失败: {e}")
            t.done = True
            t.status = "error"
        return task_id, None
    threading.Thread(target=_reader, args=(t,), daemon=True).start()
    return task_id, None


# ── 视频上传支持 ─────────────────────────────────────────────────────
# 目录约定（规定死）：D:\other\socials\videos\
#   视频：名字.mp4 / .mov / .mkv / .webm / .avi
#   配置：名字.json（同名不同后缀），网页编辑保存后也写回这个文件
#   封面：优先 名字-cover.jpg/png，其次 名字.jpg/png；json 里 "cover" 指定则最优先
VIDEOS_DIR = BASE_DIR / "videos"
VIDEO_UPLOAD_DIR = VIDEOS_DIR / "_uploads"
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi")
COVER_EXTS = (".jpg", ".jpeg", ".png", ".webp")


def _parse_multipart_file(handler: "Handler") -> tuple[bytes, str, str | None]:
    """从 multipart/form-data 取出第一个文件字段。返回 (content, filename, err)。"""
    ctype = handler.headers.get("Content-Type", "")
    if "multipart/form-data" not in ctype.lower():
        return b"", "", "Content-Type 必须是 multipart/form-data"
    length = int(handler.headers.get("Content-Length", 0) or 0)
    if length <= 0:
        return b"", "", "空请求体"
    if length > 1024 * 1024 * 1024:  # 1GB
        return b"", "", "文件过大（上限 1GB）"
    body = handler.rfile.read(length)
    # boundary=...
    boundary = ""
    for part in ctype.split(";"):
        part = part.strip()
        if part.lower().startswith("boundary="):
            boundary = part.split("=", 1)[1].strip().strip('"')
            break
    if not boundary:
        return b"", "", "缺少 multipart boundary"
    marker = ("--" + boundary).encode("utf-8")
    chunks = body.split(marker)
    for chunk in chunks:
        if not chunk or chunk in (b"--\r\n", b"--", b"\r\n"):
            continue
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        if chunk.endswith(b"--"):
            chunk = chunk[:-2]
            if chunk.endswith(b"\r\n"):
                chunk = chunk[:-2]
        header_blob, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep:
            continue
        headers = header_blob.decode("utf-8", errors="replace")
        if "filename=" not in headers.lower():
            continue
        filename = ""
        for line in headers.split("\r\n"):
            if "content-disposition:" in line.lower() and "filename=" in line.lower():
                # filename="xxx.mp4" / filename*=UTF-8''xxx
                low = line.lower()
                idx = low.find("filename=")
                raw = line[idx + len("filename="):].strip()
                if raw.startswith("\"") and raw.endswith("\""):
                    filename = raw[1:-1]
                else:
                    filename = raw.split(";")[0].strip().strip('"')
                break
        if not filename:
            filename = "upload.bin"
        # 去掉路径只留文件名
        filename = Path(filename.replace("\\", "/")).name
        return data, filename, None
    return b"", "", "未找到上传文件字段"


def save_uploaded_media(content: bytes, filename: str, kind: str = "video") -> dict:
    """保存网页上传的视频/封面到 videos/_uploads/，返回绝对路径。

    注意：浏览器 <input type=file> 拿不到本机绝对路径，只能克隆字节。
    封面若要记住可替换的源路径，请走 pick_local_media（系统对话框）。
    """
    VIDEO_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    suffix = Path(filename).suffix.lower() or (".mp4" if kind == "video" else ".jpg")
    if kind == "video" and suffix not in VIDEO_EXTS:
        return {"ok": False, "error": f"不支持的视频格式: {suffix}（支持 {', '.join(VIDEO_EXTS)}）"}
    if kind == "cover" and suffix not in COVER_EXTS:
        return {"ok": False, "error": f"不支持的图片格式: {suffix}（支持 {', '.join(COVER_EXTS)}）"}
    stem = Path(filename).stem or kind
    # 去特殊字符，避免路径问题
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in stem)[:40] or kind
    out = VIDEO_UPLOAD_DIR / f"{safe}_{uuid.uuid4().hex[:8]}{suffix}"
    try:
        out.write_bytes(content)
    except Exception as e:
        return {"ok": False, "error": f"保存失败: {e}"}
    return {"ok": True, "file": str(out.resolve()), "name": out.name, "size": len(content)}


def pick_local_media(kind: str = "cover") -> dict:
    """系统文件对话框选本机文件，返回绝对路径（不复制、不进 _uploads）。

    用于封面等「写死路径、内容会反复覆盖更新」的场景。
    """
    kind = (kind or "cover").strip().lower()
    if kind not in ("video", "cover"):
        kind = "cover"
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as e:
        return {"ok": False, "error": f"无法打开系统文件框（缺 tkinter）: {e}"}

    if kind == "cover":
        title = "选择封面图（将记住源路径，不复制）"
        filetypes = [
            ("图片", "*.jpg *.jpeg *.png *.webp *.JPG *.JPEG *.PNG *.WEBP"),
            ("所有文件", "*.*"),
        ]
    else:
        title = "选择视频文件（将记住源路径，不复制）"
        filetypes = [
            ("视频", "*.mp4 *.mov *.mkv *.webm *.avi *.MP4 *.MOV"),
            ("所有文件", "*.*"),
        ]

    root = None
    try:
        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        path = filedialog.askopenfilename(title=title, filetypes=filetypes)
    except Exception as e:
        return {"ok": False, "error": f"打开文件对话框失败: {e}"}
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass

    if not path:
        return {"ok": False, "cancelled": True, "error": "已取消选择"}
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        return {"ok": False, "error": f"文件不存在: {p}"}
    suffix = p.suffix.lower()
    if kind == "cover" and suffix not in COVER_EXTS:
        return {"ok": False, "error": f"不支持的图片格式: {suffix}（支持 {', '.join(COVER_EXTS)}）"}
    if kind == "video" and suffix not in VIDEO_EXTS:
        return {"ok": False, "error": f"不支持的视频格式: {suffix}（支持 {', '.join(VIDEO_EXTS)}）"}
    try:
        size = p.stat().st_size
    except Exception:
        size = 0
    return {
        "ok": True,
        "file": str(p),
        "name": p.name,
        "size": size,
        "source": True,  # 标明是源路径，未克隆
    }


def video_config_path(video_file: Path) -> Path:
    """视频旁的同名 .json 即其配置（video.mp4 ↔ video.json）。"""
    return video_file.with_suffix(".json")


def load_video_config(video_file: Path) -> dict:
    p = video_config_path(video_file)
    try:
        if p.is_file():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def find_video_cover(video_file: Path, cfg_cover: str = "") -> str:
    """封面解析：json.cover 指定优先 → 名字-cover.* → 名字.* 图片。"""
    if cfg_cover:
        p = Path(cfg_cover)
        if p.is_file():
            return str(p)
    stem = video_file.stem
    for base in (f"{stem}-cover", stem):
        for ext in COVER_EXTS:
            p = video_file.parent / (base + ext)
            if p.is_file():
                return str(p)
    return ""


def _center_crop_ratio(img, ratio_w: int, ratio_h: int):
    """按目标宽高比对图片做居中裁剪（OpenCV BGR ndarray）。"""
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return img
    target = ratio_w / ratio_h
    current = w / h
    if current > target:
        new_w = max(1, int(round(h * target)))
        x0 = max(0, (w - new_w) // 2)
        return img[:, x0:x0 + new_w]
    new_h = max(1, int(round(w / target)))
    y0 = max(0, (h - new_h) // 2)
    return img[y0:y0 + new_h, :]


def adapt_video_covers(src: Path, stem: str, out_dir: Path | None = None) -> dict:
    """单张封面自动裁出竖屏 3:4 + 横屏 4:3，供抖音双封面 / 其他平台单封面使用。

    返回 {"source","portrait","landscape"}；失败时 portrait/landscape 可能为空。
    """
    out: dict[str, str] = {"source": str(src) if src else "", "portrait": "", "landscape": ""}
    if not src or not Path(src).is_file():
        return out
    src = Path(src)
    dest_dir = out_dir or src.parent
    dest_dir.mkdir(parents=True, exist_ok=True)
    portrait_path = dest_dir / f"{stem}-cover-portrait.jpg"
    landscape_path = dest_dir / f"{stem}-cover-landscape.jpg"
    try:
        import cv2  # 项目依赖 opencv-python
        img = cv2.imread(str(src))
        if img is None:
            # 源图可读性差时退回原图路径，避免阻断上传
            out["portrait"] = str(src)
            out["landscape"] = str(src)
            return out
        portrait = _center_crop_ratio(img, 3, 4)
        landscape = _center_crop_ratio(img, 4, 3)
        cv2.imwrite(str(portrait_path), portrait, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        cv2.imwrite(str(landscape_path), landscape, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if portrait_path.is_file():
            out["portrait"] = str(portrait_path)
        if landscape_path.is_file():
            out["landscape"] = str(landscape_path)
    except Exception:
        out["portrait"] = str(src)
        out["landscape"] = str(src)
    if not out["portrait"]:
        out["portrait"] = str(src)
    if not out["landscape"]:
        out["landscape"] = str(src)
    return out


def _strip_leading_project_name(desc: str, project: str) -> str:
    """去掉正文开头重复的项目名（及紧跟的分隔符）。"""
    if not project or not desc:
        return desc
    s = desc.lstrip()
    if s.lower().startswith(project.lower()):
        s = s[len(project) :].lstrip(" \t\r\n：:，,、-—_|/")
    return s


def normalize_video_meta(raw: dict) -> dict:
    """把外部配置（含 douyin_* 字段）归一成网页/CLI 用的 title/desc/tags/cover。

    - 作品标题只要 project_name（项目名），不用营销文案占 30 字
    - douyin_title/title 卖点并入正文
    - 正文开头不重复项目名（配置里常写成「xxx 让…」）
    """
    if not isinstance(raw, dict):
        return {"title": "", "desc": "", "tags": [], "cover": "", "schedule": ""}
    project = (raw.get("project_name") or raw.get("name") or "").strip()
    # 卖点优先读 douyin_title；不要用已归一成项目名的 title 再拼进正文
    marketing = (raw.get("douyin_title") or "").strip()
    if not marketing:
        maybe_title = (raw.get("title") or "").strip()
        if maybe_title and (not project or maybe_title.lower() != project.lower()):
            marketing = maybe_title
    if project and marketing and marketing.lower() == project.lower():
        marketing = ""
    title = project or marketing
    # 无项目名时标题即卖点，勿再把同一句拼进正文
    if not project and marketing and marketing == title:
        marketing = ""
    desc = raw.get("douyin_desc")
    if desc is None or str(desc).strip() == "":
        desc = raw.get("desc") or ""
    desc = desc if isinstance(desc, str) else str(desc or "")
    if project:
        desc = _strip_leading_project_name(desc, project)
    # 营销文案进正文（去重），不进作品标题
    if marketing and marketing not in desc:
        desc = f"{marketing}\n{desc}".strip() if desc else marketing
    if project:
        desc = _strip_leading_project_name(desc, project)
    tags = raw.get("douyin_tags")
    if tags is None:
        tags = raw.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip().lstrip("#") for t in tags.split(",") if t.strip()]
    elif isinstance(tags, list):
        tags = [str(t).strip().lstrip("#") for t in tags if str(t).strip()]
    else:
        tags = []
    cover = (raw.get("cover") or raw.get("cover_path") or raw.get("thumbnail") or "").strip()
    schedule = (raw.get("schedule") or "").strip()
    return {
        "title": title,
        "desc": desc,
        "tags": tags,
        "cover": cover,
        "schedule": schedule,
    }


def _validate_video_path(video_file: Path) -> str | None:
    """校验视频路径；允许约定目录外的绝对路径（临时上传场景）。"""
    video_file = Path(video_file)
    if not str(video_file).strip():
        return "视频路径不能为空"
    if not video_file.is_file():
        return f"视频文件不存在: {video_file}"
    if video_file.suffix.lower() not in VIDEO_EXTS:
        return f"不支持的视频格式: {video_file.suffix}（支持 {', '.join(VIDEO_EXTS)}）"
    return None


def apply_video_meta(video_file: Path, raw_meta: dict) -> dict:
    """把配置写到同名 json，并按单张封面生成横竖两种封面。"""
    video_file = Path(video_file)
    err = _validate_video_path(video_file)
    if err:
        return {"ok": False, "error": err}

    normalized = normalize_video_meta(raw_meta)
    if not normalized["title"]:
        return {"ok": False, "error": "配置缺少标题（douyin_title / title）"}

    # 封面：配置指定 → 目录自动配对
    cover_src = normalized["cover"]
    if cover_src and not Path(cover_src).is_file():
        return {"ok": False, "error": f"封面图片不存在: {cover_src}"}
    if not cover_src:
        cover_src = find_video_cover(video_file, "")
    variants = adapt_video_covers(Path(cover_src), video_file.stem, video_file.parent) if cover_src else {
        "source": "", "portrait": "", "landscape": ""
    }

    cfg = load_video_config(video_file)
    # 保留原始配置里的扩展字段（project_name 等），再覆盖发布用字段
    if isinstance(raw_meta, dict):
        for k, v in raw_meta.items():
            if k not in ("title", "desc", "tags", "cover", "schedule",
                         "douyin_title", "douyin_desc", "douyin_tags",
                         "cover_path", "thumbnail"):
                cfg[k] = v
    cfg["title"] = normalized["title"]
    cfg["desc"] = normalized["desc"]
    cfg["tags"] = normalized["tags"]
    cfg["schedule"] = normalized["schedule"]
    if variants.get("source"):
        cfg["cover"] = variants["source"]
    cfg["cover_portrait"] = variants.get("portrait") or ""
    cfg["cover_landscape"] = variants.get("landscape") or ""

    try:
        video_config_path(video_file).write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as e:
        return {"ok": False, "error": f"写入配置失败: {e}"}

    # 返回刷新后的单条视频信息（约定目录外的视频也构造一条）
    videos = [v for v in scan_videos() if Path(v["file"]).resolve() == video_file.resolve()]
    video_info = videos[0] if videos else {
        "file": str(video_file),
        "name": video_file.stem,
        "ext": video_file.suffix.lower(),
        "size_mb": round(video_file.stat().st_size / 1024 / 1024, 1) if video_file.is_file() else 0,
        "mtime": "",
        "title": normalized["title"],
        "desc": normalized["desc"],
        "tags": normalized["tags"],
        "schedule": normalized["schedule"],
        "cover_cfg": variants.get("source") or "",
        "cover": variants.get("source") or "",
        "cover_portrait": variants.get("portrait") or "",
        "cover_landscape": variants.get("landscape") or "",
        "has_json": video_config_path(video_file).is_file(),
    }
    return {
        "ok": True,
        "video": video_info,
        "covers": variants,
        "normalized": normalized,
    }


def scan_videos() -> list:
    """扫描约定目录下的视频，附带同名 json 配置与封面解析结果（新视频排前）。"""
    out: list[dict] = []
    if not VIDEOS_DIR.is_dir():
        return out
    files = [f for f in VIDEOS_DIR.iterdir()
             if f.is_file() and f.suffix.lower() in VIDEO_EXTS]
    try:
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception:
        pass
    for f in files:
        cfg = load_video_config(f)
        tags = cfg.get("tags") or []
        if isinstance(tags, str):
            tags = [t.strip().lstrip("#") for t in tags.split(",") if t.strip()]
        # 有 project_name 时强制标题=项目名、正文去重项目名前缀（兼容旧 json / 未点解析）
        if (cfg.get("project_name") or cfg.get("name") or "").strip():
            n = normalize_video_meta(cfg)
            cfg = {**cfg, "title": n["title"], "desc": n["desc"]}
            if n.get("tags"):
                tags = n["tags"]
        elif not (cfg.get("title") or "").strip() and (cfg.get("douyin_title") or "").strip():
            cfg = {**cfg, **normalize_video_meta(cfg)}
        try:
            size_mb = round(f.stat().st_size / 1024 / 1024, 1)
            mtime = datetime.fromtimestamp(f.stat().st_mtime).strftime("%m-%d %H:%M")
        except Exception:
            size_mb, mtime = 0, ""
        cfg_cover = (cfg.get("cover") or "").strip()
        cover = find_video_cover(f, cfg_cover)
        cover_portrait = (cfg.get("cover_portrait") or "").strip()
        cover_landscape = (cfg.get("cover_landscape") or "").strip()
        if cover_portrait and not Path(cover_portrait).is_file():
            cover_portrait = ""
        if cover_landscape and not Path(cover_landscape).is_file():
            cover_landscape = ""
        # 有源封面但还没生成横竖图时，扫描阶段懒生成一次
        if cover and (not cover_portrait or not cover_landscape):
            variants = adapt_video_covers(Path(cover), f.stem, f.parent)
            cover_portrait = variants.get("portrait") or cover_portrait or cover
            cover_landscape = variants.get("landscape") or cover_landscape or cover
        out.append({
            "file": str(f),
            "name": f.stem,
            "ext": f.suffix.lower(),
            "size_mb": size_mb,
            "mtime": mtime,
            "title": (cfg.get("title") or "").strip(),
            "desc": cfg.get("desc") or "",
            "tags": tags if isinstance(tags, list) else [],
            "schedule": (cfg.get("schedule") or "").strip(),
            "cover_cfg": cfg_cover,  # json 里显式指定的封面（可能为空）
            "cover": cover,  # 实际生效的源封面（含自动配对）
            "cover_portrait": cover_portrait or cover,
            "cover_landscape": cover_landscape or cover,
            "has_json": video_config_path(f).is_file(),
        })
    return out


def _bgm_choices() -> list:
    """读取 bgm_keywords.txt，返回去空白后的音乐名列表；文件不存在则给兜底预设。"""
    bgm_file = BASE_DIR / "bgm_keywords.txt"
    try:
        if bgm_file.is_file():
            choices = [ln.strip() for ln in bgm_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if choices:
                return choices
    except Exception:
        pass
    return ["儿童轻音乐", "国风 轻音乐", "古风 钢琴", "儿童 儿歌", "治愈 纯音乐"]


def validate_schedule(schedule: str) -> tuple[bool, str]:
    """校验定时发布时间字符串（格式 YYYY-MM-DD HH:MM）。

    返回 (ok, msg)：
    - ok=True  → msg 为空，时间合法（晚于当前且距当前 ≥2 小时，满足快手/抖音/小红书约束）。
    - ok=False → msg 为清晰的中文错误，可直接展示给用户。
    """
    try:
        dt = datetime.strptime(schedule, "%Y-%m-%d %H:%M")
    except Exception:
        return False, "发布时间格式应为 YYYY-MM-DD HH:MM（例如 2026-08-25 19:30）"
    now = datetime.now()
    if dt <= now:
        return False, f"发布时间 {schedule} 已过期/早于当前，请填写未来的时间"
    lead = now + timedelta(hours=2)
    if dt <= lead:
        return False, (f"发布时间 {schedule} 距当前不足 2 小时，平台要求定时发布必须晚于当前 ≥2 小时。"
                       f"请改为 {lead.strftime('%Y-%m-%d %H:%M')} 之后（如次日 19:30）。")
    return True, ""


def default_schedule() -> str:
    """返回默认发布时间：优先当天 19:30，若不足 2 小时则自动顺延到次日 19:30。"""
    now = datetime.now()
    target = now.replace(hour=19, minute=30, second=0, microsecond=0)
    if target <= now + timedelta(hours=2):
        target += timedelta(days=1)
    return target.strftime("%Y-%m-%d %H:%M")


def get_defaults() -> dict:
    """返回推荐的默认 BGM 与发布时间：
    - BGM：从 bgm_keywords.txt 中随机选一行；文件不存在则给兜底。
    - 发布时间：当天 19:30，若距当前不足 2 小时则自动顺延到次日 19:30（平台定时发布硬约束）。
    """
    presets = _bgm_choices()
    bgm = random.choice(presets)
    schedule = default_schedule()
    return {"bgm": bgm, "schedule": schedule, "bgm_presets": presets}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def log_message(self, *args):  # 静默默认访问日志
        return

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._serve_file(BASE_DIR / "index.html", "text/html; charset=utf-8")
            return
        if path == "/api/config":
            self._send_json(200, {
                "cdp_url": DEFAULT_CDP_URL,
                "account": DEFAULT_ACCOUNT,
                "platforms": ["抖音", "快手", "小红书"],
            })
            return
        if path == "/api/cdp":
            ok = _check_cdp(DEFAULT_CDP_URL)
            self._send_json(200, {"reachable": ok})
            return
        if path.startswith("/api/preview/"):
            tid = path.rsplit("/", 1)[-1]
            p = PREVIEW_DIR / f"{tid}.png"
            if p.exists():
                self._send_file(p, "image/png")
            else:
                self._send_json(404, {"error": "preview not found"})
            return
        if path.startswith("/api/img"):
            q = parse_qs(parsed.query)
            pstr = (q.get("path") or [""])[0]
            self._serve_img(pstr)
            return
        if path.startswith("/api/stream/"):
            tid = path.rsplit("/", 1)[-1]
            self._stream(tid)
            return
        if path.startswith("/api/status/"):
            tid = path.rsplit("/", 1)[-1]
            self._status(tid)
            return
        if path.startswith("/api/open"):
            q = parse_qs(parsed.query)
            p = (q.get("path") or [""])[0]
            self._send_json(200, open_directory(p))
            return
        if path == "/api/tasks":
            self._send_json(200, {
                "tasks": list_recent_tasks(),
                "recent_days": TASK_LIST_RECENT_DAYS,
            })
            return
        if path == "/api/defaults":
            self._send_json(200, get_defaults())
            return
        if path == "/api/videos":
            self._send_json(200, {"videos": scan_videos()})
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/pick-media":
            # 系统对话框选本机文件 → 回填源绝对路径（不复制到 _uploads）
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                payload = {}
            kind = (payload.get("kind") or (parse_qs(parsed.query).get("kind") or ["cover"])[0]).strip().lower()
            result = pick_local_media(kind)
            # 取消选择用 200 + cancelled，避免前端当硬错误
            code = 200 if result.get("ok") or result.get("cancelled") else 400
            self._send_json(code, result)
            return
        if path == "/api/upload-media":
            # 网页 <input type=file> 选中后上传到本地，回填绝对路径给 Playwright 使用
            # 封面请优先走 /api/pick-media，避免克隆临时文件
            kind = (parse_qs(parsed.query).get("kind") or ["video"])[0].strip().lower()
            if kind not in ("video", "cover"):
                kind = "video"
            content, filename, err = _parse_multipart_file(self)
            if err:
                self._send_json(400, {"ok": False, "error": err})
                return
            result = save_uploaded_media(content, filename, kind=kind)
            self._send_json(200 if result.get("ok") else 400, result)
            return
        if path == "/api/launch-chrome":
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
            except Exception as e:
                self._send_json(400, {"error": f"请求体解析失败: {e}"})
                return
            cdp_url = (payload.get("cdp_url") or DEFAULT_CDP_URL).strip() or DEFAULT_CDP_URL
            result = launch_chrome(cdp_url)
            self._send_json(200, result)
            return
        if path == "/api/prepare":
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
            except Exception as e:
                self._send_json(400, {"ok": False, "errors": [f"请求体解析失败: {e}"]})
                return
            raw_json = payload.get("json") or ""
            if not raw_json.strip():
                self._send_json(400, {"ok": False, "errors": ["json 字段不能为空"]})
                return
            result = prepare_source_json(raw_json)
            self._send_json(200, result)
            return
        if path == "/api/tasks":
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
            except Exception as e:
                self._send_json(400, {"error": f"请求体解析失败: {e}"})
                return
            item = payload.get("item")
            if not isinstance(item, dict):
                self._send_json(400, {"ok": False, "error": "item 必须是对象"})
                return
            save_task(item)
            self._send_json(200, {"ok": True})
            return
        if path == "/api/video-config":
            # 视频配置读写闭环：网页编辑 → 写回同名 json（保留 json 里其他自定义字段）
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
            except Exception as e:
                self._send_json(400, {"error": f"请求体解析失败: {e}"})
                return
            vf = Path((payload.get("file") or "").strip())
            verr = _validate_video_path(vf)
            if verr:
                self._send_json(400, {"error": verr})
                return
            vf = vf.resolve()
            title = (payload.get("title") or "").strip()
            if not title:
                self._send_json(400, {"error": "title 不能为空"})
                return
            cfg = load_video_config(vf)  # 合并保存，不丢 json 里的自定义字段
            cfg["title"] = title
            cfg["desc"] = payload.get("desc") or ""
            tags = payload.get("tags")
            cfg["tags"] = tags if isinstance(tags, list) else []
            cfg["schedule"] = (payload.get("schedule") or "").strip()
            cover = (payload.get("cover") or "").strip()
            if cover:
                cfg["cover"] = cover
                variants = adapt_video_covers(Path(cover), vf.stem, vf.parent)
                cfg["cover_portrait"] = variants.get("portrait") or ""
                cfg["cover_landscape"] = variants.get("landscape") or ""
            elif "cover" in cfg:
                cfg.pop("cover")  # 网页上清空封面 → 回退同名封面自动配对
                cfg.pop("cover_portrait", None)
                cfg.pop("cover_landscape", None)
            try:
                video_config_path(vf).write_text(
                    json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            except Exception as e:
                self._send_json(500, {"error": f"写入配置失败: {e}"})
                return
            self._send_json(200, {
                "ok": True,
                "cover_portrait": cfg.get("cover_portrait") or "",
                "cover_landscape": cfg.get("cover_landscape") or "",
            })
            return
        if path == "/api/video-apply-meta":
            # 粘贴外部配置 JSON（douyin_title/tags/desc…）→ 写入同名 json + 横竖封面
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
            except Exception as e:
                self._send_json(400, {"ok": False, "error": f"请求体解析失败: {e}"})
                return
            meta = payload.get("meta")
            if meta is None and isinstance(payload.get("json"), str):
                try:
                    meta = json.loads(payload["json"])
                except Exception as e:
                    self._send_json(400, {"ok": False, "error": f"json 字段不是合法 JSON: {e}"})
                    return
            if not isinstance(meta, dict):
                self._send_json(400, {"ok": False, "error": "meta 必须是对象（或提供 json 字符串）"})
                return
            file_s = (payload.get("file") or "").strip()
            if not file_s:
                videos = scan_videos()
                if len(videos) == 1:
                    file_s = videos[0]["file"]
                elif not videos:
                    self._send_json(400, {"ok": False, "error": f"约定目录 {VIDEOS_DIR} 里没有视频"})
                    return
                else:
                    self._send_json(400, {"ok": False, "error": "目录有多个视频，请指定 file"})
                    return
            result = apply_video_meta(Path(file_s), meta)
            self._send_json(200 if result.get("ok") else 400, result)
            return
        if path == "/api/run":
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
            except Exception as e:
                self._send_json(400, {"error": f"请求体解析失败: {e}"})
                return
            platform_cn = payload.get("platform") or ""
            platform = PLATFORM_MAP.get(platform_cn)
            if not platform:
                self._send_json(400, {"error": f"不支持的平台: {platform_cn}"})
                return
            task = payload.get("task") or {}
            account = (payload.get("account") or DEFAULT_ACCOUNT).strip() or DEFAULT_ACCOUNT
            cdp_url = (payload.get("cdp_url") or DEFAULT_CDP_URL).strip() or DEFAULT_CDP_URL
            # 预览模式（默认）：publish 不为真则停在发布前，由用户手动点发布
            publish = bool(payload.get("publish"))
            # CDP 不可达时自动拉起带调试端口的 Chrome。
            # launch_chrome 会自动避开 Windows 端口排除区间，并验证端口真的就绪；
            # 失败就把原因直接返回前端，不再让上传器撞上莫名其妙的 ECONNREFUSED。
            if not _check_cdp(cdp_url):
                res = launch_chrome(cdp_url)
                if not res.get("ok"):
                    self._send_json(500, {
                        "error": res.get("error") or "Chrome 调试端口启动失败",
                        "cdp_url": cdp_url,
                    })
                    return
                cdp_url = res.get("cdp_url") or cdp_url
            tid, err = run_task(platform, task, account, cdp_url, publish=publish)
            if err:
                self._send_json(400, {"error": err})
                return
            self._send_json(200, {"task_id": tid, "platform": platform})
            return
        self._send_json(404, {"error": "not found"})

    # ---- helpers ----
    def _serve_file(self, p: Path, ctype: str):
        if not p.exists():
            self._send_json(404, {"error": "index.html 不存在"})
            return
        self._send_file(p, ctype)

    def _send_file(self, p: Path, ctype: str):
        data = p.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        # 关键：封面/字卡图每次重新生成后文件名不变，必须禁缓存，
        # 否则浏览器会一直显示第一次生成的旧图（看起来像"每次同一张"）。
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(data)

    def _serve_img(self, pstr: str):
        p = Path(pstr)
        if not p.is_file():
            self._send_json(404, {"error": "图片不存在"})
            return
        ok_root = False
        try:
            resolved = p.resolve()
            for root in ALLOWED_IMG_ROOTS:
                if resolved.is_relative_to(root.resolve()):
                    ok_root = True
                    break
        except Exception:
            ok_root = False
        if not ok_root:
            self._send_json(403, {"error": "不在允许的素材目录内"})
            return
        self._send_file(resolved, "image/png" if resolved.suffix.lower() == ".png" else "image/jpeg")

    def _stream(self, tid: str):
        with tasks_lock:
            t = tasks.get(tid)
        if t is None:
            self._send_json(404, {"error": "任务不存在"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(b"\n")
        idx = 0
        preview_sent = False
        try:
            while True:
                with t.lock:
                    new_logs = t.logs[idx:]
                    idx = len(t.logs)
                    status = t.status
                    done = t.done
                    rc = t.returncode
                    preview = t.preview
                for line in new_logs:
                    self._sse({"type": "log", "line": line})
                if preview and not preview_sent:
                    self._sse({"type": "preview", "url": preview})
                    preview_sent = True
                if done:
                    self._sse({"type": "done", "returncode": rc, "status": status})
                    break
                time.sleep(0.4)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _status(self, tid: str):
        # 优先内存，其次持久化文件
        with tasks_lock:
            t = tasks.get(tid)
        if t is not None:
            with t.lock:
                obj = {
                    "task_id": t.task_id,
                    "platform": t.platform,
                    "label": t.label,
                    "status": t.status,
                    "done": t.done,
                    "returncode": t.returncode,
                    "preview": t.preview,
                    "logs": t.logs[-50:],
                }
            self._send_json(200, obj)
            return
        p = PREVIEW_DIR / f"{tid}.json"
        if p.exists():
            self._send_file(p, "application/json; charset=utf-8")
            return
        self._send_json(404, {"error": "任务不存在"})

    def _sse(self, obj: dict):
        try:
            self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.flush()
        except Exception:
            raise BrokenPipeError


def _check_cdp(cdp_url: str) -> bool:
    # 轻量探测：用 urllib 访问 /json/version
    try:
        import urllib.request
        u = cdp_url.rstrip("/") + "/json/version"
        req = urllib.request.Request(u, method="GET")
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def is_port_bindable(port: int) -> bool:
    """探测本机能否绑定该端口。

    Windows 会把成段端口划入“排除范围”（netsh interface ipv4 show excludedportrange）
    留给 Hyper-V/Docker/WSL。落在区间内的端口任何程序都 bind 不了，Chrome 会静默
    放弃开启 DevTools。这里直接试绑一次，能提前识别并避开这类端口。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def pick_cdp_port(preferred: int | None = None) -> int | None:
    """挑一个当前可绑定的 CDP 端口；全都不可用时返回 None。"""
    ordered: list[int] = []
    if preferred:
        ordered.append(int(preferred))
    ordered.extend(CDP_PORT_CANDIDATES)
    seen: set[int] = set()
    for p in ordered:
        if p in seen:
            continue
        seen.add(p)
        if is_port_bindable(p):
            return p
    return None


# Chrome 可执行文件候选路径（优先 64 位）
CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]
# CDP 启动时使用的独立用户数据目录（不能与默认 Chrome 同时占用）
CDP_PROFILE_DIR = r"C:\ksprofile_live"


def find_chrome() -> str | None:
    for p in CHROME_CANDIDATES:
        if os.path.isfile(p):
            return p
    return None


def kill_stale_cdp_chrome() -> int:
    """结束占用 CDP_PROFILE_DIR 的残留 Chrome 实例，返回被结束的进程数。

    必要性：Chrome 对同一个 user-data-dir 有进程单例锁。如果之前遗留的实例还占着
    该 profile（常见于上一次调试端口没起来、实例却留下了），新启动的 Chrome 会被
    它接管并**静默忽略** --remote-debugging-port，导致端口永远开不出来。

    安全边界：只匹配命令行里含该独立 profile 目录名的 chrome.exe，
    绝不会碰用户默认 profile 的日常浏览窗口。
    """
    if os.name != "nt":
        return 0
    tag = Path(CDP_PROFILE_DIR).name or CDP_PROFILE_DIR
    if not tag:
        return 0
    ps = (
        "$tag = '%s'\n"
        "$procs = Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" "
        "-ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like \"*$tag*\" }\n"
        "foreach ($p in $procs) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }\n"
        "($procs | Measure-Object).Count\n"
    ) % tag
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=40,
        )
        first = (out.stdout or "").strip().splitlines()
        return int(first[0]) if first and first[0].strip().isdigit() else 0
    except Exception:
        return 0


def launch_chrome(cdp_url: str = DEFAULT_CDP_URL) -> dict:
    """启动一个带 CDP 的 Chrome 实例，并确认调试端口真的可用。

    要点：
    1) 端口要先探测可绑定性，避开 Windows 端口排除区间（否则 Chrome 静默不开 DevTools）；
    2) Chrome 只在 stderr 报告 CDP 失败原因，必须落盘，不能丢进 DEVNULL；
    3) 启动后轮询验证 /json/version，未就绪就明确报错，不要让上层撞到 ECONNREFUSED。
    """
    chrome = find_chrome()
    if not chrome:
        return {"ok": False, "error": "未找到 chrome.exe，请确认已安装 Google Chrome"}
    preferred = 9500
    try:
        preferred = int(urlparse(cdp_url).port or 9500)
    except Exception:
        pass
    port = pick_cdp_port(preferred)
    if port is None:
        return {
            "ok": False,
            "error": ("没有可用的调试端口。Windows 可能把端口段划入了排除区间，"
                      "可执行 netsh interface ipv4 show excludedportrange protocol=tcp 查看。"),
        }
    # 先清掉占用同一 profile 的残留实例，否则新 Chrome 会被它接管、
    # --remote-debugging-port 被静默忽略，调试端口永远开不出来。
    killed = kill_stale_cdp_chrome()
    if killed:
        time.sleep(2)  # 等进程完全退出、profile 锁释放
    # 避免子进程继承 venv 环境变量
    env = dict(os.environ)
    for k in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONSTARTUP", "PYTHONHOME",
              "PYTHONNOUSERSITE", "UV_PYTHON", "PYTHONVERBOSE"):
        env.pop(k, None)
    cmd = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={CDP_PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    err_log = BASE_DIR / "chrome_launch.log"
    try:
        # 关键：stderr 必须落盘。Chrome 只在 stderr 里说明 CDP 为何没起来。
        fh = open(err_log, "ab")
    except Exception:
        fh = subprocess.DEVNULL
    try:
        subprocess.Popen(cmd, env=env, stdout=fh, stderr=fh,
                         creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    except Exception as e:
        if fh is not subprocess.DEVNULL:
            try:
                fh.close()
            except Exception:
                pass
        return {"ok": False, "error": f"启动 Chrome 失败: {e}"}
    actual = f"http://127.0.0.1:{port}"
    for _ in range(30):  # 最多等 15 秒
        if _check_cdp(actual):
            if fh is not subprocess.DEVNULL:
                try:
                    fh.close()
                except Exception:
                    pass
            note = "" if port == preferred else f"（原端口 {preferred} 不可用，已改用 {port}）"
            return {"ok": True, "cdp_url": actual,
                    "msg": f"Chrome 调试端口已就绪: {actual}{note}"}
        time.sleep(0.5)
    if fh is not subprocess.DEVNULL:
        try:
            fh.close()
        except Exception:
            pass
    return {"ok": False, "cdp_url": actual,
            "error": f"Chrome 已启动，但调试端口 {port} 未就绪，详见日志 {err_log}"}


def main():
    port = int(os.environ.get("WEB_RUNNER_PORT", "5410"))
    # 允许端口复用，避免上一次实例残留的 TIME_WAIT 套接字导致“地址已在使用”而启动失败
    ThreadingHTTPServer.allow_reuse_address = True
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    except OSError as exc:
        # 端口被占用是最常见的启动失败原因，这里给出明确、可操作的提示，
        # 避免只抛一串看不懂的异常然后静默退出。
        print(f"[错误] 无法监听端口 {port}：{exc}", flush=True)
        print(
            f"[提示] 端口 {port} 可能被其他程序占用。"
            f"请在命令行执行 netstat -ano | findstr :{port} 找到占用进程，"
            f"再用 taskkill /pid <PID> /f 结束后重试。",
            flush=True,
        )
        sys.exit(1)
    print(f"图文上传控制台已启动: http://127.0.0.1:{port}", flush=True)
    print(f"BASE_DIR = {BASE_DIR}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
