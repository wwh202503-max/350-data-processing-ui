"""Windows desktop viewer for MACS history files."""

import ctypes
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
import traceback
from datetime import datetime, time
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from unicodedata import normalize

from archive_ops import (MAX_HISTORY_POINTS, Cancelled, archive_for_period, archive_label,
                         check_cancel, export_estimate, open_archive, query_history,
                         save_export, stitch_archives, validate_archive_range)
from app_support import (CONFIG, LOG_FILE, STATE, format_range_fields, friendly_error,
                         load_point_groups, logger, query_bounds, save_point_groups, save_state)
from history_chart import HistoricalPlot, trace_levels
from identification_ui import IdentificationPage
from macs_decoder import LOCAL_TZ


BACKGROUND = "#EEF3F6"
PANEL = "#FFFFFF"
NAVY = "#142C3D"
INK = "#193446"
MUTED = "#486475"
TEAL = "#007D73"
PAGE_SIZE = 300
ORIGINAL = "原始采样"
POINT_HINT = "将鼠标移到一行，可查看完整变量名和点名。"
KINDS = {"模拟量": "analog", "开关量": "digital", "混合": "mixed"}
FOLDER = Path(__file__).resolve().parent
EXAMPLE = Path(CONFIG.get("default_source", ""))
UI_FONT = "Microsoft YaHei UI"


def text_input_clock(value):
    if not re.fullmatch(r"[0-9]{1,2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,3})?", value):
        raise ValueError("时间格式为 HH:MM:SS，也可填写毫秒，例如 08:30:00.500")
    try:
        return time.fromisoformat('0' + value if len(value.split(':')[0]) == 1 else value)
    except ValueError as error:
        raise ValueError('时间须在 00:00:00 至 23:59:59.999 范围内。') from error


def timestamp_ms(day, clock):
    local = datetime.combine(day, clock, LOCAL_TZ)
    return int(local.replace(microsecond=0).timestamp()) * 1000 + clock.microsecond // 1000


def sampling_interval(text):
    if text == ORIGINAL:
        return None
    if not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,3})?", text):
        raise ValueError("采样间隔请填写秒数，最多三位小数，或选择「原始采样」")
    interval = int(Decimal(text) * 1000)
    if not 1 <= interval <= 86400000:
        raise ValueError("采样间隔须在 0.001 至 86400 秒之间")
    return interval


def is_archive_path(path):
    return path.is_dir() or (path.suffix.lower() == ".zip" and path.is_file())


def parse_source_paths(raw):
    if isinstance(raw, Path):
        return [raw]
    parts = [item.strip().strip('"') for item in str(raw).split(";") if item.strip().strip('"')]
    return [Path(item) for item in parts]


def archive_source_key(archive):
    if archive is None:
        return None
    if archive.parts:
        return tuple(part.path for part in archive.parts)
    return (archive.path,)


def style_widgets(root):
    root.option_add("*Font", (UI_FONT, 10))
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("Page.TFrame", background=BACKGROUND)
    style.configure("TNotebook", background=BACKGROUND, borderwidth=0)
    style.configure("TNotebook.Tab", padding=(16, 6), background="#DFEBEF", foreground=INK)
    style.map("TNotebook.Tab", background=[("selected", PANEL)], foreground=[("selected", TEAL)])
    style.configure("Card.TFrame", background=PANEL)
    style.configure("Card.TLabel", background=PANEL, foreground=INK)
    style.configure("Title.TLabel", background=PANEL, foreground=INK, font=(UI_FONT, 12, "bold"))
    style.configure("Hint.TLabel", background=PANEL, foreground=MUTED, font=(UI_FONT, 9))
    style.configure("Status.TLabel", background=BACKGROUND, foreground=MUTED, font=(UI_FONT, 9))
    style.configure("TEntry", padding=(6, 5), fieldbackground=PANEL, foreground=INK, bordercolor="#B9CAD2")
    style.configure("TCombobox", padding=(5, 4), foreground=INK, arrowcolor=INK)
    style.map("TCombobox", fieldbackground=[("readonly", PANEL)], foreground=[("readonly", INK)])
    style.configure("TButton", padding=(11, 6), foreground=INK, background="#F3F7F7", bordercolor="#C2D3D9")
    style.map("TButton", background=[("active", "#E0EEEC"), ("disabled", "#F1F4F5")],
              foreground=[("disabled", "#80929B")])
    style.configure("Primary.TButton", background=TEAL, foreground="white", bordercolor=TEAL,
                    padding=(14, 6), font=(UI_FONT, 10, "bold"))
    style.map("Primary.TButton", background=[("disabled", "#E0E8E8"), ("active", "#00695F")],
              foreground=[("disabled", "#687F88"), ("!disabled", "white")])
    style.configure("Card.TCheckbutton", background=PANEL, foreground=INK, padding=(0, 3))
    style.map("Card.TCheckbutton", background=[("active", PANEL)])
    style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=INK,
                    borderwidth=1, bordercolor="#D4E2E6", rowheight=28, font=(UI_FONT, 10))
    style.configure("Treeview.Heading", background="#EAF2F4", foreground=INK, padding=(2, 5),
                    font=(UI_FONT, 9, "bold"))
    style.map("Treeview", background=[("selected", "#D8EEEA")], foreground=[("selected", INK)])
    style.configure("Horizontal.TProgressbar", troughcolor="#DCE7ED", background=TEAL,
                    bordercolor="#DCE7ED", lightcolor=TEAL, darkcolor=TEAL)


