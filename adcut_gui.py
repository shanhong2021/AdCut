#!/usr/bin/env python3
"""双击即用的图形界面：选视频 -> 点开始 -> 自动去广告。"""

from __future__ import annotations

import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from adcut.cli import main as cli_main


class QueueWriter:
    def __init__(self, q: queue.Queue):
        self.q = q

    def write(self, s: str) -> None:
        if s:
            self.q.put(s)

    def flush(self) -> None:
        pass


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("电视剧自动去广告")
        self.root.geometry("720x520")
        self.root.minsize(620, 460)
        self.q: queue.Queue = queue.Queue()
        self.files: list[Path] = []
        self.busy = False
        self.last_outputs: list[Path] = []

        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure("Big.TButton", font=("Microsoft YaHei UI", 11, "bold"), padding=12)
        style.configure("TButton", font=("Microsoft YaHei UI", 10), padding=6)
        style.configure("TLabel", font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 14, "bold"))
        style.configure("Step.TLabel", font=("Microsoft YaHei UI", 11, "bold"))

        pad = {"padx": 16, "pady": 6}
        ttk.Label(root, text="电视剧自动去广告", style="Title.TLabel").pack(anchor="w", **pad)
        ttk.Label(root, text="第 1 步：选择电视剧视频（可多选）  第 2 步：点「开始处理」",
                  style="Step.TLabel").pack(anchor="w", padx=16, pady=(0, 8))

        row1 = ttk.Frame(root)
        row1.pack(fill="x", padx=16, pady=(0, 4))
        self.btn_choose = ttk.Button(row1, text="选择视频文件...", command=self.choose_files)
        self.btn_choose.pack(side="left")
        self.lbl_count = ttk.Label(row1, text="尚未选择文件")
        self.lbl_count.pack(side="left", padx=12)

        self.listbox = tk.Listbox(root, height=4, font=("Microsoft YaHei UI", 9),
                                  selectmode="extended", activestyle="none")
        self.listbox.pack(fill="x", padx=16, pady=(0, 8))

        row2 = ttk.Frame(root)
        row2.pack(fill="x", padx=16, pady=(0, 8))
        ttk.Label(row2, text="剪辑方式：").pack(side="left")
        self.mode = tk.StringVar(value="accurate")
        ttk.Radiobutton(row2, text="精确同步（推荐，音画对齐、无残留）",
                        variable=self.mode, value="accurate").pack(side="left", padx=(0, 14))
        ttk.Radiobutton(row2, text="快速模式（可能音画错位）",
                        variable=self.mode, value="fast").pack(side="left")
        self.dry = tk.BooleanVar(value=False)
        ttk.Checkbutton(row2, text="只检测不剪辑", variable=self.dry).pack(side="left", padx=(16, 0))

        self.btn_start = ttk.Button(root, text="开始处理", style="Big.TButton", command=self.start)
        self.btn_start.pack(fill="x", padx=16, pady=(0, 8))

        ttk.Label(root, text="处理进度与结果：").pack(anchor="w", padx=16, pady=(0, 2))
        log_frame = ttk.Frame(root)
        log_frame.pack(fill="both", expand=True, padx=16, pady=(0, 6))
        self.log = tk.Text(log_frame, wrap="word", font=("Consolas", 9),
                           bg="#ffffff", fg="#222222", relief="solid", borderwidth=1)
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.log.insert("end", "把电视剧文件选进来，然后点上面的「开始处理」即可。\n"
                               "处理完会在原视频旁边生成「原文件名_去广告」文件。\n"
                               "原视频不会被修改。\n")

        row3 = ttk.Frame(root)
        row3.pack(fill="x", padx=16, pady=(0, 12))
        self.btn_open = ttk.Button(row3, text="打开输出文件夹", command=self.open_folder, state="disabled")
        self.btn_open.pack(side="left")
        ttk.Label(row3, text="提示：默认精确同步模式保证音画对齐，速度稍慢；请勿随意切换快速模式。").pack(side="left", padx=12)

        self.root.after(100, self.pump)

    def choose_files(self) -> None:
        paths = filedialog.askopenfilenames(
            title="选择电视剧视频",
            filetypes=[("视频文件", "*.mp4 *.mkv *.ts *.m2ts *.avi *.mov *.flv *.wmv *.mpg *.mpeg *.webm"),
                       ("所有文件", "*.*")],
        )
        if paths:
            self.files = [Path(p) for p in paths]
            self.listbox.delete(0, "end")
            for p in self.files:
                self.listbox.insert("end", str(p))
            self.lbl_count.config(text=f"已选 {len(self.files)} 个文件")

    def open_folder(self) -> None:
        for p in reversed(self.last_outputs):
            if p.parent.exists():
                os.startfile(str(p.parent))
                return

    def pump(self) -> None:
        try:
            while True:
                chunk = self.q.get_nowait()
                self.log.insert("end", chunk)
        except queue.Empty:
            pass
        self.log.see("end")
        self.root.after(100, self.pump)

    def start(self) -> None:
        if self.busy:
            return
        if not self.files:
            messagebox.showinfo("请先选择视频", "点击「选择视频文件...」把电视剧文件加进来。")
            return
        self.busy = True
        self.dry_run = self.dry.get()
        args = [str(p) for p in self.files]
        if self.mode.get() == "fast":
            args.append("--fast")
        if self.dry_run:
            args.append("--dry-run")
        self.btn_start.config(state="disabled")
        self.btn_choose.config(state="disabled")
        self.btn_open.config(state="disabled")
        threading.Thread(target=self.worker, args=(args,), daemon=True).start()

    def worker(self, args: list[str]) -> None:
        old_out, old_err = sys.stdout, sys.stderr
        self.last_outputs = []
        try:
            sys.stdout = QueueWriter(self.q)
            sys.stderr = QueueWriter(self.q)
            self.q.put("\n" + "=" * 50 + "\n开始处理...\n")
            cli_main(args)
            for p in self.files:
                ext = ".ts" if p.suffix.lower() in {".ts", ".m2ts", ".mpg", ".mpeg"} else ".mp4"
                out = p.with_name(p.stem + "_去广告" + ext)
                if out.exists():
                    self.last_outputs.append(out)
            self.q.put("\n全部处理完成！\n")
        except Exception as exc:
            self.q.put(f"\n[错误] {exc}\n")
        finally:
            sys.stdout, sys.stderr = old_out, old_err
            self.busy = False
            self.root.after(0, self.finish)

    def finish(self) -> None:
        self.pump()
        self.btn_start.config(state="normal")
        self.btn_choose.config(state="normal")
        if self.last_outputs and not self.dry_run:
            self.btn_open.config(state="normal")
            messagebox.showinfo("完成", f"已生成 {len(self.last_outputs)} 个去广告视频文件。")


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
