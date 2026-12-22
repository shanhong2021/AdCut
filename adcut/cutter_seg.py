"""分段精确重编码：避免大 filter_complex 内存峰值，保持音画严格同步。"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from .detector import Segment
from .ffmpeg_utils import run_ffmpeg, run_ffmpeg_progress


def cut_accurate_segments(
    input_path: Path, keeps: list[Segment], output: Path, crf: int = 20, on_progress=None
) -> Path:
    tmpdir = Path(tempfile.mkdtemp(prefix="adcut_seg_"))
    try:
        segs = [seg for seg in keeps if seg.end - seg.start >= 0.3]
        total = sum(seg.end - seg.start for seg in segs)
        done = 0.0
        lines: list[str] = []
        for i, seg in enumerate(segs):
            seg_dur = seg.end - seg.start
            part = tmpdir / f"part_{i:04d}.mp4"
            cmd = [
                "-ss", f"{seg.start:.3f}", "-to", f"{seg.end:.3f}",
                "-i", str(input_path),
                "-map", "0",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                "-c:a", "aac", "-b:a", "160k",
                "-avoid_negative_ts", "make_zero",
                str(part),
            ]

            def _cb(frac: float, _done=done, _seg_dur=seg_dur) -> None:
                if on_progress is not None and total > 0:
                    on_progress(min(1.0, (_done + frac * _seg_dur) / total))

            try:
                if on_progress is None:
                    run_ffmpeg(cmd)
                else:
                    run_ffmpeg_progress(cmd, seg_dur, _cb)
            except Exception as exc:
                raise RuntimeError(f"第 {i + 1} 段重编码失败: {exc}") from exc
            if not part.exists() or part.stat().st_size == 0:
                raise RuntimeError(f"第 {i + 1} 段重编码失败: 输出文件为空")
            done += seg_dur
            lines.append(f"file '{part.as_posix()}'")
        if not lines:
            raise RuntimeError("没有可输出的片段")
        list_file = tmpdir / "concat.txt"
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        run_ffmpeg([
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-c", "copy", "-movflags", "+faststart", str(output),
        ])
        if on_progress is not None:
            on_progress(1.0)
        return output
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
