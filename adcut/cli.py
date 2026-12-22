"""命令行入口：自动识别并删除电视剧中的整段插播广告。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .cutter import cut
from .detector import detect
from .features import extract
from .ffmpeg_utils import duration, set_ffmpeg

VIDEO_EXTS = {".mp4", ".mkv", ".ts", ".m2ts", ".avi", ".mov", ".flv", ".wmv", ".mpg", ".mpeg", ".webm"}


def _fmt_time(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def process(args: argparse.Namespace, path: Path) -> int:
    t0 = time.time()
    print(f"\n{'=' * 68}")
    print(f"文件: {path.name}")
    if not path.is_file():
        print(f"[跳过] 文件不存在: {path}")
        return 1
    if path.suffix.lower() not in VIDEO_EXTS:
        print(f"[跳过] 不是常见视频格式: {path.suffix}")
        return 1

    print("[1/3] 提取画面/音频特征 ...", flush=True)
    feats = extract(path, fps=args.fps)
    print(f"      时长 {_fmt_time(feats.duration)} | 音频: {'有' if feats.has_audio else '无'} "
          f"| 耗时 {time.time() - t0:.1f}s", flush=True)

    print("[2/3] 识别广告段 ...", flush=True)
    res = detect(feats, threshold=args.threshold, min_ad=args.min_ad,
                 max_ad=args.max_ad, use_repeat=not args.no_repeat,
                 cut_intro=not args.keep_intro)
    if not res.ads:
        print("      未检测到广告段，无需剪辑。")
        return 0

    print(f"      检测到 {len(res.ads)} 段广告，共 {res.stats['ad_total_sec']:.1f}s "
          f"（占 {res.stats['removed_ratio'] * 100:.1f}%）")
    for i, ad in enumerate(res.ads, 1):
        print(f"      #{i:02d}  {_fmt_time(ad.start)} - {_fmt_time(ad.end)} "
              f"({ad.length:5.1f}s)  置信度 {ad.confidence:.2f}  [{', '.join(ad.reasons)}]")

    if args.report:
        report = {
            "input": str(path.resolve()),
            "duration": res.duration,
            "mode": "accurate" if args.accurate else "fast",
            "stats": res.stats,
            "ads": [{"start": a.start, "end": a.end, "length": round(a.length, 2),
                     "confidence": round(a.confidence, 3), "reasons": a.reasons} for a in res.ads],
            "keeps": [{"start": k.start, "end": k.end} for k in res.keeps],
        }
        report_path = path.with_name(path.stem + "_广告报告.json")
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"      检测报告: {report_path.name}")

    if args.dry_run:
        print("[3/3] 仅检测模式，未修改视频。")
        return 0

    print(f"[3/3] 裁剪合并 ({'精确重编码' if args.accurate else '无损快速'}) ...", flush=True)
    out = cut(path, res.keeps, output=args.output, accurate=args.accurate, guard=args.guard)
    out_dur = duration(out)
    print(f"      完成: {out.name}  时长 {_fmt_time(out_dur)} "
          f"| 总耗时 {time.time() - t0:.1f}s")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="自动识别并删除电视剧中的整段插播广告（本地录制视频）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n"
               "  python adcut.py \"C:\\视频\\第01集.ts\"\n"
               "  python adcut.py \"第01集.mp4\" --dry-run\n"
               "  python adcut.py \"第01集.mp4\" --accurate --threshold 0.45\n"
               "  python adcut.py \"第01集.mp4\" \"第02集.mp4\"\n",
    )
    p.add_argument("inputs", nargs="+", help="一个或多个视频文件路径")
    p.add_argument("-o", "--output", help="输出文件路径（单文件有效）")
    p.add_argument("--dry-run", action="store_true", help="只检测并输出广告时间段，不剪辑")
    p.add_argument("--fast", action="store_true",
                   help="快速无损模式（不重编码，但关键帧切点可能造成音画错位，不推荐）")
    p.add_argument("--accurate", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--threshold", type=float, default=0.5,
                   help="广告判定阈值 0.2~0.8，越低越激进（默认 0.5）")
    p.add_argument("--min-ad", type=float, default=10.0, help="最短广告段秒数（默认 10）")
    p.add_argument("--max-ad", type=float, default=240.0, help="最长广告段秒数（默认 240）")
    p.add_argument("--guard", type=float, default=0.0,
                   help="快速模式每段起点向内收缩秒数，用于消除关键帧残留（默认 0）")
    p.add_argument("--fps", type=float, default=2.0, help="画面采样帧率（默认 2）")
    p.add_argument("--report", action="store_true", help="额外写出 *_广告报告.json 检测报告（默认不写）")
    p.add_argument("--no-repeat", action="store_true", help="关闭重复画面匹配")
    p.add_argument("--keep-intro", action="store_true", help="保留片头平台出品镜头（默认剔除）")
    p.add_argument("--ffmpeg", help="指定 ffmpeg.exe 路径")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.accurate = not args.fast
    if args.ffmpeg:
        set_ffmpeg(args.ffmpeg)
    if len(args.inputs) > 1 and args.output:
        print("多文件模式下 --output 会被忽略，输出保存在各文件同目录。")
    failed = 0
    for name in args.inputs:
        try:
            failed += process(args, Path(name))
        except KeyboardInterrupt:
            print("\n已取消。")
            return 130
        except Exception as exc:
            print(f"[错误] {name}: {exc}", file=sys.stderr)
            failed += 1
    return 1 if failed else 0
