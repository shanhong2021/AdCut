"""电视剧自动去广告 - 桌面版（支持拖拽、批量、自选输出目录）。"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from tkinter import filedialog, messagebox, ttk
from tkinterdnd2 import DND_FILES, TkinterDnD
import tkinter as tk

APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
sys.path.insert(0, str(APP_DIR))

from adcut.cutter import cut_accurate
from adcut.cutter_seg import cut_accurate_segments
from adcut.detector import Segment, detect
from adcut.features import extract
from adcut.ffmpeg_utils import duration, set_ffmpeg

VIDEO_EXTS = {".mp4", ".mkv", ".ts", ".m2ts", ".mts", ".mov", ".avi", ".wmv", ".flv", ".mpg", ".mpeg", ".vob"}

_TS_RE = re.compile(r"^\d+(?:\.\d+)?(?::\d+(?:\.\d+)?){0,2}$")


def _to_seconds(tok: str) -> float:
    total = 0.0
    for part in tok.split(":"):
        total = total * 60 + float(part)
    return total


def parse_cut_spec(spec: str) -> list[tuple[float, float | None]]:
    """解析手动切除时间段：'95-116'、'1:21-1:56'、'13.2-'（切到片尾）、多段用逗号分隔。"""
    s = (spec or "").strip()
    if not s:
        raise ValueError("请填写要切除的时间段，例如 95-116 或 1:21-1:56")
    table = str.maketrans({
        "：": ":", "，": ",", "、": ",", "；": ";", "－": "-", "—": "-", "–": "-",
        "~": "-", "～": "-", "至": "-", "到": "-", "　": " ",
    })
    s = s.translate(table)
    s = re.sub(r"\s*-\s*", "-", s)
    items = [x for x in re.split(r"[,;\s]+", s) if x]
    cuts: list[tuple[float, float | None]] = []
    for it in items:
        if "-" not in it:
            raise ValueError(f"时间段「{it}」缺少「-」，应写成 开始-结束，例如 95-116 或 1:21-1:56")
        a_txt, b_txt = it.split("-", 1)
        if "-" in b_txt or not a_txt and not b_txt:
            raise ValueError(f"时间段「{it}」格式不正确，应写成 开始-结束")
        for t in (a_txt, b_txt):
            if t and not _TS_RE.match(t):
                raise ValueError(f"时间「{t}」格式不正确，请用秒(95)、分:秒(1:21)或时:分:秒(1:02:03)")
        start = _to_seconds(a_txt) if a_txt else 0.0
        end = _to_seconds(b_txt) if b_txt else None
        if end is not None and end <= start:
            raise ValueError(f"时间段「{it}」的结束时间必须大于开始时间")
        cuts.append((start, end))
    cuts.sort(key=lambda x: x[0])
    merged: list[tuple[float, float | None]] = []
    for a, b in cuts:
        if merged and a <= merged[-1][1]:
            pa, pb = merged[-1]
            if pb is None:
                continue
            merged[-1] = (pa, None if b is None else max(pb, b))
        else:
            merged.append((a, b))
    return merged


def fmt_dur(sec: float) -> str:
    sec = max(0.0, sec)
    if sec < 60:
        return f"{int(sec + 0.999)}秒"
    m = int(sec // 60)
    return f"{m}分{int(sec % 60 + 0.5):02d}秒"


def fmt_ts(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int(sec % 3600 // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:04.1f}" if h else f"{m}:{s:04.1f}"


def locate_ffmpeg() -> Path | None:
    cand = APP_DIR / "bin" / "ffmpeg.exe"
    if cand.is_file():
        return cand
    env = os.environ.get("ADCUT_FFMPEG")
    if env and Path(env).is_file():
        return Path(env)
    try:
        import imageio_ffmpeg
        return Path(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        return None


class QueueWriter:
    def __init__(self, q: queue.Queue):
        self.q = q

    def write(self, s: str) -> None:
        if s.strip():
            self.q.put(("log", s))

    def flush(self) -> None:
        pass


class App:
    def __init__(self, root: TkinterDnD.Tk):
        self.root = root
        self.root.title("电视剧自动去广告")
        self.root.geometry("840x700")
        self.root.minsize(740, 600)
        self.q: queue.Queue = queue.Queue()
        self.files: list[Path] = []
        self.busy = False
        self.last_outdir: Path | None = None

        self.out_mode = tk.StringVar(value="same")
        self.out_dir = tk.StringVar(value="")
        self._build()
        self._poll()

    def _build(self) -> None:
        pad = {"padx": 10, "pady": 6}
        top = ttk.Frame(self.root)
        top.pack(fill="x", **pad)
        ttk.Label(top, text="电视剧自动去广告", font=("Microsoft YaHei UI", 16, "bold")).pack(side="left")
        ttk.Label(top, text="  自动识别并剔除广告、平台出品片头与片头贴片（音画同步）",
                  font=("Microsoft YaHei UI", 9), foreground="#555").pack(side="left", pady=(6, 0))

        # 拖放区 + 列表
        box = ttk.LabelFrame(self.root, text="把视频文件直接拖进这里（支持一次拖多个）", padding=8)
        box.pack(fill="both", expand=True, padx=10, pady=4)
        box.drop_target_register(DND_FILES)
        box.dnd_bind("<<Drop>>", self.on_drop)

        lst_row = ttk.Frame(box)
        lst_row.pack(fill="both", expand=True)
        self.listbox = tk.Listbox(lst_row, selectmode="extended", font=("Microsoft YaHei UI", 10),
                                  activestyle="none")
        self.listbox.pack(side="left", fill="both", expand=True)
        self.listbox.drop_target_register(DND_FILES)
        self.listbox.dnd_bind("<<Drop>>", self.on_drop)
        sb = ttk.Scrollbar(lst_row, orient="vertical", command=self.listbox.yview)
        sb.pack(side="right", fill="y")
        self.listbox.config(yscrollcommand=sb.set)

        btns = ttk.Frame(box)
        btns.pack(fill="x", pady=(8, 0))
        self.btn_add = ttk.Button(btns, text="添加视频...", command=self.choose_files)
        self.btn_add.pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="移除选中", command=self.remove_selected).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="清空列表", command=self.clear_files).pack(side="left")
        ttk.Label(btns, text="  也可多选后一起加入", foreground="#666").pack(side="left", pady=(4, 0))

        # 输出位置
        out = ttk.LabelFrame(self.root, text="输出位置", padding=8)
        out.pack(fill="x", padx=10, pady=4)
        ttk.Radiobutton(out, text="与原视频相同文件夹", variable=self.out_mode, value="same").pack(side="left", padx=(0, 16))
        ttk.Radiobutton(out, text="指定文件夹：", variable=self.out_mode, value="custom").pack(side="left")
        self.entry_out = ttk.Entry(out, textvariable=self.out_dir, width=44)
        self.entry_out.pack(side="left", padx=(4, 6))
        self.btn_browse = ttk.Button(out, text="浏览...", command=self.choose_out_dir)
        self.btn_browse.pack(side="left")

        # 手动切除
        man = ttk.LabelFrame(self.root, text="手动切除（自动处理后仍有残留广告时使用）", padding=8)
        man.pack(fill="x", padx=10, pady=4)
        row = ttk.Frame(man)
        row.pack(fill="x")
        ttk.Label(row, text="切除时间段：").pack(side="left")
        self.manual_spec = tk.StringVar()
        self.entry_manual = ttk.Entry(row, textvariable=self.manual_spec, width=30)
        self.entry_manual.pack(side="left", padx=(0, 8))
        self.entry_manual.bind("<Return>", lambda _e: self.start_manual())
        self.btn_manual = ttk.Button(row, text="手动切除", command=self.start_manual)
        self.btn_manual.pack(side="left")
        ttk.Label(man, text="格式：95-116 或 1:21-1:56，多段用逗号隔开（如 13.2-95, 116.5-），不填结束时间=切到片尾。\n"
                            "列表里选中哪几集就只处理哪几集，未选中则处理全部；输出 *_已切除.mp4，音画同步。",
                  foreground="#666", font=("Microsoft YaHei UI", 8), justify="left").pack(anchor="w", pady=(4, 0))

        # 操作行
        act = ttk.Frame(self.root)
        act.pack(fill="x", padx=10, pady=6)
        self.btn_start = ttk.Button(act, text="开始处理", command=self.start)
        self.btn_start.pack(side="left", padx=(0, 10))
        self.btn_open = ttk.Button(act, text="打开输出文件夹", command=self.open_output, state="disabled")
        self.btn_open.pack(side="left", padx=(0, 10))
        self.progress = ttk.Progressbar(act, mode="determinate", length=240, maximum=100)
        self.progress.pack(side="left", fill="x", expand=True)
        self.lbl_status = ttk.Label(act, text="就绪", width=30, anchor="e")
        self.lbl_status.pack(side="left")

        # 日志
        logf = ttk.LabelFrame(self.root, text="处理进度", padding=6)
        logf.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self.log = tk.Text(logf, height=10, wrap="word", font=("Consolas", 9), state="disabled")
        self.log.pack(side="left", fill="both", expand=True)
        lsb = ttk.Scrollbar(logf, orient="vertical", command=self.log.yview)
        lsb.pack(side="right", fill="y")
        self.log.config(yscrollcommand=lsb.set)
        self._log("把视频拖进上方列表，或点「添加视频」，然后点「开始处理」。\n"
                  "自动处理后若发现个别残留广告，在「手动切除」里填时间段（如 1:21-1:56）后点「手动切除」。\n")

    def _log(self, text: str) -> None:
        self.log.config(state="normal")
        self.log.insert("end", text)
        self.log.see("end")
        self.log.config(state="disabled")

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "progress":
                    self.progress["value"] = payload
                elif kind == "status":
                    self.lbl_status.config(text=payload)
                elif kind == "done":
                    self.finish(payload)
        except queue.Empty:
            pass
        self.root.after(80, self._poll)

    def _refresh_list(self) -> None:
        self.listbox.delete(0, "end")
        for p in self.files:
            size = p.stat().st_size / 1048576 if p.exists() else 0
            self.listbox.insert("end", f"{p.name}   ({size:.0f} MB)")

    def add_files(self, paths: list[Path]) -> None:
        added = 0
        for p in paths:
            p = Path(p)
            if p.is_file() and p.suffix.lower() in VIDEO_EXTS and p not in self.files:
                self.files.append(p)
                added += 1
        self._refresh_list()
        if added:
            self._log(f"已加入 {added} 个视频，当前共 {len(self.files)} 个。\n")
        bad = [p.name for p in paths if p.suffix.lower() not in VIDEO_EXTS]
        if bad:
            self._log(f"已忽略非视频文件：{', '.join(bad[:5])}\n")

    def on_drop(self, event) -> None:
        if self.busy:
            messagebox.showinfo("请稍候", "正在处理中，请等当前任务完成。")
            return
        raw = self.root.tk.splitlist(str(event.data))
        self.add_files([Path(x) for x in raw])

    def choose_files(self) -> None:
        if self.busy:
            return
        files = filedialog.askopenfilenames(
            title="选择视频文件（可多选）",
            filetypes=[("视频文件", "*.mp4 *.mkv *.ts *.m2ts *.mov *.avi *.wmv *.flv *.mpg *.mpeg"), ("所有文件", "*.*")],
        )
        if files:
            self.add_files([Path(x) for x in files])

    def remove_selected(self) -> None:
        if self.busy:
            return
        sel = list(self.listbox.curselection())
        for i in reversed(sel):
            self.files.pop(i)
        self._refresh_list()

    def clear_files(self) -> None:
        if self.busy:
            return
        self.files.clear()
        self._refresh_list()

    def choose_out_dir(self) -> None:
        d = filedialog.askdirectory(title="选择输出文件夹")
        if d:
            self.out_dir.set(d)
            self.out_mode.set("custom")

    def open_output(self) -> None:
        target = self.last_outdir
        if target and target.is_dir():
            os.startfile(str(target))

    def _prepare_output(self) -> tuple[Path | None, bool]:
        mode = self.out_mode.get()
        if mode == "custom":
            text = self.out_dir.get().strip()
            if not text:
                messagebox.showinfo("提示", "请指定输出文件夹，或选择「与原视频相同文件夹」。")
                return None, False
            p = Path(text)
            try:
                p.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                messagebox.showerror("错误", f"无法创建输出文件夹：{exc}")
                return None, False
            return p, True
        return None, True

    def _job_start(self, n_files: int) -> None:
        self._job_t0 = time.time()
        self._job_n = max(1, n_files)
        self._last_prog = -1e9
        self.progress["maximum"] = 100
        self.progress["value"] = 0

    def _emit_progress(self, index0: int, frac: float) -> None:
        """index0: 当前是第几个文件(0起)；frac: 当前文件完成比例 0..1；换算为总体百分比并估算剩余时间。"""
        n = max(1, getattr(self, "_job_n", 1))
        frac = min(1.0, max(0.0, float(frac)))
        overall = min(1.0, (index0 + frac) / n)
        pct = overall * 100.0
        now = time.time()
        if pct < 99.9 and now - getattr(self, "_last_prog", -1e9) < 0.15:
            return
        self._last_prog = now
        self.q.put(("progress", pct))
        head = f"第{index0 + 1}/{n}个 · {pct:.0f}%"
        if overall >= 0.999:
            self.q.put(("status", f"第{index0 + 1}/{n}个 · 100%"))
        elif overall > 0.03:
            elapsed = now - getattr(self, "_job_t0", now)
            remain = elapsed * (1.0 - overall) / overall
            self.q.put(("status", f"{head} · 剩余约{fmt_dur(remain)}"))
        else:
            self.q.put(("status", f"{head} · 估算中..."))

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.btn_start.config(state=state)
        self.btn_manual.config(state=state)
        self.btn_add.config(state=state)
        if busy:
            self.btn_open.config(state="disabled")
        elif self.last_outdir is not None:
            self.btn_open.config(state="normal")

    def start(self) -> None:
        if self.busy or not self.files:
            if not self.files:
                messagebox.showinfo("提示", "请先拖入或选择视频文件。")
            return
        custom, ok = self._prepare_output()
        if not ok:
            return
        files = list(self.files)
        ffmpeg = locate_ffmpeg()
        if ffmpeg is None:
            messagebox.showerror("错误", "找不到 ffmpeg.exe，请确认 bin 目录完整。")
            return
        self._set_busy(True)
        self._job_start(len(files))
        self.q.put(("status", "处理中..."))
        threading.Thread(target=self.worker, args=(files, custom, ffmpeg), daemon=True).start()

    def start_manual(self) -> None:
        if self.busy:
            return
        if not self.files:
            messagebox.showinfo("提示", "请先拖入或选择视频文件。")
            return
        try:
            cuts = parse_cut_spec(self.manual_spec.get())
        except ValueError as exc:
            messagebox.showerror("时间段格式有误", str(exc))
            return
        custom, ok = self._prepare_output()
        if not ok:
            return
        sel = list(self.listbox.curselection())
        files = [self.files[i] for i in sel] if sel else list(self.files)
        desc = "、".join(
            f"{fmt_ts(a)}-{'片尾' if b is None else fmt_ts(b)}" for a, b in cuts
        )
        ffmpeg = locate_ffmpeg()
        if ffmpeg is None:
            messagebox.showerror("错误", "找不到 ffmpeg.exe，请确认 bin 目录完整。")
            return
        self._log(f"\n手动切除时间段：{desc}，待处理 {len(files)} 个文件。\n")
        self._set_busy(True)
        self._job_start(len(files))
        self.q.put(("status", "手动切除中..."))
        threading.Thread(target=self.manual_worker, args=(files, custom, ffmpeg, cuts), daemon=True).start()

    def manual_worker(self, files: list[Path], custom: Path | None, ffmpeg: Path,
                      cuts: list[tuple[float, float | None]]) -> None:
        old_out, old_err = sys.stdout, sys.stderr
        set_ffmpeg(ffmpeg)
        outputs: list[Path] = []
        sys.stdout = QueueWriter(self.q)
        sys.stderr = QueueWriter(self.q)
        try:
            for idx, src in enumerate(files, 1):
                self.q.put(("log", f"\n{'=' * 56}\n[{idx}/{len(files)}] {src.name}\n"))
                self._emit_progress(idx - 1, 0.0)
                try:
                    t0 = time.time()
                    dur = duration(str(src))
                    if dur <= 0:
                        raise RuntimeError("读取视频时长失败")
                    eff: list[tuple[float, float]] = []
                    for a, b in cuts:
                        cs = min(max(0.0, a), dur)
                        ce = dur if b is None else min(dur, b)
                        if ce - cs >= 0.3:
                            eff.append((cs, ce))
                    if not eff:
                        raise RuntimeError("所填时间段超出视频时长范围")
                    keeps: list[Segment] = []
                    cur = 0.0
                    for cs, ce in eff:
                        if cs - cur >= 0.3:
                            keeps.append(Segment(cur, cs))
                        cur = max(cur, ce)
                    if dur - cur >= 0.3:
                        keeps.append(Segment(cur, dur))
                    if not keeps:
                        raise RuntimeError("切除后没有剩余片段，未输出文件")
                    out_dir = custom if custom else src.parent
                    dst = out_dir / (src.stem + "_已切除.mp4")
                    removed = sum(ce - cs for cs, ce in eff)
                    self.q.put(("log", f"  视频时长 {fmt_ts(dur)}；切除 {len(eff)} 段共 {removed:.1f}s，"
                                       f"保留 {len(keeps)} 段重编码中（音画对齐，请稍候）...\n"))
                    for cs, ce in eff:
                        self.q.put(("log", f"    - 切除 {fmt_ts(cs)} → {fmt_ts(ce)}  ({ce - cs:.1f}s)\n"))
                    cut_accurate_segments(
                        src, keeps, dst,
                        on_progress=lambda f, _i=idx - 1: self._emit_progress(_i, 0.02 + 0.98 * f),
                    )
                    report = {
                        "input": str(src), "duration": round(dur, 2), "mode": "manual",
                        "output": str(dst),
                        "cuts": [{"start": round(cs, 3), "end": round(ce, 3)} for cs, ce in eff],
                        "keeps": [{"start": round(k.start, 3), "end": round(k.end, 3)} for k in keeps],
                    }
                    dst.with_name(dst.stem + "_报告.json").write_text(
                        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                    outputs.append(dst)
                    self.q.put(("log", f"  完成：{dst.name}  用时 {time.time() - t0:.0f}s\n"))
                except Exception as exc:
                    self.q.put(("log", f"  [错误] {exc}\n"))
                self._emit_progress(idx - 1, 1.0)
        finally:
            sys.stdout, sys.stderr = old_out, old_err
            self.q.put(("log", f"\n手动切除结束，成功输出 {len(outputs)} 个文件。\n"))
            self.q.put(("done", outputs))

    def worker(self, files: list[Path], custom: Path | None, ffmpeg: Path) -> None:
        old_out, old_err = sys.stdout, sys.stderr
        set_ffmpeg(ffmpeg)
        outputs: list[Path] = []
        sys.stdout = QueueWriter(self.q)
        sys.stderr = QueueWriter(self.q)
        try:
            for idx, src in enumerate(files, 1):
                self.q.put(("log", f"\n{'=' * 56}\n[{idx}/{len(files)}] {src.name}\n"))
                self._emit_progress(idx - 1, 0.0)
                try:
                    ext = ".ts" if src.suffix.lower() in {".ts", ".m2ts", ".mts", ".mpg", ".mpeg"} else ".mp4"
                    out_dir = custom if custom else src.parent
                    dst = out_dir / (src.stem + "_去广告" + ext)
                    t0 = time.time()
                    self.q.put(("log", "  [1/3] 提取画面与音频特征...\n"))
                    feats = extract(str(src))
                    self._emit_progress(idx - 1, 0.2)
                    self.q.put(("log", "  [2/3] 识别广告段...\n"))
                    res = detect(feats, threshold=0.5, min_ad=10.0)
                    self._emit_progress(idx - 1, 0.25)
                    ratio = res.stats["removed_ratio"]
                    if ratio > 0.15 or len(res.ads) > 12:
                        self.q.put(("log", f"  跳过：疑似误判（删除占比 {ratio:.1%}，{len(res.ads)} 段），未修改视频。\n"))
                        self._emit_progress(idx - 1, 1.0)
                        continue
                    self.q.put(("log", f"  检测到 {len(res.ads)} 段，共 {res.stats['ad_total_sec']:.1f} 秒（占 {ratio:.1%}）\n"))
                    for k, a in enumerate(res.ads, 1):
                        self.q.put(("log", f"    #{k:02d} {a.start:7.1f}s - {a.end:7.1f}s  ({a.length:.1f}s)\n"))
                    self.q.put(("log", "  [3/3] 精确同步剪辑中（音画对齐，请稍候）...\n"))
                    cut_accurate(
                        src, res.keeps, dst,
                        on_progress=lambda f, _i=idx - 1: self._emit_progress(_i, 0.25 + 0.75 * f),
                    )
                    report = {
                        "input": str(src), "duration": round(res.duration, 2), "mode": "accurate",
                        "output": str(dst), "stats": res.stats,
                        "ads": [{"start": a.start, "end": a.end, "length": round(a.length, 2),
                                 "confidence": a.confidence, "reasons": a.reasons} for a in res.ads],
                        "keeps": [{"start": k.start, "end": k.end} for k in res.keeps],
                    }
                    dst.with_name(dst.stem + "_广告报告.json").write_text(
                        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                    outputs.append(dst)
                    self.q.put(("log", f"  完成：{dst.name}  用时 {time.time() - t0:.0f}s\n"))
                except Exception as exc:
                    self.q.put(("log", f"  [错误] {exc}\n"))
                self._emit_progress(idx - 1, 1.0)
        finally:
            sys.stdout, sys.stderr = old_out, old_err
            self.q.put(("log", f"\n全部处理结束，成功输出 {len(outputs)} 个文件。\n"))
            self.q.put(("done", outputs))

    def finish(self, outputs: list[Path]) -> None:
        self.busy = False
        self.lbl_status.config(text="已完成")
        if outputs:
            self.last_outdir = outputs[-1].parent
        self._set_busy(False)


def main() -> None:
    root = TkinterDnD.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
