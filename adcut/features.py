"""从视频中提取低开销的多模态信号（画面 + 音频），统一到固定时间网格。

只依赖 numpy 与 ffmpeg，解码分辨率极低（默认 128x72 @ 2fps），
一部 45 分钟剧集通常 3~10 秒即可完成特征提取。
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
import numpy as np

from .ffmpeg_utils import get_ffmpeg


@dataclass
class Features:
    duration: float
    step: float                       # 决策网格步长（秒），默认 0.5
    n: int                            # 网格点数
    # 画面特征（长度 n）
    luma: np.ndarray
    dark: np.ndarray
    sat: np.ndarray
    edge: np.ndarray
    diff: np.ndarray
    black: np.ndarray                 # bool
    dhash: np.ndarray                 # uint64，长度 n
    # 音频特征（长度 n）
    db: np.ndarray                    # dBFS，-90 表示静音/无音轨
    silence: np.ndarray               # bool
    zcr: np.ndarray
    centroid: np.ndarray
    db_std: np.ndarray
    # 辅助
    has_audio: bool = True
    extra: dict = field(default_factory=dict)


def _grid_from_frames(
    path: str, fps: float, width: int, height: int, step: float, duration: float
) -> tuple[dict[str, np.ndarray], np.ndarray]:
    """解码低分辨率 RGB 帧并聚合成网格特征。"""
    n = max(1, int(np.ceil(duration / step)))
    vf = f"fps={fps},scale={width}:{height}:flags=area"
    cmd = [
        get_ffmpeg(), "-hide_banner", "-loglevel", "error",
        "-i", str(path), "-an", "-sn", "-dn",
        "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError("视频解码失败: " + proc.stderr.decode("utf-8", "replace")[-500:])

    frame_bytes = width * height * 3
    raw = np.frombuffer(proc.stdout, dtype=np.uint8)
    usable = (len(raw) // frame_bytes) * frame_bytes
    frames = raw[:usable].reshape(-1, height, width, 3)
    if len(frames) == 0:
        raise RuntimeError("未能从视频中解码出画面帧")

    r = frames[..., 0].astype(np.float32)
    g = frames[..., 1].astype(np.float32)
    b = frames[..., 2].astype(np.float32)
    gray = 0.299 * r + 0.587 * g + 0.114 * b
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    sat = np.where(mx > 1.0, (mx - mn) / np.maximum(mx, 1.0), 0.0).mean(axis=(1, 2))

    # 梯度边缘密度（无需 cv2）
    gx = np.abs(np.diff(gray, axis=2)).mean(axis=(1, 2))
    gy = np.abs(np.diff(gray, axis=1)).mean(axis=(1, 2))
    edge = (gx + gy) * 0.5
    luma = gray.mean(axis=(1, 2))
    dark = (gray < 28.0).mean(axis=(1, 2))
    diff = np.zeros(len(frames), dtype=np.float32)
    diff[1:] = np.abs(gray[1:] - gray[:-1]).mean(axis=(1, 2))

    # dHash：8x8 差分哈希，压成 uint64
    ys = np.linspace(0, height - 1, 8).astype(int)
    xs = np.linspace(0, width - 1, 9).astype(int)
    small = gray[:, ys][:, :, xs]
    bits = (small[:, :, 1:] > small[:, :, :-1]).reshape(len(frames), 64)
    powers = (1 << np.arange(64, dtype=np.uint64))
    dhash = (bits.astype(np.uint64) * powers).sum(axis=1, dtype=np.uint64)

    frame_times = (np.arange(len(frames)) + 0.5) / fps
    grid_idx = np.clip((frame_times / step).astype(int), 0, n - 1)

    def agg(arr: np.ndarray, method: str = "mean") -> np.ndarray:
        out = np.zeros(n, dtype=np.float32)
        cnt = np.zeros(n, dtype=np.float32)
        np.add.at(out, grid_idx, arr)
        np.add.at(cnt, grid_idx, 1.0)
        out = np.divide(out, cnt, out=np.zeros(n, dtype=np.float32), where=cnt > 0)
        if method == "max":
            mx_arr = np.full(n, -1e9, dtype=np.float32)
            np.maximum.at(mx_arr, grid_idx, arr)
            out = np.where(cnt > 0, mx_arr, out)
        return out

    # 画框/画中画广告特征：边缘条带变化 / 中心画面变化。
    # 全屏正片两者接近（≈1），带固定金色画框的广告边缘几乎不动（≈0.3~0.5）。
    by, bx = max(3, height // 9), max(3, width // 20)
    bmask = np.ones((height, width), dtype=bool)
    bmask[by:height - by, bx:width - bx] = False
    border_px = gray[:, bmask]
    center_px = gray[:, by:height - by, bx:width - bx].reshape(len(frames), -1)
    bd = np.abs(np.diff(border_px, axis=0)).mean(axis=1)
    cd = np.abs(np.diff(center_px, axis=0)).mean(axis=1)
    border_ratio = np.concatenate([[bd[0] / (cd[0] + 0.5)], bd / (cd + 0.5)])
    cd = np.concatenate([[cd[0]], cd])

    feats = {
        "luma": agg(luma),
        "dark": agg(dark),
        "sat": agg(sat),
        "edge": agg(edge),
        "diff": agg(diff, "max"),
        "black_rate": agg((luma < 22.0) | (dark > 0.85)),
        "border_ratio": agg(border_ratio),
        "center_diff": agg(cd),
    }
    # 网格点取该格中间帧的 dHash
    dgrid = np.zeros(n, dtype=np.uint64)
    for i in range(n):
        sel = np.where(grid_idx == i)[0]
        if len(sel):
            dgrid[i] = dhash[sel[len(sel) // 2]]
    return feats, dgrid


def _grid_from_audio(
    path: str, step: float, n: int, sample_rate: int = 8000
) -> dict[str, np.ndarray] | None:
    """解码 8kHz 单声道 PCM 并计算能量/静音/过零率/频谱质心。"""
    cmd = [
        get_ffmpeg(), "-hide_banner", "-loglevel", "error",
        "-i", str(path), "-vn", "-sn", "-dn", "-map", "0:a:0?",
        "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "pipe:1",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0 or len(proc.stdout) < sample_rate // 4:
        return None
    x = np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    win = int(sample_rate * 0.25)  # 0.25s 子窗
    nwin = len(x) // win
    if nwin == 0:
        return None
    chunks = x[: nwin * win].reshape(nwin, win)
    rms = np.sqrt((chunks * chunks).mean(axis=1) + 1e-12)
    db = 20.0 * np.log10(rms + 1e-9)
    zcr = (np.diff(np.signbit(chunks), axis=1).sum(axis=1) / win)
    spec = np.abs(np.fft.rfft(chunks, axis=1))
    freqs = np.fft.rfftfreq(win, 1.0 / sample_rate)
    centroid = (spec * freqs).sum(axis=1) / np.maximum(spec.sum(axis=1), 1e-6)
    centroid = np.clip(centroid / 2000.0, 0.0, 1.0)
    silence = db < -42.0

    # 两个 0.25s 子窗对应一个 step 网格点
    per_grid = max(1, int(round(step / 0.25)))
    n_grid_win = int(np.ceil(nwin / per_grid))
    db_grid = np.full(n, -90.0, dtype=np.float32)
    db_std_grid = np.zeros(n, dtype=np.float32)
    sil_grid = np.ones(n, dtype=np.float32)
    zcr_grid = np.zeros(n, dtype=np.float32)
    cen_grid = np.zeros(n, dtype=np.float32)
    for i in range(min(n_grid_win, n)):
        sl = slice(i * per_grid, (i + 1) * per_grid)
        part = db[sl]
        db_grid[i] = float(np.median(part))
        db_std_grid[i] = float(np.std(part))
        sil_grid[i] = float(silence[sl].mean())
        zcr_grid[i] = float(zcr[sl].mean())
        cen_grid[i] = float(centroid[sl].mean())
    return {
        "db": db_grid,
        "db_std": db_std_grid,
        "silence_rate": sil_grid,
        "zcr": zcr_grid,
        "centroid": cen_grid,
    }


def extract(
    path: str,
    fps: float = 2.0,
    width: int = 128,
    height: int = 72,
    step: float = 0.5,
) -> Features:
    """提取并融合视频与音频特征。"""
    from .ffmpeg_utils import duration

    dur = duration(path)
    if dur <= 0:
        raise RuntimeError(f"无法读取视频时长: {path}")
    n = max(1, int(np.ceil(dur / step)))
    vf, dhash = _grid_from_frames(path, fps, width, height, step, dur)
    af = _grid_from_audio(path, step, n)
    has_audio = af is not None
    if af is None:
        af = {
            "db": np.full(n, -90.0, dtype=np.float32),
            "db_std": np.zeros(n, dtype=np.float32),
            "silence_rate": np.ones(n, dtype=np.float32),
            "zcr": np.zeros(n, dtype=np.float32),
            "centroid": np.zeros(n, dtype=np.float32),
        }
    return Features(
        duration=dur,
        step=step,
        n=n,
        luma=vf["luma"],
        dark=vf["dark"],
        sat=vf["sat"],
        edge=vf["edge"],
        diff=vf["diff"],
        black=vf["black_rate"] > 0.55,
        dhash=dhash,
        db=af["db"],
        silence=af["silence_rate"] > 0.6,
        zcr=af["zcr"],
        centroid=af["centroid"],
        db_std=af["db_std"],
        has_audio=has_audio,
        extra={"black_rate": vf["black_rate"], "silence_rate": af["silence_rate"],
               "border_ratio": vf["border_ratio"], "center_diff": vf["center_diff"]},
    )
