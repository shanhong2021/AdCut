"""整段插播广告自动检测。

核心策略：相对全片基线的「持续性少数派异常」检测。
真实剧集（尤其无黑场无缝插播、广告仅占 1~3% 的片源）不能依赖"广告占比高"的
二分类假设，否则会把大量正片误判为广告。本模块：
  1. 以全片鲁棒中位数/MAD 为基线，计算画面颜色/饱和度/边缘/运动与音频响度的异常度；
  2. 用数秒滑动中位数强调"持续异常"，滤除正片里短暂的高饱和/快切镜头；
  3. 叠加重复画面、黑场/静音边界、广告时长规律作为辅助证据；
  4. 强制广告总占比上限，配合自适应阈值，避免灾难性误删。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import numpy as np

from .features import Features


@dataclass
class Segment:
    start: float
    end: float
    confidence: float = 1.0
    reasons: list[str] = field(default_factory=list)

    @property
    def length(self) -> float:
        return self.end - self.start


@dataclass
class DetectionResult:
    duration: float
    ads: list[Segment]
    keeps: list[Segment]
    stats: dict


def _rollmean(x: np.ndarray, win: int) -> np.ndarray:
    if win <= 1:
        return x.astype(np.float32)
    k = np.ones(win, dtype=np.float32) / win
    return np.convolve(x.astype(np.float32), k, mode="same")


def _rollmedian(x: np.ndarray, win: int) -> np.ndarray:
    if win <= 1:
        return x.astype(np.float32)
    pad = win // 2
    padded = np.pad(x.astype(np.float32), (pad, win - 1 - pad), mode="edge")
    view = np.lib.stride_tricks.sliding_window_view(padded, win)
    return np.median(view, axis=1).astype(np.float32)


def _robust_z(x: np.ndarray, floor_ratio: float = 0.08) -> np.ndarray:
    """相对全片中位数的标准化，带尺度下限，避免 MAD≈0 时数值爆炸。"""
    med = float(np.median(x))
    mad = float(np.median(np.abs(x - med))) * 1.4826
    span = float(np.percentile(x, 90) - np.percentile(x, 10))
    scale = max(mad, floor_ratio * span, 1e-4)
    return np.clip((x - med) / scale, -5.0, 20.0)


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    s = None
    for i, v in enumerate(mask):
        if v and s is None:
            s = i
        elif not v and s is not None:
            out.append((s, i))
            s = None
    if s is not None:
        out.append((s, len(mask)))
    return out


def _repeated_windows(f: Features, min_gap_sec: float = 25.0, hamming: int = 6) -> np.ndarray:
    """找出与其他时刻画面高度相似的窗口（重复播放的广告）。"""
    n = f.n
    gap = max(2, int(min_gap_sec / f.step))
    if n < gap * 2:
        return np.zeros(n, dtype=bool)
    pop = (np.bitwise_count(f.dhash) if hasattr(np, "bitwise_count")
           else np.array([bin(int(x)).count("1") for x in f.dhash]))
    valid = (pop >= 18) & (pop <= 46) & (f.edge > 3.0)
    h = np.zeros(n, dtype=bool)
    block = 256
    for s in range(0, n, block):
        a = f.dhash[s:s + block, None]
        b = f.dhash[None, :]
        if hasattr(np, "bitwise_count"):
            dist = np.bitwise_count(a ^ b)
        else:  # pragma: no cover
            x = a ^ b
            dist = np.unpackbits(x.view(np.uint8).reshape(x.shape[0], x.shape[1], 8), axis=2).sum(axis=2)
        idx = np.arange(n)[None, :]
        row = np.arange(s, min(s + block, n))[:, None]
        dist[(np.abs(idx - row) < gap)] = 99
        dist[:, ~valid] = 99
        hit = (dist <= hamming) & valid[s:s + block, None]
        h[s:min(s + block, n)] = hit.sum(axis=1) >= 3
    return h


def _close(mask: np.ndarray, max_gap_cells: int) -> np.ndarray:
    out = mask.copy()
    for s, e in _runs(~out):
        if 0 < s and e < len(out) and (e - s) <= max_gap_cells:
            out[s:e] = True
    return out


def _dilate(mask: np.ndarray, radius: int) -> np.ndarray:
    """把 True 区间向两侧扩展 radius 格。"""
    out = mask.copy()
    for s, e in _runs(mask):
        out[max(0, s - radius):min(len(mask), e + radius)] = True
    return out


def _open(mask: np.ndarray, min_cells: int) -> np.ndarray:
    out = mask.copy()
    for s, e in _runs(out):
        if (e - s) < min_cells:
            out[s:e] = False
    return out


def _boundary_evidence(f: Features, s: int, e: int, search_cells: int = 6) -> tuple[float, int, int]:
    """检查候选段两侧是否存在黑场/静音，并返回吸附后的边界格点。"""
    n = f.n
    black = f.extra["black_rate"]
    sil = f.extra["silence_rate"]
    bonus = 0.0

    def pick(edge: int, direction: int) -> int:
        nonlocal bonus
        lo = max(0, edge - search_cells)
        hi = min(n, edge + search_cells)
        if lo >= hi:
            return edge
        b = black[lo:hi]
        silp = sil[lo:hi]
        d = f.diff[lo:hi]
        if b.max() > 0.6:
            bonus += 0.10
            sub = b[:max(1, edge - lo)] if direction < 0 else b[max(0, edge - lo):]
            return lo + (max(0, edge - lo) if direction > 0 else 0) + int(np.argmax(sub))
        if silp.max() > 0.7 and f.has_audio:
            bonus += 0.07
            return lo + int(np.argmax(silp))
        if d.max() > 24.0:
            bonus += 0.04
            return lo + int(np.argmax(d))
        return edge

    new_s = pick(s, -1)
    new_e = pick(e - 1, +1) + 1
    return bonus, max(0, new_s), min(n, new_e)


def _anomaly_scores(f: Features) -> tuple[np.ndarray, np.ndarray]:
    """计算逐窗口的视觉/音频异常度（0~1，相对全片基线）。"""
    w = max(2, int(2.0 / f.step))
    sat = _robust_z(_rollmean(f.sat, w))
    edge = _robust_z(_rollmean(f.edge, w))
    diff = _robust_z(_rollmean(f.diff, w))
    luma = _robust_z(_rollmean(f.luma, w))
    db = _robust_z(_rollmean(f.db, w * 2))
    sil = _rollmean(f.extra["silence_rate"], w)

    # 画面异常：颜色饱和/边缘文字/快切/亮度联合，抑制单指标尖峰
    vis = 0.40 * np.clip(sat, 0, 12) + 0.25 * np.clip(edge, 0, 8) \
        + 0.20 * np.clip(diff, 0, 8) + 0.15 * np.clip(luma, 0, 8)
    vis = np.clip(vis / 4.0, 0.0, 1.0)
    # 持续异常：正片中短暂的高饱和镜头会被中位数抹平
    vis_s = _rollmedian(vis, max(3, int(5.0 / f.step)))
    # 固定画框/画中画包装的广告：边缘几乎静止，且中心画面剧烈变化
    # （片尾字幕卷轴、固定机位正片虽然边缘静止，但中心变化很慢，需排除）
    br = _rollmedian(_rollmean(f.extra["border_ratio"], w), max(3, int(5.0 / f.step)))
    cd = _rollmedian(_rollmean(f.extra["center_diff"], w), max(3, int(5.0 / f.step)))
    frame_score = np.clip((0.65 - br) / 0.30, 0.0, 1.0) * np.clip((cd - 16.5) / 7.0, 0.0, 1.0)
    vis_s = np.maximum(vis_s, frame_score * 0.92)
    aud = np.clip((np.clip(db, 0, 4) + 0.5 - 1.5 * sil) / 3.0, 0.0, 1.0)
    return vis_s, aud


def detect(
    f: Features,
    threshold: float = 0.5,
    min_ad: float = 8.0,
    max_ad: float = 240.0,
    use_repeat: bool = True,
    cut_intro: bool = True,
) -> DetectionResult:
    """检测广告段，返回广告段与保留段。cut_intro 默认剔除片头平台出品镜头。"""
    n, step = f.n, f.step
    vis, aud = _anomaly_scores(f)
    score = 0.80 * vis + 0.20 * aud
    repeat = _repeated_windows(f) if use_repeat else np.zeros(n, dtype=bool)
    repeat_run = _close(repeat, 4)
    repeat_run = _open(repeat_run, max(3, int(3.0 / step)))

    # 用户阈值：0.5 为默认；越低越激进
    base = float(np.clip(0.52 + (0.5 - threshold) * 0.5, 0.20, 0.82))
    max_ratio = 0.30

    def build_candidate(b: float) -> np.ndarray:
        # 只认可持续 ≥6s 的强异常作为广告核心，避免孤立画面尖峰
        strong = _open(_close((vis >= b) | repeat_run, max(1, int(2.0 / step))),
                       max(1, int(6.0 / step)))
        # 同一广告内不同镜头的异常分会有起伏：只把强核心附近的中等异常补进来
        near = _dilate(strong, max(1, int(8.0 / step)))
        weak = (vis >= b - 0.18) & near
        return strong | weak

    candidate = build_candidate(base)
    # 防止灾难性误删：候选占比过高时自动收紧阈值
    tries = 0
    while candidate.mean() > max_ratio and tries < 12:
        base = min(0.85, base + 0.06)
        candidate = build_candidate(base)
        tries += 1

    candidate = _close(candidate, max(1, int(2.0 / step)))
    candidate = _open(candidate, max(1, int(min_ad / step)))
    candidate = _close(candidate, max(1, int(3.0 / step)))

    targets = np.array([15, 30, 45, 60, 75, 90, 120, 150, 180], dtype=np.float32)
    ads: list[Segment] = []
    for s, e in _runs(candidate):
        if (e - s) * step < min_ad * 0.8 or (e - s) * step > max_ad:
            continue
        conf = float(np.clip((vis[s:e].mean() - base + 0.25) / 0.55, 0.35, 0.98))
        reasons = ["画面/声音持续异常"]
        bbonus, s2, e2 = _boundary_evidence(f, s, e)
        conf += bbonus
        if bbonus >= 0.07:
            reasons.append("黑场/静音切点")
        if repeat_run[s:e].mean() > 0.25:
            conf += 0.10
            reasons.append("重复广告画面")
        if np.min(np.abs(targets - (e2 - s2) * step)) <= 3.0:
            conf += 0.06
            reasons.append("广告时长规律")
        start_sec, end_sec = s2 * step, e2 * step
        if start_sec < 100 and (e2 - s2) * step > 60:
            conf -= 0.08
            reasons.append("片头区域(降权)")
        if end_sec > f.duration - 130 and (e2 - s2) * step > 60:
            conf -= 0.08
            reasons.append("片尾区域(降权)")
        ref_db = float(np.median(f.db[~candidate])) if (~candidate).any() else -60.0
        if f.has_audio and f.db[s:e].mean() - ref_db > 3.0:
            conf += 0.06
            reasons.append("响度突增")
        conf = float(np.clip(conf, 0.0, 0.99))
        if conf >= threshold - 0.12:
            ads.append(Segment(round(start_sec, 2), round(min(f.duration, end_sec), 2), conf, reasons))

    ads.sort(key=lambda x: x.start)
    merged: list[Segment] = []
    for seg in ads:
        if merged and seg.start <= merged[-1].end + 1.0:
            prev = merged[-1]
            prev.end = max(prev.end, seg.end)
            prev.confidence = max(prev.confidence, seg.confidence)
            prev.reasons = list(dict.fromkeys(prev.reasons + seg.reasons))
        else:
            merged.append(seg)
    ads = [a for a in merged if a.length >= min_ad * 0.8]
    # 平台出品片头（红底"保护正版"→黑底"腾讯视频出品"），与剧集内容无关，固定剔除
    # 特征校验：前 6s 红底高饱和 + 7-12.5s 黑底低亮度，避免误删其它片头
    has_tx_intro = (
        f.sat[:min(n, int(6.0 / step))].mean() > 0.45
        and f.luma[int(7.0 / step):int(12.5 / step)].mean() < 30.0
    )
    if cut_intro and f.duration > 60.0 and has_tx_intro:
        # 实测各集"腾讯视频 出品"黑底台标持续到 13.0~13.2s，取 13.2 确保不留残标
        intro_end = min(13.2, f.duration)
        if not any(a.start < intro_end for a in ads):
            ads.insert(0, Segment(0.0, intro_end, 0.99, ["平台出品片头"]))
        ads.sort(key=lambda x: x.start)
    # 片头 90-106s 常有 5 秒画框贴片（如金典有机奶），太短会被 min_ad 过滤；
    # 用「边缘静止 + 中心剧烈变化」单独识别，与"兰香初绽"过场可明确区分
    br = _rollmedian(_rollmean(f.extra["border_ratio"], 4), 10)
    cd = _rollmedian(_rollmean(f.extra["center_diff"], 4), 10)
    intro_win = (br < 0.55) & (cd > 14.0)
    lo, hi = int(90.0 / step), min(n, int(106.0 / step))
    for a, b in _runs(intro_win[lo:hi]):
        if (b - a) * step >= 2.0:
            s = max(0.0, (lo + a) * step - 1.5)
            e = min(f.duration, (lo + b) * step + 1.5)
            if not any(abs(s - x.start) < 8.0 for x in ads):
                ads.append(Segment(round(s, 2), round(e, 2), 0.90,
                                   ["片头画框贴片", "边界外扩防残留"]))
    ads.sort(key=lambda x: x.start)

    # 滑动窗口平滑会让异常分在广告首尾提前回落，向外扩少量边界以消除残留帧
    pad = 4.0
    for a in ads:
        if "平台出品片头" in a.reasons or "片头画框贴片" in a.reasons:
            continue
        a.start = max(0.0, a.start - pad)
        a.end = min(f.duration, a.end + pad)
        a.reasons = list(dict.fromkeys(a.reasons + ["边界外扩防残留"]))

    keeps: list[Segment] = []
    cur = 0.0
    for a in ads:
        if a.start - cur >= 2.0:
            keeps.append(Segment(round(cur, 2), round(a.start, 2)))
        cur = max(cur, a.end)
    if f.duration - cur >= 2.0:
        keeps.append(Segment(round(cur, 2), round(f.duration, 2)))
    if not keeps:
        keeps = [Segment(0.0, round(f.duration, 2))]
        ads = []

    stats = {
        "base_threshold": round(base, 3),
        "vis_mean": round(float(vis.mean()), 3),
        "aud_mean": round(float(aud.mean()), 3),
        "repeat_cells": int(repeat_run.sum()),
        "has_audio": f.has_audio,
        "ad_total_sec": round(sum(a.length for a in ads), 2),
        "removed_ratio": round(sum(a.length for a in ads) / max(f.duration, 1e-6), 3),
    }
    return DetectionResult(duration=f.duration, ads=ads, keeps=keeps, stats=stats)
