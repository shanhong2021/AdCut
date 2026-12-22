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
from adcut.detector import detect
from adcut.features import extract
from adcut.ffmpeg_utils import set_ffmpeg

VIDEO_EXTS = {".mp4", ".mkv", ".ts", ".m2ts", ".mts", ".mov", ".avi", ".wmv", ".flv", ".mpg", ".mpeg", ".vob"}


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
        self.root.geometry("820x620")
        self.root.minsize(720, 540)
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

        # 操作行
        act = ttk.Frame(self.root)
        act.pack(fill="x", padx=10, pady=6)
        self.btn_start = ttk.Button(act, text="开始处理", command=self.start)
        self.btn_start.pack(side="left", padx=(0, 10))
        self.btn_open = ttk.Button(act, text="打开输出文件夹", command=self.open_output, state="disabled")
        self.btn_open.pack(side="left", padx=(0, 10))
        self.progress = ttk.Progressbar(act, mode="determinate", length=220)
        self.progress.pack(side="left", fill="x", expand=True)
        self.lbl_status = ttk.Label(act, text="就绪", width=16, anchor="e")
        self.lbl_status.pack(side="left")

        # 日志
        logf = ttk.LabelFrame(self.root, text="处理进度", padding=6)
        logf.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self.log = tk.Text(logf, height=10, wrap="word", font=("Consolas", 9), state="disabled")
        self.log.pack(side="left", fill="both", expand=True)
        lsb = ttk.Scrollbar(logf, orient="vertical", command=self.log.yview)
        lsb.pack(side="right", fill="y")
        self.log.config(yscrollcommand=lsb.set)
        self._log("把视频拖进上方列表，或点「添加视频」，然后点「开始处理」。\n")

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

    def start(self) -> None:
        if self.busy or not self.files:
            if not self.files:
                messagebox.showinfo("提示", "请先拖入或选择视频文件。")
            return
        mode = self.out_mode.get()
        custom = Path(self.out_dir.get().strip()) if mode == "custom" and self.out_dir.get().strip() else None
        if mode == "custom" and custom is None:
            messagebox.showinfo("提示", "请指定输出文件夹，或选择「与原视频相同文件夹」。")
            return
        if custom is not None:
            try:
                custom.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                messagebox.showerror("错误", f"无法创建输出文件夹：{exc}")
                return
        files = list(self.files)
        ffmpeg = locate_ffmpeg()
        if ffmpeg is None:
            messagebox.showerror("错误", "找不到 ffmpeg.exe，请确认 bin 目录完整。")
            return
        self.busy = True
        self.btn_start.config(state="disabled")
        self.btn_add.config(state="disabled")
        self.btn_open.config(state="disabled")
        self.progress["value"] = 0
        self.progress["maximum"] = len(files)
        self.q.put(("status", "处理中..."))
        threading.Thread(target=self.worker, args=(files, custom, ffmpeg), daemon=True).start()

    def worker(self, files: list[Path], custom: Path | None, ffmpeg: Path) -> None:
        old_out, old_err = sys.stdout, sys.stderr
        set_ffmpeg(ffmpeg)
        outputs: list[Path] = []
        sys.stdout = QueueWriter(self.q)
        sys.stderr = QueueWriter(self.q)
        try:
            for idx, src in enumerate(files, 1):
                self.q.put(("log", f"\n{'=' * 56}\n[{idx}/{len(files)}] {src.name}\n"))
                self.q.put(("status", f"{idx}/{len(files)}"))
                try:
                    ext = ".ts" if src.suffix.lower() in {".ts", ".m2ts", ".mts", ".mpg", ".mpeg"} else ".mp4"
                    out_dir = custom if custom else src.parent
                    dst = out_dir / (src.stem + "_去广告" + ext)
                    t0 = time.time()
                    self.q.put(("log", "  [1/3] 提取画面与音频特征...\n"))
                    feats = extract(str(src))
                    self.q.put(("log", "  [2/3] 识别广告段...\n"))
                    res = detect(feats, threshold=0.5, min_ad=10.0)
                    ratio = res.stats["removed_ratio"]
                    if ratio > 0.15 or len(res.ads) > 12:
                        self.q.put(("log", f"  跳过：疑似误判（删除占比 {ratio:.1%}，{len(res.ads)} 段），未修改视频。\n"))
                        continue
                    self.q.put(("log", f"  检测到 {len(res.ads)} 段，共 {res.stats['ad_total_sec']:.1f} 秒（占 {ratio:.1%}）\n"))
                    for k, a in enumerate(res.ads, 1):
                        self.q.put(("log", f"    #{k:02d} {a.start:7.1f}s - {a.end:7.1f}s  ({a.length:.1f}s)\n"))
                    self.q.put(("log", "  [3/3] 精确同步剪辑中（音画对齐，请稍候）...\n"))
                    cut_accurate(src, res.keeps, dst)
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
                self.q.put(("progress", idx))
        finally:
            sys.stdout, sys.stderr = old_out, old_err
            self.q.put(("log", f"\n全部处理结束，成功输出 {len(outputs)} 个文件。\n"))
            self.q.put(("done", outputs))

    def finish(self, outputs: list[Path]) -> None:
        self.busy = False
        self.btn_start.config(state="normal")
        self.btn_add.config(state="normal")
        self.lbl_status.config(text="已完成")
        if outputs:
            self.last_outdir = outputs[-1].parent
            self.btn_open.config(state="normal")


def main() -> None:
    root = TkinterDnD.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
