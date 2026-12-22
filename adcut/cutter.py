"""按保留时间段裁剪并合并视频。

快速模式：stream copy（不重编码，秒级完成，切点对齐最近关键帧）；
精确模式：ffmpeg trim + concat 重编码（帧级精确，适合追求零残留）。
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from .detector import Segment
from .ffmpeg_utils import get_ffmpeg, probe, run_ffmpeg, run_ffmpeg_progress


def _container(input_path: Path, output: Path | None) -> Path:
    if output is not None:
        return output
    ext = input_path.suffix.lower()
    if ext in {".ts", ".m2ts", ".mts", ".mpg", ".mpeg", ".vob"}:
        return input_path.with_name(input_path.stem + "_去广告.ts")
    return input_path.with_name(input_path.stem + "_去广告.mp4")


def _has_audio(path: Path) -> bool:
    info = probe(path)
    return any(s.get("codec_type") == "audio" for s in info.get("streams", []))


def cut_fast(
    input_path: Path, keeps: list[Segment], output: Path, guard: float = 0.0
) -> Path:
    """无损 stream copy 分段导出 + concat 合并。"""
    exe = get_ffmpeg()
    ext = output.suffix.lower()
    seg_ext = ".ts" if ext in {".ts", ".m2ts", ".mpg", ".mpeg"} else ".mp4"
    tmpdir = Path(tempfile.mkdtemp(prefix="adcut_"))
    list_file = tmpdir / "concat.txt"
    try:
        lines: list[str] = []
        for i, seg in enumerate(keeps):
            s = max(0.0, seg.start + guard)
            e = max(s + 0.3, seg.end - guard)
            dur = e - s
            if dur < 0.3:
                continue
            part = tmpdir / f"part_{i:04d}{seg_ext}"
            # -ss/-to 放在 -i 之后：stream copy 时按时间戳精确裁掉区间外的数据包，
            # 不会像输入侧 seek 那样回退到较早的关键帧而把广告尾帧带回来。
            cmd = [
                exe, "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(input_path),
                "-ss", f"{s:.3f}", "-to", f"{e:.3f}",
                "-map", "0",
                "-c", "copy",
                "-avoid_negative_ts", "make_zero",
                "-fflags", "+genpts",
                str(part),
            ]
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if proc.returncode != 0 or not part.exists() or part.stat().st_size == 0:
                raise RuntimeError(
                    f"第 {i + 1} 段裁剪失败: {proc.stderr.decode('utf-8', 'replace')[-400:]}"
                )
            lines.append(f"file '{part.as_posix()}'")
        if not lines:
            raise RuntimeError("没有可输出的片段")
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        run_ffmpeg([
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-c", "copy", "-avoid_negative_ts", "make_zero", str(output),
        ])
        return output
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def cut_accurate(
    input_path: Path, keeps: list[Segment], output: Path, crf: int = 20, on_progress=None
) -> Path:
    """帧级精确模式：使用 filter_complex trim + concat 重编码。"""
    audio = _has_audio(input_path)
    parts: list[str] = []
    labels: list[str] = []
    for i, seg in enumerate(keeps):
        parts.append(
            f"[0:v]trim=start={seg.start:.3f}:end={seg.end:.3f},"
            f"setpts=PTS-STARTPTS,format=yuv420p[v{i}]"
        )
        labels.append(f"[v{i}]")
        if audio:
            parts.append(
                f"[0:a]atrim=start={seg.start:.3f}:end={seg.end:.3f},"
                f"asetpts=PTS-STARTPTS[a{i}]"
            )
            labels.append(f"[a{i}]")
    n = len(keeps)
    parts.append("".join(labels) + f"concat=n={n}:v=1:a={int(audio)}[outv]" +
                 ("" if not audio else "[outa]"))
    cmd = [
        "-i", str(input_path),
        "-filter_complex", ";".join(parts),
        "-map", "[outv]",
    ]
    if audio:
        cmd += ["-map", "[outa]", "-c:a", "aac", "-b:a", "160k"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
            "-movflags", "+faststart", str(output)]
    if on_progress is None:
        run_ffmpeg(cmd)
        return output
    total = sum(max(0.0, s.end - s.start) for s in keeps)
    run_ffmpeg_progress(cmd, total, on_progress)
    return output


def cut(
    input_path: str | Path,
    keeps: list[Segment],
    output: str | Path | None = None,
    accurate: bool = True,
    guard: float = 0.0,
) -> Path:
    src = Path(input_path)
    dst = _container(src, Path(output) if output else None)
    if accurate:
        return cut_accurate(src, keeps, dst)
    return cut_fast(src, keeps, dst, guard=guard)
