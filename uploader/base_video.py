from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path


class BaseVideoUploader:
    SUPPORTED_VIDEO_EXTENSIONS = {
        ".mp4",
        ".mov",
        ".avi",
        ".mkv",
        ".m4v",
        ".webm",
        ".flv",
        ".wmv",
    }
    SUPPORTED_IMAGE_EXTENSIONS = {
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".bmp",
    }
    MIN_SCHEDULE_LEAD_TIME = timedelta(hours=2)

    # 抖音创作者后台对 HEVC/AV1 等常直接「上传失败」；上传前尽量转成 H.264
    DOUYIN_RISKY_VIDEO_CODECS = {"hevc", "h265", "av1", "vp9", "mpeg4", "mpeg2video"}

    @classmethod
    def validate_video_file(cls, file_path: str | Path) -> Path:
        path = Path(file_path).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"视频文件不存在: {path}")
        if not path.is_file():
            raise ValueError(f"视频路径不是文件: {path}")
        if path.suffix.lower() not in cls.SUPPORTED_VIDEO_EXTENSIONS:
            raise ValueError(
                f"不支持的视频格式: {path.suffix}，当前支持: {', '.join(sorted(cls.SUPPORTED_VIDEO_EXTENSIONS))}"
            )

        return path

    @classmethod
    def probe_video_stream(cls, path: Path) -> dict:
        """返回主视频流关键字段；ffprobe 不可用时返回空 dict。"""
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            return {}
        try:
            proc = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=codec_name,pix_fmt,color_range,profile,width,height",
                    "-of",
                    "json",
                    str(path),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0:
                return {}
            data = json.loads(proc.stdout or "{}")
            streams = data.get("streams") or []
            if not streams:
                return {}
            s = streams[0] or {}
            return {
                "codec": (s.get("codec_name") or "").strip().lower(),
                "pix_fmt": (s.get("pix_fmt") or "").strip().lower(),
                "color_range": (s.get("color_range") or "").strip().lower(),
                "profile": (s.get("profile") or "").strip(),
                "width": s.get("width"),
                "height": s.get("height"),
            }
        except Exception:
            return {}

    @classmethod
    def probe_video_codec(cls, path: Path) -> str | None:
        """返回主视频流 codec_name（小写）；ffprobe 不可用时返回 None。"""
        info = cls.probe_video_stream(path)
        return info.get("codec") or None

    @classmethod
    def needs_douyin_transcode(cls, path: Path) -> bool:
        """抖音创作者页对 HEVC / yuvj420p(jpeg range) 等常卡 0% 后「上传失败」。"""
        info = cls.probe_video_stream(path)
        codec = info.get("codec") or ""
        pix = info.get("pix_fmt") or ""
        if codec and codec not in ("h264", "avc1"):
            return True
        if pix in {"yuvj420p", "yuvj422p", "yuvj444p"}:
            return True
        if (info.get("color_range") or "") in {"pc", "jpeg"}:
            return True
        return False

    @classmethod
    def neutralize_mp4_colr(cls, file_path: str | Path) -> Path:
        """把 MP4 里的 `colr`（尤其 ICC `prof`）改成同尺寸 `free`。

        抖音前端 lib-local-video-sdk 解析带 ICC colr 的 avc1 会 RangeError，
        页面一直停在「文件解析中 0%」。原地改 fourcc，不动 stco 偏移。
        """
        path = Path(file_path).expanduser().resolve()
        if path.suffix.lower() != ".mp4" or not path.is_file():
            return path
        raw = bytearray(path.read_bytes())
        n = len(raw)
        count = 0
        i = 0
        while i + 8 <= n:
            if bytes(raw[i + 4 : i + 8]) == b"colr":
                size = int.from_bytes(raw[i : i + 4], "big")
                if 8 <= size <= n - i:
                    raw[i + 4 : i + 8] = b"free"
                    count += 1
                    i += size
                    continue
            i += 1
        if not count:
            return path
        if path.stem.endswith("-nocolr"):
            out = path
        else:
            out = path.with_name(f"{path.stem}-nocolr{path.suffix}")
        out.write_bytes(raw)
        return out

    @classmethod
    def ensure_h264_mp4(cls, file_path: str | Path, *, force: bool = False) -> Path:
        """若视频不适合抖音上传，转成同目录 *-h264.mp4（H.264 + yuv420p tv range）。

        - 已是安全格式且非 force：仍会去掉危险的 colr/ICC 后再返回
        - 无 ffmpeg/ffprobe：原样返回（调用方仍可走原文件）
        """
        path = cls.validate_video_file(file_path)
        if not force and not cls.needs_douyin_transcode(path):
            return cls.neutralize_mp4_colr(path)

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return cls.neutralize_mp4_colr(path)

        out = path.with_name(f"{path.stem}-h264.mp4")
        # 已有同名转码产物且比源文件新、且已兼容：直接复用
        if (
            not force
            and out.exists()
            and out.stat().st_mtime >= path.stat().st_mtime
            and not cls.needs_douyin_transcode(out)
        ):
            return cls.neutralize_mp4_colr(out)

        info = cls.probe_video_stream(path)
        cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(path),
            "-vf",
            "format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-color_range",
            "tv",
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(out),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
        if proc.returncode != 0 or not out.exists():
            err = (proc.stderr or proc.stdout or "").strip()[-500:]
            raise RuntimeError(
                f"视频转抖音兼容格式失败（codec={info.get('codec')} pix={info.get('pix_fmt')}）: {err}"
            )
        return cls.neutralize_mp4_colr(out)

    @classmethod
    def validate_image_file(cls, file_path: str | Path) -> Path:
        path = Path(file_path).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"图片文件不存在: {path}")
        if not path.is_file():
            raise ValueError(f"图片路径不是文件: {path}")
        if path.suffix.lower() not in cls.SUPPORTED_IMAGE_EXTENSIONS:
            raise ValueError(
                f"不支持的图片格式: {path.suffix}，当前支持: {', '.join(sorted(cls.SUPPORTED_IMAGE_EXTENSIONS))}"
            )
        return path

    @classmethod
    def validate_publish_date(cls, publish_date: datetime | int | None) -> datetime | int:
        if publish_date in (None, 0):
            return 0

        if not isinstance(publish_date, datetime):
            raise TypeError("publish_date 必须是 datetime 类型或 0")

        now = datetime.now(tz=publish_date.tzinfo) if publish_date.tzinfo else datetime.now()
        if publish_date <= now:
            raise ValueError("定时发布时间必须晚于当前时间")

        min_publish_time = now + cls.MIN_SCHEDULE_LEAD_TIME
        if publish_date <= min_publish_time:
            raise ValueError("定时发布时间必须大于当前时间 2 小时")

        return publish_date
