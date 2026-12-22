"""ffmpeg 二进制定位与基础调用封装。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

_FFMPEG: str | None = None


def set_ffmpeg(path: str | Path) -> None:
    global _FFMPEG
    p = str(path)
    if not Path(p).is_file():
        raise FileNotFoundError(f"找不到 ffmpeg: {p}")
    _FFMPEG = p


def get_ffmpeg() -> str:
    """优先使用用户指定 / PATH 中的 ffmpeg，否则回退到 imageio-ffmpeg 自带二进制。"""
    global _FFMPEG
    if _FFMPEG:
        return _FFMPEG
    env = os.environ.get("ADCUT_FFMPEG")
    if env and Path(env).is_file():
        _FFMPEG = env
        return _FFMPEG
    which = shutil.which("ffmpeg")
    if which:
        _FFMPEG = which
        return _FFMPEG
    try:
        import imageio_ffmpeg

        _FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
        return _FFMPEG
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(
            "未找到 ffmpeg。请安装 imageio-ffmpeg，或将 ffmpeg.exe 放到 PATH 中。"
        ) from exc


def probe(path: str | Path) -> dict:
    """用 ffprobe 或 ffmpeg -i 获取时长、流信息。"""
    exe = get_ffmpeg()
    probe_exe = shutil.which("ffprobe")
    if probe_exe is None:
        cand = Path(exe).with_name("ffprobe.exe")
        if cand.is_file():
            probe_exe = str(cand)
    if probe_exe:
        import json

        out = subprocess.check_output(
            [probe_exe, "-v", "error", "-show_format", "-show_streams",
             "-of", "json", str(path)],
            text=True, encoding="utf-8", errors="replace",
        )
        return json.loads(out)

    # 没有 ffprobe 时退化为解析 ffmpeg -i 的 stderr
    proc = subprocess.run([exe, "-hide_banner", "-i", str(path)],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    info = {"format": {"duration": "0"}, "streams": []}
    import re

    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", proc.stderr)
    if m:
        info["format"]["duration"] = str(
            int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        )
    for line in proc.stderr.splitlines():
        if "Stream #" in line and "Video:" in line:
            info["streams"].append({"codec_type": "video", "raw": line.strip()})
        elif "Stream #" in line and "Audio:" in line:
            info["streams"].append({"codec_type": "audio", "raw": line.strip()})
    return info


def duration(path: str | Path) -> float:
    info = probe(path)
    try:
        return float(info.get("format", {}).get("duration", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def run_ffmpeg(args: list[str], capture: bool = False, check: bool = True) -> subprocess.CompletedProcess:
    cmd = [get_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", *args]
    if capture:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check)
    return subprocess.run(cmd, check=check)
