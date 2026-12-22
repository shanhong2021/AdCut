"""分段精确重编码：避免大 filter_complex 内存峰值，保持音画严格同步。"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from .detector import Segment
from .ffmpeg_utils import get_ffmpeg, run_ffmpeg


def cut_accurate_segments(
    input_path: Path, keeps: list[Segment], output: Path, crf: int = 20
) -> Path:
    exe = get_ffmpeg()
    tmpdir = Path(tempfile.mkdtemp(prefix="adcut_seg_"))
    try:
        lines: list[str] = []
        for i, seg in enumerate(keeps):
            if seg.end - seg.start < 0.3:
                continue
            part = tmpdir / f"part_{i:04d}.mp4"
            cmd = [
                exe, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{seg.start:.3f}", "-to", f"{seg.end:.3f}",
                "-i", str(input_path),
                "-map", "0",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                "-c:a", "aac", "-b:a", "160k",
                "-avoid_negative_ts", "make_zero",
                str(part),
            ]
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if r.returncode != 0 or not part.exists() or part.stat().st_size == 0:
                raise RuntimeError(
                    f"第 {i + 1} 段重编码失败: {r.stderr.decode('utf-8', 'replace')[-300:]}"
                )
            lines.append(f"file '{part.as_posix()}'")
        if not lines:
            raise RuntimeError("没有可输出的片段")
        list_file = tmpdir / "concat.txt"
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        run_ffmpeg([
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-c", "copy", "-movflags", "+faststart", str(output),
        ])
        return output
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