class App:
    def __init__(self, root, default_input=None):
        self.root = root
        self.root.title("MACS 历史数据处理")
        width = min(1320, root.winfo_screenwidth() - 45)
        height = min(900, root.winfo_screenheight() - 88)
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(min(1030, width), min(750, height))
        style_widgets(root)
        self.archive = None
        self.selected = set()
        self.selected_order = []
        self.point_groups = load_point_groups()
        self.filtered = []
        self.search_keys = []
        self.page = 0
        self.search_pending = None
        self.result_file = None
        self.jobs = queue.Queue()
        self.cancel = None
        self.closing = False
        self.lock_controls = []

        raw_source = default_input if default_input is not None else (STATE.get("source") or CONFIG.get("default_source", ""))
        initial_paths = parse_source_paths(raw_source) if str(raw_source).strip() else []
        if len(initial_paths) == 1 and initial_paths[0].suffix.lower() == ".zip" and not initial_paths[0].exists():
            initial_paths[0] = initial_paths[0].with_suffix("")
        valid_initial = bool(initial_paths) and all(is_archive_path(p) for p in initial_paths)
        self.source = tk.StringVar(value="; ".join(str(p) for p in initial_paths) if valid_initial else "")
        self.kind = tk.StringVar(value=STATE.get("kind", "模拟量") if STATE.get("kind", "模拟量") in KINDS else "模拟量")
        self.day = tk.StringVar()
        self.start = tk.StringVar(value="00:00:00")
        self.end = tk.StringVar(value="19:00:00")
        self.search = tk.StringVar()
        self.selected_only = tk.BooleanVar()
        self.group_name = tk.StringVar()
        self.format = tk.StringVar(value=STATE.get("format", "CSV") if STATE.get("format", "CSV") in {"CSV", "TSV"} else "CSV")
        self.interval = tk.StringVar(value=STATE.get("interval", ORIGINAL))
        self.quality = tk.BooleanVar(value=STATE.get("quality", False))
        self.output = tk.StringVar()
        self.source_info = tk.StringVar(value="请选择 MACS 历史 ZIP 或解压目录")
        self.selected_count = tk.StringVar(value="已选 0")
        self.page_text = tk.StringVar(value="0 个测点")
        self.point_info = tk.StringVar(value=POINT_HINT)
        self.hint = tk.StringVar(value="拖动选区或滚轮缩放，悬停查看数值")
        self.status = tk.StringVar(value="就绪")
        self.progress = tk.DoubleVar()

        self.build()
        self.search.trace_add("write", self.schedule_filter)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(60, self.poll)
        if self.source.get():
            self.root.after(120, self.load_source)

    def label(self, frame, title, style="Card.TLabel", **kwargs):
        return ttk.Label(frame, text=title, style=style, **kwargs)

    def button(self, frame, text, command, primary=False, lock=False):
        style = "Primary.TButton" if primary else "TButton"
        button = ttk.Button(frame, text=text, command=command, style=style, width=0)
        if lock:
            self.lock_controls.append(button)
        return button

    def entry(self, frame, variable, width=None, lock=False):
        entry = ttk.Entry(frame, textvariable=variable, width=width)
        if lock:
            self.lock_controls.append(entry)
        return entry

    def build(self):
        page = ttk.Frame(self.root, style="Page.TFrame")
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(2, weight=1)

        banner = tk.Frame(page, bg=NAVY)
        banner.grid(row=0, column=0, sticky="ew")
        tk.Label(banner, text="MACS 历史数据处理", fg="white", bg=NAVY, font=(UI_FONT, 20, "bold")).pack(
            side="left", padx=23, pady=11)
        tk.Label(banner, text="北京时间  UTC+8", fg="#B5D8DF", bg=NAVY, font=(UI_FONT, 10)).pack(
            side="right", padx=25)

        source_panel = ttk.Frame(page, padding=(14, 8), style="Card.TFrame")
        source_panel.grid(row=1, column=0, sticky="ew", padx=18, pady=(12, 9))
        source_panel.columnconfigure(1, weight=1)
        self.label(source_panel, "数据来源").grid(row=0, column=0, padx=(0, 10))
        source_entry = self.entry(source_panel, self.source, lock=True)
        source_entry.grid(row=0, column=1, sticky="ew")
        source_entry.bind("<Return>", lambda event: self.load_source())
        self.button(source_panel, "选 ZIP(可多选)…", self.choose_zip, lock=True).grid(row=0, column=2, padx=(8, 4))
        self.button(source_panel, "选目录…", self.choose_source, lock=True).grid(row=0, column=3, padx=(0, 8))
        self.label(source_panel, "数据类型").grid(row=0, column=4, padx=(8, 7))
        kind = ttk.Combobox(source_panel, textvariable=self.kind, state="readonly",
                            values=tuple(KINDS), width=7)
        kind.grid(row=0, column=5, padx=(0, 8))
        kind.bind("<<ComboboxSelected>>", lambda event: self.load_source())
        self.lock_controls.append(kind)
        self.button(source_panel, "加载数据", self.load_source, lock=True).grid(row=0, column=6)
        self.label(source_panel, "", "Hint.TLabel", textvariable=self.source_info).grid(
            row=1, column=1, columnspan=6, sticky="w", pady=(6, 0))

        self.button(source_panel, "帮助", self.show_help).grid(row=0, column=7, padx=(8, 0))
        self.tabs = ttk.Notebook(page)
        self.tabs.grid(row=2, column=0, sticky="nsew", padx=18)
        body = ttk.Frame(self.tabs, style="Page.TFrame", padding=(0, 8, 0, 0))
        self.tabs.add(body, text="历史查询与导出")
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        self.build_points(body)
        right = ttk.Frame(body, style="Page.TFrame")
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)
        self.build_history(right)
        self.build_export(right)
        self.identification = IdentificationPage(self.tabs, self, text_input_clock,
                                                 timestamp_ms, sampling_interval)
        self.tabs.add(self.identification, text="模型辨识")

        status = ttk.Frame(page, style="Page.TFrame")
        status.grid(row=3, column=0, sticky="ew", padx=18, pady=(7, 8))
        status.columnconfigure(0, weight=1)
        ttk.Label(status, textvariable=self.status, style="Status.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Progressbar(status, variable=self.progress, maximum=100, length=145).grid(row=0, column=1, padx=10)
        self.cancel_button = self.button(status, "取消任务", self.cancel_job)
        self.cancel_button.grid(row=0, column=2)
        self.cancel_button.state(["disabled"])

    def build_points(self, master):
        panel = ttk.Frame(master, padding=13, style="Card.TFrame")
        panel.grid(row=0, column=0, padx=(0, 10), sticky="nsew")
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(4, weight=1)
        heading = ttk.Frame(panel, style="Card.TFrame")
        heading.grid(row=0, column=0, sticky="ew", pady=(0, 9))
        self.label(heading, "测点查询", "Title.TLabel").pack(side="left")
        self.label(heading, "", "Hint.TLabel", textvariable=self.selected_count).pack(side="right")
        search = ttk.Frame(panel, style="Card.TFrame")
        search.grid(row=1, column=0, sticky="ew")
        self.label(search, "变量名或点名").pack(side="left", padx=(0, 8))
        self.entry(search, self.search, width=23).pack(side="left", fill="x", expand=True)
        commands = ttk.Frame(panel, style="Card.TFrame")
        commands.grid(row=2, column=0, sticky="ew", pady=(8, 4))
        ttk.Checkbutton(commands, text="仅看已选", variable=self.selected_only,
                        command=self.reset_filter, style="Card.TCheckbutton").pack(side="left")
        self.button(commands, "全选筛选结果", self.select_filtered).pack(side="left", padx=(10, 4))
        self.button(commands, "清空", self.clear_points).pack(side="right")

        groups_bar = ttk.Frame(panel, style="Card.TFrame")
        groups_bar.grid(row=3, column=0, sticky="ew", pady=(0, 7))
        self.label(groups_bar, "测点组").pack(side="left", padx=(0, 6))
        self.group_combo = ttk.Combobox(groups_bar, textvariable=self.group_name, state="readonly", width=11)
        self.group_combo.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.group_combo.bind("<<ComboboxSelected>>", lambda _event: self.apply_point_group())
        self.button(groups_bar, "保存", self.save_point_group).pack(side="left", padx=(0, 4))
        self.button(groups_bar, "删除", self.delete_point_group).pack(side="left")
        self.refresh_group_choices()

        table_frame = ttk.Frame(panel, style="Card.TFrame")
        table_frame.grid(row=4, column=0, sticky="nsew")
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)
        self.table = ttk.Treeview(table_frame, columns=("check", "tag", "period"), show="headings",
                                  selectmode="browse", height=9)
        self.table.heading("check", text="选")
        self.table.heading("tag", text="变量名（点名）", anchor="w")
        self.table.heading("period", text="原始周期")
        self.table.column("check", width=36, minwidth=32, anchor="center", stretch=False)
        self.table.column("tag", width=225, minwidth=100, anchor="w")
        self.table.column("period", width=78, minwidth=66, anchor="center", stretch=False)
        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scrollbar.set)
        self.table.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.table.tag_configure("chosen", background="#E2F2EF")
        self.table.bind("<Button-1>", self.on_table_click)
        self.table.bind("<Double-Button-1>", lambda event: "break")
        self.table.bind("<space>", self.on_table_space)
        self.table.bind("<Motion>", lambda event: self.show_point(self.table.identify_row(event.y)))

        details = ttk.Frame(panel, height=52, style="Card.TFrame")
        details.grid(row=5, column=0, sticky="ew", pady=(5, 0))
        details.pack_propagate(False)
        full_label = self.label(details, "", "Hint.TLabel", textvariable=self.point_info,
                                wraplength=310, justify="left")
        full_label.pack(anchor="nw", fill="x")
        details.bind("<Configure>", lambda event: full_label.configure(wraplength=max(1, event.width)))

        paging = ttk.Frame(panel, style="Card.TFrame")
        paging.grid(row=6, column=0, sticky="ew", pady=(3, 0))
        self.previous = self.button(paging, "上一页", lambda: self.move_page(-1))
        self.previous.pack(side="left")
        self.next = self.button(paging, "下一页", lambda: self.move_page(1))
        self.next.pack(side="right")
        self.label(paging, "", "Hint.TLabel", textvariable=self.page_text).pack(side="left", expand=True)
        self.render_points()

    def build_history(self, master):
        panel = ttk.Frame(master, style="Card.TFrame", padding=(13, 10))
        panel.grid(row=0, column=0, sticky="nsew", pady=(0, 9))
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(2, weight=1)
        title = ttk.Frame(panel, style="Card.TFrame")
        title.grid(row=0, column=0, sticky="ew")
        self.label(title, f"历史曲线（最多 {MAX_HISTORY_POINTS} 条）", "Title.TLabel").pack(side="left")
        self.button(title, "查询曲线", self.plot_selected, primary=True, lock=True).pack(side="right")
        self.button(title, "复位缩放", lambda: self.chart.reset_view()).pack(side="right", padx=(0, 8))

        self.history_layout = tk.StringVar(value="分图")
        layout = ttk.Combobox(title, textvariable=self.history_layout, values=("分图", "叠加"),
                              state="readonly", width=6)
        layout.pack(side="right", padx=(0, 8))
        layout.bind("<<ComboboxSelected>>", self.change_history_layout)

        span = ttk.Frame(panel, style="Card.TFrame")
        span.grid(row=1, column=0, sticky="ew", pady=(6, 4))
        for caption, variable, width in (("日期", self.day, 13), ("开始", self.start, 14),
                                         ("结束", self.end, 14)):
            self.label(span, caption).pack(side="left", padx=(0, 5))
            field = self.entry(span, variable, width, lock=True)
            field.pack(side="left", padx=(0, 10))
            field.bind("<Return>", lambda event: self.plot_selected())
        self.button(span, "归档全段", self.reset_query_range, lock=True).pack(side="left")
        self.button(span, "套用缩放时段", self.apply_chart_range, lock=True).pack(side="left", padx=(6, 0))
        self.button(span, "送入模型辨识", self.send_to_identification, lock=True).pack(side="left", padx=(6, 0))

        self.chart = HistoricalPlot(panel, MAX_HISTORY_POINTS)
        self.chart.grid(row=2, column=0, sticky="nsew")
        self.label(panel, "", "Hint.TLabel", textvariable=self.hint).grid(row=3, column=0, sticky="w")

    def build_export(self, master):
        panel = ttk.Frame(master, style="Card.TFrame", padding=(13, 9))
        panel.grid(row=1, column=0, sticky="ew")
        panel.columnconfigure(0, weight=1)
        toolbar = ttk.Frame(panel, style="Card.TFrame")
        toolbar.grid(row=0, column=0, sticky="ew")
        self.label(toolbar, "导出设置", "Title.TLabel").pack(side="left", padx=(0, 16))
        self.label(toolbar, "格式").pack(side="left", padx=(0, 5))
        fmt = ttk.Combobox(toolbar, textvariable=self.format, values=("CSV", "TSV"),
                           state="readonly", width=5)
        fmt.pack(side="left", padx=(0, 12))
        fmt.bind("<<ComboboxSelected>>", self.change_format)
        self.lock_controls.append(fmt)
        self.label(toolbar, "采样间隔（秒）").pack(side="left", padx=(0, 5))
        interval = ttk.Combobox(toolbar, textvariable=self.interval, width=9,
                                values=(ORIGINAL, "1", "2", "5", "10", "30", "60", "300"))
        interval.pack(side="left", padx=(0, 10))
        self.lock_controls.append(interval)
        self.quality_box = ttk.Checkbutton(toolbar, text="原始质量码", variable=self.quality,
                                           style="Card.TCheckbutton")
        self.quality_box.pack(side="left")
        self.button(toolbar, "导出所选", self.export_selected, primary=True, lock=True).pack(side="right")

        destination = ttk.Frame(panel, style="Card.TFrame")
        destination.grid(row=1, column=0, sticky="ew", pady=(5, 3))
        self.label(destination, "输出文件").pack(side="left", padx=(0, 8))
        self.entry(destination, self.output, lock=True).pack(side="left", fill="x", expand=True)
        self.button(destination, "另存为…", self.choose_output, lock=True).pack(side="left", padx=8)
        self.output_button = self.button(destination, "打开所在目录", self.open_output)
        self.output_button.pack(side="left")
        self.output_button.state(["disabled"])
        self.label(panel, "固定间隔取前值；原始采样保留各点时间戳。跨日结束可填完整日期时间，纯时间早于开始视为次日。",
                   "Hint.TLabel").grid(row=2, column=0, sticky="w")

    def show_help(self):
        messagebox.showinfo("MACS 数据处理帮助",
            "数据类型选「混合」可同看模拟量和开关量，事件按阶梯显示，合并导出请选固定间隔。\n"
            "历史曲线最多 16 条。可切换分图或叠加，叠加采用各曲线量程。\n"
            "跨日可输入完整日期时间，结束纯时间早于开始时按次日处理。\n"
            "原始导出保留各点采样时刻，异周期列为空表示该时刻无原始样本。\n"
            "开关量 snapshot 表示起点状态，同一时刻的 change 随后按顺序应用。\n"
            "非有限数值导出为空。原始质量码直接来自归档，厂商位定义尚待提供。\n"
            "训练区间自由仿真拟合度用于评估本窗口重现误差。\n"
            "config.json 可设置数据来源、Python 环境、导出确认阈值和自动滞后上限。\n"
            f"日志文件 {LOG_FILE}", parent=self.root)

    def source_dialog_directory(self):
        paths = parse_source_paths(self.source.get())
        if paths:
            path = paths[0]
            if path.is_dir():
                return str(path)
            if path.parent.is_dir():
                return str(path.parent)
        return str(FOLDER)

    def choose_zip(self):
        locations = filedialog.askopenfilenames(
            parent=self.root, title="选择历史归档 ZIP（按住 Ctrl/Shift 可多选跨天拼接）",
            initialdir=self.source_dialog_directory(),
            filetypes=(("ZIP", "*.zip"),))
        if locations:
            self.set_source("; ".join(locations))

    def choose_source(self):
        location = filedialog.askdirectory(parent=self.root, title="选择历史归档目录",
                                           initialdir=self.source_dialog_directory())
        self.set_source(location)

    def set_source(self, location):
        if location:
            self.source.set(location)
            self.output.set("")
            self.load_source()

    def load_source(self):
        if self.cancel is not None:
            return
        paths = parse_source_paths(self.source.get())
        if not paths or not all(is_archive_path(p) for p in paths):
            messagebox.showerror("数据来源", "请选择有效的历史 ZIP（支持多选）或解压目录。", parent=self.root)
            return
        resolved = []
        for path in paths:
            item = path.resolve()
            if item not in resolved:
                resolved.append(item)
        kind = KINDS[self.kind.get()]

        def load(cancel, report):
            if len(resolved) == 1:
                archive = open_archive(resolved[0], kind)
                check_cancel(cancel)
                return archive
            parts = []
            for idx, item in enumerate(resolved):
                check_cancel(cancel)
                report(idx / len(resolved), f"正在读取跨天归档 {idx + 1}/{len(resolved)}：{item.name}")
                parts.append(open_archive(item, kind))
            check_cancel(cancel)
            return stitch_archives(parts)

        self.run_job("正在读取测点目录", load, self.loaded_source)

    def loaded_source(self, archive):
        old_key = archive_source_key(self.archive)
        new_key = archive_source_key(archive)
        self.archive = archive
        self.search_keys = [normalize("NFKC", point.label).casefold() for point in archive.points]
        source_text = "; ".join(str(part.path) for part in archive.parts) if archive.parts else str(archive.path)
        self.source.set(source_text)
        if old_key is not None and old_key != new_key:
            self.output.set("")
        keep = old_key == new_key and archive.kind == "mixed"
        if keep:
            valid = {p.name for p in archive.points}
            self.selected.intersection_update(valid)
            self.selected_order = [name for name in self.selected_order if name in self.selected]
        else:
            self.selected.clear()
            self.selected_order.clear()
        self.selected_only.set(False)
        self.search.set("")
        self.reset_filter()
        self.chart.clear()
        self.hint.set("拖动选区或滚轮缩放，悬停查看数值")
        if not keep:
            self.reset_query_range()
        saved_paths = tuple(p.resolve() for p in parse_source_paths(STATE.get("source", "")))
        if not getattr(self, "_restored_query", False) and saved_paths == new_key:
            try:
                saved_start, saved_end = query_bounds(STATE.get("day", ""), STATE.get("start", ""),
                                                      STATE.get("end", ""), text_input_clock, timestamp_ms)
                if (archive.segments[0].start * 1000 <= saved_start <= saved_end
                        <= (archive.segments[-1].end + 1) * 1000 - 1):
                    for key in ("day", "start", "end"):
                        getattr(self, key).set(STATE[key])
            except ValueError:
                pass
        self._restored_query = True
        self.identification.source_changed()
        first = datetime.fromtimestamp(archive.segments[0].start, LOCAL_TZ)
        last = datetime.fromtimestamp(archive.segments[-1].end, LOCAL_TZ)
        named = sum(bool(point.description) for point in archive.points)
        medium = (f"跨天拼接（{len(archive.parts)} 个归档）" if archive.parts
                  else ("ZIP" if archive.path.is_file() else "目录"))
        self.source_info.set(f"{medium}  ·  {len(archive.points):,} 个测点  ·  已关联名称 {named:,}  ·  "
                             f"{len(archive.segments)} 个分段  ·  "
                             f"{first:%Y-%m-%d %H:%M:%S} 至 {last:%Y-%m-%d %H:%M:%S}")
        self.quality_box.state(["!disabled"] if archive.kind == "analog" else ["disabled"])
        self.status.set("测点已加载，点击列表中的行进行选择")

    def reset_query_range(self):
        if self.archive is None:
            return
        first = datetime.fromtimestamp(self.archive.segments[0].start, LOCAL_TZ)
        last = datetime.fromtimestamp(self.archive.segments[-1].end, LOCAL_TZ)
        self.day.set(first.date().isoformat())
        self.start.set(first.strftime("%H:%M:%S"))
        self.end.set(last.strftime("%Y-%m-%d %H:%M:%S" if last.date() != first.date() else "%H:%M:%S") + (".999" if self.archive.kind in ("digital", "mixed") else ""))

    def schedule_filter(self, *_args):
        if self.search_pending is not None:
            self.root.after_cancel(self.search_pending)
        self.search_pending = self.root.after(110, self.reset_filter)

    def reset_filter(self):
        if self.search_pending is not None:
            self.root.after_cancel(self.search_pending)
            self.search_pending = None
        terms = normalize("NFKC", self.search.get()).casefold().split()
        points = self.archive.points if self.archive else ()
        only_selected = self.selected_only.get()
        self.filtered = [index for index, point in enumerate(points)
                         if (not only_selected or point.name in self.selected)
                         and all(term in self.search_keys[index] for term in terms)]
        self.page = 0
        self.point_info.set(POINT_HINT)
        self.render_points()

    def render_points(self, preserve_scroll=False):
        scroll = self.table.yview()[0] if preserve_scroll else 0
        page_count = max(1, (len(self.filtered) + PAGE_SIZE - 1) // PAGE_SIZE)
        self.page = min(self.page, page_count - 1)
        begin = self.page * PAGE_SIZE
        wanted = self.filtered[begin:begin + PAGE_SIZE]
        wanted_ids = {str(index) for index in wanted}
        for row in self.table.get_children():
            if row not in wanted_ids:
                self.table.delete(row)
        for position, index in enumerate(wanted):
            point = self.archive.points[index]
            selected = point.name in self.selected
            period = f"{point.period_ms / 1000:g} s" if point.period_ms else "事件"
            values = ("✓" if selected else "", point.label, period)
            tags = ("chosen",) if selected else ()
            if self.table.exists(str(index)):
                self.table.item(str(index), values=values, tags=tags)
                self.table.move(str(index), "", position)
            else:
                self.table.insert("", position, iid=str(index), values=values, tags=tags)
        self.table.yview_moveto(scroll)
        self.update_point_counts()
        self.page_text.set(f"{len(self.filtered):,} 个 · {self.page + 1}/{page_count} 页")
        self.previous.state(["!disabled"] if self.page > 0 else ["disabled"])
        self.next.state(["!disabled"] if self.page + 1 < page_count else ["disabled"])

    def update_point_counts(self):
        self.selected_count.set(f"已选 {len(self.selected):,}")

    def move_page(self, offset):
        self.page += offset
        self.render_points()

    def on_table_click(self, event):
        if self.table.identify_region(event.x, event.y) in {"cell", "tree"}:
            row = self.table.identify_row(event.y)
            if row:
                self.table.focus_set()
                self.table.focus(row)
                self.toggle_row(row)
                return "break"

    def on_table_space(self, _event):
        self.toggle_row(self.table.focus())
        return "break"

    def show_point(self, row):
        if row:
            label = self.archive.points[int(row)].label
            if self.point_info.get() != label:
                self.point_info.set(label)

    def toggle_row(self, row):
        if not row:
            return
        point = self.archive.points[int(row)]
        self.show_point(row)
        if point.name in self.selected:
            self.selected.remove(point.name)
            self.selected_order = [name for name in self.selected_order if name != point.name]
        else:
            self.selected.add(point.name)
            if point.name not in self.selected_order:
                self.selected_order.append(point.name)
        if self.selected_only.get() and point.name not in self.selected:
            self.filtered.remove(int(row))
            self.render_points(preserve_scroll=True)
        else:
            checked = point.name in self.selected
            self.table.set(row, "check", "✓" if checked else "")
            self.table.item(row, tags=("chosen",) if checked else ())
            self.update_point_counts()

    def select_filtered(self):
        if self.search_pending is not None:
            self.reset_filter()
        if self.archive:
            for index in self.filtered:
                name = self.archive.points[index].name
                if name not in self.selected:
                    self.selected.add(name)
                    self.selected_order.append(name)
            self.render_points(preserve_scroll=True)

    def clear_points(self):
        self.selected.clear()
        self.selected_order.clear()
        self.reset_filter()

    def refresh_group_choices(self):
        names = sorted(self.point_groups)
        self.group_combo.configure(values=names)
        if self.group_name.get() not in self.point_groups:
            self.group_name.set(names[0] if names else "")

    def save_point_group(self):
        if not self.selected:
            messagebox.showinfo("保存测点组", "请先勾选至少一个测点，再保存为常用测点组。", parent=self.root)
            return
        initial = self.group_name.get().strip()
        name = simpledialog.askstring("保存常用测点组", "请输入测点组名称（同名将覆盖）：",
                                      initialvalue=initial, parent=self.root)
        if name is None:
            return
        name = name.strip()
        if not name:
            messagebox.showerror("保存测点组", "测点组名称不能为空。", parent=self.root)
            return
        ordered = [tag for tag in self.selected_order if tag in self.selected]
        remaining = [tag for tag in sorted(self.selected) if tag not in ordered]
        self.point_groups[name] = ordered + remaining
        save_point_groups(self.point_groups)
        self.group_name.set(name)
        self.refresh_group_choices()
        self.status.set(f"已保存测点组「{name}」（共 {len(self.point_groups[name])} 个测点）")

    def apply_point_group(self, group_name=None):
        name = (group_name if group_name is not None else self.group_name.get()).strip()
        tags = self.point_groups.get(name)
        if not tags:
            return
        if self.archive is None:
            messagebox.showinfo("应用测点组", "请先加载历史数据，再应用测点组。", parent=self.root)
            return
        available = {point.name for point in self.archive.points}
        matched = [tag for tag in tags if tag in available]
        missing = len(tags) - len(matched)
        if not matched:
            messagebox.showwarning("应用测点组", f"测点组「{name}」中的测点在当前归档中均未找到。", parent=self.root)
            return
        self.selected = set(matched)
        self.selected_order = list(matched)
        self.render_points(preserve_scroll=True)
        note = f"（{missing} 个不在当前归档）" if missing else ""
        self.status.set(f"已应用测点组「{name}」：选中 {len(matched)} 个测点{note}")

    def delete_point_group(self):
        name = self.group_name.get().strip()
        if not name or name not in self.point_groups:
            return
        if not messagebox.askyesno("删除测点组", f"确定删除常用测点组「{name}」吗？", parent=self.root):
            return
        del self.point_groups[name]
        save_point_groups(self.point_groups)
        self.group_name.set("")
        self.refresh_group_choices()
        self.status.set(f"已删除测点组「{name}」")

    def apply_chart_range(self):
        if self.chart.view is None:
            messagebox.showinfo("套用缩放时段", "请先查询历史曲线并拖动选区或滚轮缩放，再套用当前视窗时段。", parent=self.root)
            return
        left, right = self.chart.view
        day_text, start_text, end_text = format_range_fields(left, right, LOCAL_TZ)
        self.day.set(day_text)
        self.start.set(start_text)
        self.end.set(end_text)
        self.status.set(f"已套用当前曲线视窗时段：{day_text} {start_text} 至 {end_text}")

    def send_to_identification(self):
        if self.archive is None:
            messagebox.showinfo("送入模型辨识", "请先加载历史数据并勾选 2 个测点。", parent=self.root)
            return
        if len(self.selected) != 2:
            messagebox.showinfo("送入模型辨识",
                                f"请先在左侧测点列表中勾选 2 个测点（当前已选 {len(self.selected)} 个），"
                                "分别作为控制量 x 和被控量 y。", parent=self.root)
            return
        by_name = {point.name: point for point in self.archive.points}
        ordered = [by_name[tag] for tag in self.selected_order if tag in self.selected and tag in by_name]
        for point in self.archive.points:
            if point.name in self.selected and point not in ordered:
                ordered.append(point)
        if self.chart.view is not None and self.chart.view != self.chart.home:
            range_fields = format_range_fields(*self.chart.view, LOCAL_TZ)
            range_note = "当前曲线缩放时段"
        else:
            range_fields = (self.day.get(), self.start.get(), self.end.get())
            range_note = "当前查询时段"
        self.identification.receive_from_history(ordered[0], ordered[1], range_fields)
        self.tabs.select(self.identification)
        self.status.set(f"已将 2 个测点与{range_note}送入模型辨识（如 x/y 顺序相反可点击「互换 x/y」）")

    def current_archive(self):
        if self.archive is None:
            raise ValueError("请先加载历史数据")
        entered = tuple(p.resolve() for p in parse_source_paths(self.source.get()))
        if not entered or entered != archive_source_key(self.archive) or KINDS[self.kind.get()] != self.archive.kind:
            raise ValueError("数据来源或数据类型有变动，请点击「加载数据」")
        return self.archive

    def parameters(self):
        archive = self.current_archive()
        start, end = query_bounds(self.day.get(), self.start.get(), self.end.get(),
                                  text_input_clock, timestamp_ms)
        return archive, tuple(self.selected), start, end

    def run_archive_job(self, label, archive, names, start, end, operation, on_success):
        span = (self.day.get(), self.start.get(), self.end.get())
        search = self.search.get()

        def work(cancel, report):
            resolved = archive_for_period(archive, names, start, end, cancel)
            return resolved, operation(resolved, cancel, report)

        def done(payload):
            resolved, result = payload
            stitched = bool(resolved.parts)
            switched = (not stitched) and resolved.path != archive.path
            if switched:
                self.loaded_source(resolved)
                for variable, value in zip((self.day, self.start, self.end), span):
                    variable.set(value)
                self.selected = set(names)
                self.selected_order = list(names)
                self.search.set(search)
                self.reset_filter()
            on_success(result)
            if stitched:
                self.status.set(f"已跨天拼接 {archive_label(resolved)} · " + self.status.get())
            elif switched:
                self.status.set(f"已按查询日期切换到 {resolved.path.name} · " + self.status.get())

        self.run_job(label, work, done)

    def plot_selected(self):
        if self.cancel is not None:
            return
        try:
            archive, names, start, end = self.parameters()
            if not 1 <= len(names) <= MAX_HISTORY_POINTS:
                raise ValueError(f"请勾选 1 至 {MAX_HISTORY_POINTS} 个测点查询历史曲线")
        except ValueError as error:
            messagebox.showerror("历史查询", friendly_error(error), parent=self.root)
            return

        def work(resolved, cancel, report):
            traces = query_history(resolved, names, start, end, cancel, report)
            report(0.95, "正在准备曲线")
            levels = []
            for trace in traces:
                check_cancel(cancel)
                levels.append(trace_levels(trace, start, end))
            return traces, levels

        def show(payload):
            traces, levels = payload
            self.chart.show(traces, start, end, levels=levels)
            self.update_history_hint()
            self.status.set(f"历史查询完成 · {sum(len(trace.times) for trace in traces):,} 个记录点")

        self.run_archive_job("正在核对归档日期并查询历史曲线", archive, names, start, end, work, show)

    def change_history_layout(self, _event=None):
        self.chart.set_overlay(self.history_layout.get() == "叠加")
        self.update_history_hint()

    def update_history_hint(self):
        if self.chart.traces:
            mode = ("叠加 · 纵轴为各曲线可见范围的 0–100%" if self.chart.overlay else "分图 · 各自纵轴，共用时间范围")
            self.hint.set(f"{len(self.chart.traces)} 条曲线  ·  {mode}  ·  悬停读原值，拖动或滚轮缩放")

    def suggested_output(self):
        folder = self.archive.path if self.archive else Path(self.source.get().strip() or FOLDER)
        day = self.day.get().replace("-", "")
        span = "-".join(clock.get().replace(":", "").replace(".", "_").replace(" ", "_").strip() for clock in (self.start, self.end))
        kind = KINDS[self.kind.get()]
        return folder.parent / f"{day}_{kind}_{span}.{self.format.get().lower()}"

    def choose_output(self):
        suggestion = Path(self.output.get()) if self.output.get().strip() else self.suggested_output()
        fmt = self.format.get()
        filename = filedialog.asksaveasfilename(
            parent=self.root, title="选择导出文件", initialdir=str(suggestion.parent),
            initialfile=suggestion.name, defaultextension=f".{fmt.lower()}",
            filetypes=((fmt, f"*.{fmt.lower()}"),))
        if filename:
            self.output.set(filename)

    def change_format(self, _event):
        if self.output.get().strip():
            current = Path(self.output.get().strip())
            if current.suffix.lower() in {".csv", ".tsv"}:
                self.output.set(str(current.with_suffix(f".{self.format.get().lower()}")))

    def open_output(self):
        if self.result_file is not None:
            try:
                os.startfile(self.result_file.parent)
            except OSError as error:
                messagebox.showerror("打开所在目录", str(error), parent=self.root)

    def export_selected(self):
        if self.cancel is not None:
            return
        try:
            archive, names, start, end = self.parameters()
            if not names:
                raise ValueError("请勾选要导出的测点，或使用「全选筛选结果」")
            target_archive = archive_for_period(archive, names, start, end, threading.Event())
            step = sampling_interval(self.interval.get().strip())
            fmt = self.format.get().lower()
            quality = target_archive.kind == "analog" and self.quality.get()
            output_text = self.output.get().strip().strip('"')
            output = Path(output_text).expanduser() if output_text else self.suggested_output()
            if not output.suffix:
                output = output.with_suffix(f".{fmt}")
            if output.suffix.lower() != f".{fmt}":
                raise ValueError(f"输出文件后缀应为 .{fmt}")
            if not output.is_absolute():
                output = archive.path.parent / output
            output = output.resolve()
            if not output_text:
                given = output
                number = 2
                while output.exists():
                    output = given.with_stem(f"{given.stem}_{number}")
                    number += 1
            if output.exists():
                raise ValueError("输出已存在，请选择其他文件名")
        except (OSError, ValueError) as error:
            messagebox.showerror("导出设置", str(error), parent=self.root)
            return

        try:
            rows, columns, cells, size = export_estimate(target_archive, names, start, end, step, quality)
            target_folder = output.parent
            while not target_folder.exists():
                target_folder = target_folder.parent
            free = shutil.disk_usage(target_folder).free
        except (OSError, ValueError) as error:
            messagebox.showerror("导出预检", friendly_error(error), parent=self.root)
            return
        if cells >= CONFIG.get("export_confirm_cells", 10_000_000) or size >= CONFIG.get("export_confirm_bytes", 500_000_000) or size > free:
            summary = (f"预计最多 {rows:,} 行 × {columns:,} 列，约 {size / 1e9:.2f} GB。\n"
                       f"目标磁盘剩余 {free / 1e9:.2f} GB。估算按保守上界，实际大小随值和事件数量变化。\n\n是否继续导出？")
            if not messagebox.askyesno("大规模导出确认", summary, parent=self.root):
                return

        def done(count):
            self.result_file = output
            self.output_button.state(["!disabled"])
            self.status.set(f"导出完成 · {count:,} 行 · {output.name}")
            messagebox.showinfo("导出完成", f"已写入 {count:,} 行。\n\n{output}", parent=self.root)

        self.run_archive_job("正在核对归档日期并准备导出", archive, names, start, end,
                             lambda resolved, cancel, report: save_export(
                                 resolved, names, start, end, step, quality, fmt, output, cancel, report), done)

    def run_job(self, label, work, on_success):
        self.cancel = cancel = threading.Event()
        self.status.set(label)
        self.progress.set(0)
        self.cancel_button.state(["!disabled"])
        for widget in self.lock_controls:
            widget.state(["disabled"])

        def report(fraction, text):
            self.jobs.put(("progress", fraction, text))

        def worker():
            try:
                result = work(cancel, report)
                self.jobs.put(("success", on_success, result))
            except Cancelled:
                self.jobs.put(("cancelled",))
            except Exception as error:
                self.jobs.put(("error", friendly_error(error)))

        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        try:
            while True:
                try:
                    message = self.jobs.get_nowait()
                except queue.Empty:
                    break
                if message[0] == "progress":
                    if not self.cancel.is_set():
                        self.progress.set(message[1] * 100)
                        self.status.set(message[2])
                    continue
                self.cancel = None
                self.cancel_button.state(["disabled"])
                for widget in self.lock_controls:
                    widget.state(["!disabled"])
                if self.closing:
                    self.root.destroy()
                    return
                if message[0] == "success":
                    self.progress.set(100)
                    message[1](message[2])
                elif message[0] == "cancelled":
                    self.progress.set(0)
                    self.status.set("任务已取消")
                else:
                    self.progress.set(0)
                    self.status.set("任务未完成")
                    messagebox.showerror("任务未完成", message[1], parent=self.root)
        except Exception as error:
            self.status.set("界面更新失败，可重新提交任务")
            messagebox.showerror("界面更新失败", friendly_error(error), parent=self.root)
        finally:
            try:
                if self.root.winfo_exists():
                    self.root.after(60, self.poll)
            except tk.TclError:
                pass

    def cancel_job(self):
        if self.cancel is not None:
            self.cancel.set()
            self.cancel_button.state(["disabled"])
            self.status.set("正在取消任务")

    def remember(self):
        save_state({key: getattr(self, key).get() for key in
                    ("source", "kind", "format", "interval", "quality", "day", "start", "end")})

    def on_close(self):
        self.remember()
        if self.cancel is None:
            self.root.destroy()
        elif messagebox.askyesno("关闭窗口", "仍有任务在运行。要取消任务并关闭窗口吗？",
                                parent=self.root):
            self.closing = True
            self.cancel_job()


def launch_desktop():
    if sys.version_info < (3, 9):
        return 1
    executable = Path(sys.executable).with_name("pythonw.exe")
    if not all(find_spec(dependency) for dependency in ("numpy", "scipy", "matplotlib", "PIL")):
        runtime = Path(CONFIG.get("python_executable", sys.executable))
        windowless = runtime.with_name("pythonw.exe")
        if windowless.is_file():
            runtime = windowless
        if runtime.is_file():
            executable = runtime
    subprocess.Popen([str(executable), "-B", "-X", "utf8", str(Path(__file__).resolve())])
    return 0


def main():
    if os.name == "nt":
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            pass
    root = tk.Tk()

    def show_callback_error(_kind, value, _stack):
        messagebox.showerror("界面错误", friendly_error(value), parent=root)

    root.report_callback_exception = show_callback_error
    App(root)
    root.mainloop()


if __name__ == "__main__":
    if sys.argv[1:] == ["--launch"]:
        raise SystemExit(launch_desktop())
    try:
        main()
    except Exception:
        logger.exception("Application startup failed")
        details = traceback.format_exc()
        if os.name == "nt":
            ctypes.windll.user32.MessageBoxW(None, details, "MACS 启动失败", 0x10)
        else:
            raise
