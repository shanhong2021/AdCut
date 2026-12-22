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


def _progress_seconds(key: str, val: str) -> float | None:
    try:
        if key in ("out_time_us", "out_time_ms"):
            # ffmpeg 历史上 out_time_ms 实际输出的也是微秒
            return int(val) / 1_000_000.0
        if key == "out_time":
            h, m, s = val.split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)
    except (ValueError, AttributeError):
        return None
    return None


def run_ffmpeg_progress(args: list[str], total: float, on_progress) -> None:
    """执行 ffmpeg 并解析 -progress 输出，按 out_time/total 回调 0..1（仅在单调变化时回调）。"""
    import tempfile

    cmd = [get_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
           "-progress", "pipe:1", *args]
    last = -1.0
    with tempfile.TemporaryFile() as errf:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf)
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key not in ("out_time_us", "out_time_ms", "out_time"):
                continue
            sec = _progress_seconds(key, val)
            if sec is None or total <= 0 or on_progress is None:
                continue
            frac = min(1.0, max(0.0, sec / total))
            if frac > last + 1e-4:
                last = frac
                on_progress(frac)
        rc = proc.wait()
        if rc != 0:
            errf.seek(0)
            tail = errf.read().decode("utf-8", "replace").strip()[-500:]
            raise RuntimeError(f"ffmpeg 处理失败: {tail}")
    if on_progress is not None:
        on_progress(1.0)
