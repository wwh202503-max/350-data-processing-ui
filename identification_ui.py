"""Offline plant identification page for the MACS desktop app."""

import math
import tkinter as tk
from io import BytesIO
from tkinter import messagebox, ttk
from unicodedata import normalize

from archive_ops import Trace, archive_for_period, archive_label, stamp_text
from history_chart import COLORS, OVERLAY_DASH, HistoryChart
from macs_decoder import LOCAL_TZ
from model_math import one_decimal, three_significant
from app_support import format_range_fields, logger, query_bounds


MODEL_LINE_WIDTH = 2.5
AUTO_DELAY = "自动辨识滞后"
GAIN_DIRECTIONS = {"不限制": 0, "正增益": 1, "负增益": -1}
POINT_SAMPLING = "按测点周期"


class FormulaView(ttk.Frame):
    def __init__(self, master):
        super().__init__(master, style="Card.TFrame", padding=(0, 4, 0, 0))
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.scale = max(1.0, min(1.5, self.winfo_fpixels("1i") / 96))
        self.canvas = tk.Canvas(self, width=250, height=round(89 * self.scale),
                                bg="#EFF6F7", highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.scroller = ttk.Scrollbar(self, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(xscrollcommand=self.scroller.set)
        self.canvas.bind("<Configure>", self.layout)
        self.image = None
        self.message = "运行辨识后显示公式"
        self.canvas_item = self.canvas.create_text(16, 45, text=self.message, anchor="w",
                                                   fill="#486475", font=("Microsoft YaHei UI", 10))

    def show(self, formula="", message="运行辨识后显示公式", prepared=None):
        self.message = message
        self.image = None
        if formula:
            from PIL import Image, ImageTk
            from model_math import render_formula
            data = prepared if prepared is not None else render_formula(formula, self.scale)
            with Image.open(BytesIO(data)) as image:
                self.image = ImageTk.PhotoImage(image, master=self.canvas)
            self.canvas.configure(height=max(round(89 * self.scale), self.image.height() + 24))
        self.canvas.delete("all")
        if self.image is not None:
            self.canvas_item = self.canvas.create_image(17, 45, anchor="w", image=self.image)
        else:
            self.canvas_item = self.canvas.create_text(
                16, 45, text=self.message, anchor="w", fill="#486475",
                font=("Microsoft YaHei UI", 10))
        self.canvas.xview_moveto(0)
        self.layout()

    def layout(self, _event=None):
        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        if self.image is None:
            self.canvas.itemconfigure(self.canvas_item, width=max(30, width - 32))
            needed = width
        else:
            needed = self.image.width() + 34
        scrolling = self.image is not None and width > 1 and needed > width
        scroll_height = self.scroller.winfo_reqheight() if scrolling else 0
        self.canvas.coords(self.canvas_item, 17, (height - scroll_height) / 2)
        self.canvas.configure(scrollregion=(0, 0, max(width, needed), height))
        if scrolling:
            self.scroller.place(rely=1, relwidth=1, anchor="sw")
        else:
            self.scroller.place_forget()


class IdentificationPage(ttk.Frame):
    def __init__(self, master, app, parse_clock, to_milliseconds, parse_interval):
        super().__init__(master, style="Page.TFrame", padding=(0, 8, 0, 0))
        self.app = app
        self.parse_clock = parse_clock
        self.to_milliseconds = to_milliseconds
        self.parse_interval = parse_interval
        self.input_point = self.output_point = None
        self.input_label = tk.StringVar()
        self.output_label = tk.StringVar()
        self.day = tk.StringVar()
        self.start = tk.StringVar()
        self.end = tk.StringVar()
        self.order = tk.StringVar(value="1")
        self.delay = tk.StringVar(value=AUTO_DELAY)
        self.gain_direction = tk.StringVar(value="不限制")
        self.interval = tk.StringVar(value=POINT_SAMPLING)
        self.simulation_check = tk.BooleanVar(value=True)
        self.metric = tk.StringVar(value="训练区间仿真 RMSE —     MAE —     拟合度 —")
        self.plot_hint = tk.StringVar(value="悬停读数，拖动选区或滚轮缩放")
        self.result_summary = tk.StringVar(value="有结果后可复制全套模型")
        self.result = None
        self.build()

    def caption(self, master, text, style="Card.TLabel", **kwargs):
        return self.app.label(master, text, style, **kwargs)

    def build(self):
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)
        settings = ttk.Frame(self, style="Card.TFrame", padding=(13, 10))
        settings.grid(row=0, column=0, sticky="ns", padx=(0, 10))
        settings.columnconfigure(1, weight=1)
        self.caption(settings, "辨识设置", "Title.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(2, 8))
        self.app.button(settings, "互换 x/y", self.swap_points, lock=True).grid(
            row=0, column=2, sticky="e", pady=(2, 8))
        for row, title, label, is_input in ((1, "控制量 x", self.input_label, True),
                                            (3, "被控量 y", self.output_label, False)):
            self.caption(settings, title).grid(row=row, column=0, columnspan=2, sticky="w")
            self.app.button(settings, "选测点…", lambda value=is_input: self.choose_point(value),
                            lock=True).grid(row=row, column=2, sticky="e", pady=(0, 2))
            entry = ttk.Entry(settings, textvariable=label, state="readonly", width=32)
            entry.grid(row=row + 1, column=0, columnspan=3, sticky="ew", pady=(0, 6))

        bar = ttk.Frame(settings, height=1, style="Page.TFrame")
        bar.grid(row=5, column=0, columnspan=3, sticky="ew", pady=7)
        entries = (
            ("日期", self.day),
            ("开始时间", self.start),
            ("结束时间", self.end),
            ("模型阶次", self.order),
            ("输入滞后（样本）", self.delay),
            ("增益方向", self.gain_direction),
            ("模型步长（秒）", self.interval),
        )
        for row, (title, variable) in enumerate(entries, 6):
            self.caption(settings, title).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
            if variable is self.order:
                control = ttk.Spinbox(settings, from_=1, to=8, textvariable=variable, width=13)
                self.app.lock_controls.append(control)
            elif variable is self.delay:
                control = ttk.Combobox(settings, textvariable=variable, values=(AUTO_DELAY, "0"), width=13)
                self.app.lock_controls.append(control)
            elif variable is self.gain_direction:
                control = ttk.Combobox(settings, textvariable=variable, values=tuple(GAIN_DIRECTIONS),
                                       state="readonly", width=13)
                self.app.lock_controls.append(control)
            else:
                control = self.app.entry(settings, variable, width=13, lock=True)
            control.grid(row=row, column=1, columnspan=2, sticky="ew", pady=2)
        options = ttk.Frame(settings, style="Card.TFrame")
        options.grid(row=13, column=0, columnspan=3, sticky="ew", pady=(3, 6))
        self.app.button(options, "沿用查询时段", self.copy_range, lock=True).pack(side="left")
        check = ttk.Checkbutton(options, text="仿真校正", variable=self.simulation_check,
                                style="Card.TCheckbutton")
        check.pack(side="right", padx=(4, 0))
        self.app.lock_controls.append(check)
        hint = "滞后可自动辨识或手填。一阶模型步长可细于输出原始周期，误差按实测输出计算。"
        self.caption(settings, hint, "Hint.TLabel", wraplength=230, justify="left").grid(
            row=14, column=0, columnspan=3, sticky="w", pady=(2, 8))
        self.app.button(settings, "开始辨识", self.run, primary=True, lock=True).grid(
            row=15, column=0, columnspan=3, sticky="ew")

        content = ttk.Frame(self, style="Page.TFrame")
        content.grid(row=0, column=1, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(0, weight=1)

        plot = ttk.Frame(content, style="Card.TFrame", padding=(12, 8))
        plot.grid(row=0, column=0, sticky="nsew", pady=(0, 8))
        plot.columnconfigure(0, weight=1)
        plot.rowconfigure(1, weight=1)
        plot_title = ttk.Frame(plot, style="Card.TFrame")
        plot_title.grid(row=0, column=0, sticky="ew")
        self.caption(plot_title, "辨识与同区间仿真", "Title.TLabel").pack(side="left")
        self.app.button(plot_title, "复位缩放", lambda: self.chart.reset_view()).pack(side="right")
        self.app.button(plot_title, "套用缩放时段", self.apply_chart_range, lock=True).pack(side="right", padx=(0, 6))
        self.legend = ttk.Frame(plot_title, style="Card.TFrame")
        self.legend.pack(side="right", padx=(10, 18))
        for index, caption in enumerate(("控制量", "实际输出", "估计输出")):
            item = ttk.Frame(self.legend, style="Card.TFrame")
            item.pack(side="left", padx=(8, 0))
            swatch = tk.Canvas(item, width=28, height=16, bg="#FFFFFF", highlightthickness=0)
            swatch.pack(side="left", padx=(0, 4))
            style = {"dash": OVERLAY_DASH} if index == 2 else {}
            swatch.create_line(1, 8, 27, 8, fill=COLORS[index], width=MODEL_LINE_WIDTH, **style)
            self.caption(item, caption, "Hint.TLabel").pack(side="left")
        self.chart = HistoryChart(plot, "等待辨识", "选择控制量和被控量，设置时段后开始辨识",
                                  line_width=MODEL_LINE_WIDTH)
        self.chart.grid(row=1, column=0, sticky="nsew")
        self.caption(plot, "", "Hint.TLabel", textvariable=self.plot_hint).grid(row=2, column=0, sticky="w")

        result = ttk.Frame(content, style="Card.TFrame", padding=(12, 8))
        result.grid(row=1, column=0, sticky="ew")
        result.columnconfigure(0, weight=1)
        result_top = ttk.Frame(result, style="Card.TFrame")
        result_top.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.caption(result_top, "传递函数与仿真误差", "Title.TLabel").pack(side="left")
        self.copy_button = self.app.button(result_top, "复制模型", self.copy_model)
        self.copy_button.pack(side="right")
        self.copy_button.state(["disabled"])
        self.caption(result_top, "", "Card.TLabel", textvariable=self.metric,
                     font=("Microsoft YaHei UI", 11, "bold")).pack(side="left", padx=14)
        self.formula_tabs = ttk.Notebook(result)
        self.formula_tabs.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(3, 0))
        self.formula_views = {}
        for key, caption in (("continuous", "连续传函"), ("discrete", "离散传函"),
                             ("equation", "差分方程")):
            self.formula_views[key] = FormulaView(self.formula_tabs)
            self.formula_tabs.add(self.formula_views[key], text=caption)
        diagnostics = ttk.Frame(self.formula_tabs, style="Card.TFrame", padding=(0, 4, 0, 0))
        diagnostics.columnconfigure(0, weight=1)
        diagnostics.rowconfigure(0, weight=1)
        self.formula_tabs.add(diagnostics, text="拟合诊断")
        self.model_box = tk.Text(diagnostics, height=4, width=45, relief="flat", padx=10, pady=6,
                                 wrap="char", font=("Microsoft YaHei UI", 10), bg="#EFF6F7",
                                 fg="#193446", highlightthickness=0, state="disabled")
        self.model_box.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(diagnostics, orient="vertical", command=self.model_box.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.model_box.configure(yscrollcommand=scroll.set)
        footer = self.caption(result, "", "Hint.TLabel", textvariable=self.result_summary,
                              wraplength=480, justify="left")
        footer.grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        result.bind("<Configure>", lambda event: footer.configure(wraplength=max(150, event.width - 24)))

    def copy_range(self):
        self.day.set(self.app.day.get())
        self.start.set(self.app.start.get())
        self.end.set(self.app.end.get())

    def source_changed(self):
        archive = self.app.archive
        by_name = {point.name: point for point in archive.points} if archive is not None else {}
        if self.input_point is not None and self.input_point.name in by_name:
            self.set_point(True, by_name[self.input_point.name])
        else:
            self.input_point = None
            self.input_label.set("")
        if self.output_point is not None and self.output_point.name in by_name:
            self.set_point(False, by_name[self.output_point.name])
        else:
            self.output_point = None
            self.output_label.set("")
        self.copy_range()
        self.clear_result()

    def swap_points(self):
        if self.input_point is None and self.output_point is None:
            return
        self.input_point, self.output_point = self.output_point, self.input_point
        self.input_label.set(self.input_point.label if self.input_point else "")
        self.output_label.set(self.output_point.label if self.output_point else "")
        self.app.status.set("已互换控制量 x 与被控量 y")

    def apply_chart_range(self):
        if self.chart.view is None:
            messagebox.showinfo("套用缩放时段", "请先运行辨识并拖动选区或滚轮缩放曲线，再套用当前视窗时段。",
                                parent=self.app.root)
            return
        day_text, start_text, end_text = format_range_fields(*self.chart.view, LOCAL_TZ)
        self.day.set(day_text)
        self.start.set(start_text)
        self.end.set(end_text)
        self.app.status.set(f"已将辨识时段设为当前曲线视窗：{day_text} {start_text} 至 {end_text}")

    def receive_from_history(self, input_point, output_point, range_fields):
        self.set_point(True, input_point)
        self.set_point(False, output_point)
        day_text, start_text, end_text = range_fields
        self.day.set(day_text)
        self.start.set(start_text)
        self.end.set(end_text)

    def clear_result(self):
        self.result = None
        self.chart.clear()
        self.metric.set("训练区间仿真 RMSE —     MAE —     拟合度 —")
        self.plot_hint.set("悬停读数，拖动选区或滚轮缩放")
        self.result_summary.set("有结果后可复制全套模型")
        for view in self.formula_views.values():
            view.show()
        self.write_model("")
        self.copy_button.state(["disabled"])

    def choose_point(self, is_input):
        try:
            archive = self.app.current_archive()
        except ValueError as error:
            messagebox.showerror("选择测点", str(error), parent=self.app.root)
            return
        popup = tk.Toplevel(self.app.root)
        popup.title("选择控制量 x" if is_input else "选择被控量 y")
        popup.geometry("690x490")
        popup.minsize(500, 350)
        popup.transient(self.app.root)
        popup.columnconfigure(0, weight=1)
        popup.rowconfigure(1, weight=1)
        box = ttk.Frame(popup, style="Card.TFrame", padding=12)
        box.grid(row=0, column=0, sticky="ew")
        self.caption(box, "变量名或点名").pack(side="left", padx=(0, 10))
        filter_text = tk.StringVar(master=popup)
        entry = ttk.Entry(box, textvariable=filter_text)
        entry.pack(side="left", fill="x", expand=True)
        ribbon = ttk.Frame(popup, style="Card.TFrame", padding=(12, 0, 12, 0))
        ribbon.grid(row=1, column=0, sticky="nsew")
        ribbon.columnconfigure(0, weight=1)
        ribbon.rowconfigure(0, weight=1)
        tree = ttk.Treeview(ribbon, columns=("point", "period"), show="headings", selectmode="browse")
        tree.heading("point", text="变量名（点名）", anchor="w")
        tree.heading("period", text="原始周期")
        tree.column("point", width=470, anchor="w")
        tree.column("period", width=80, anchor="center", stretch=False)
        tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(ribbon, orient="vertical", command=tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        tree.configure(yscrollcommand=scrollbar.set)
        footer = ttk.Frame(popup, style="Card.TFrame", padding=12)
        footer.grid(row=2, column=0, sticky="ew")
        count = tk.StringVar(master=popup)
        self.caption(footer, "", "Hint.TLabel", textvariable=count).pack(side="left")

        def accept(_event=None):
            selected = tree.selection()
            if selected:
                self.set_point(is_input, archive.points[int(selected[0])])
                popup.destroy()

        self.app.button(footer, "选定测点", accept, primary=True).pack(side="right")
        self.app.button(footer, "取消", popup.destroy).pack(side="right", padx=(0, 8))

        def fill(*_args):
            tokens = normalize("NFKC", filter_text.get()).casefold().split()
            matched = [index for index, key in enumerate(self.app.search_keys)
                       if all(token in key for token in tokens)]
            tree.delete(*tree.get_children())
            for index in matched[:250]:
                point = archive.points[index]
                period = f"{point.period_ms / 1000:g} 秒" if point.period_ms else "事件"
                tree.insert("", "end", iid=str(index), values=(point.label, period))
            if len(matched) == 1:
                tree.selection_set(str(matched[0]))
            count.set(f"{len(matched):,} 个匹配" + (" · 显示前 250 个" if len(matched) > 250 else ""))

        filter_text.trace_add("write", fill)
        fill()
        popup.bind("<Escape>", lambda _event: popup.destroy())
        popup.bind("<Return>", accept)
        tree.bind("<Double-Button-1>", accept)
        popup.grab_set()
        entry.focus_set()

    def set_point(self, is_input, point):
        if is_input:
            self.input_point = point
            self.input_label.set(point.label)
        else:
            self.output_point = point
            self.output_label.set(point.label)

    def run(self):
        if self.app.cancel is not None:
            return
        try:
            archive = self.app.current_archive()
            if self.input_point is None or self.output_point is None:
                raise ValueError("请分别选择控制量和被控量。")
            if self.input_point.name == self.output_point.name:
                raise ValueError("控制量和被控量须选择不同的测点。")
            start, end = query_bounds(self.day.get(), self.start.get(), self.end.get(),
                                      self.parse_clock, self.to_milliseconds)
            if start >= end:
                raise ValueError("结束时间须晚于开始时间。")
            interval_text = self.interval.get().strip()
            step = 0 if interval_text in {POINT_SAMPLING, "自动"} else self.parse_interval(interval_text)
            order = int(self.order.get())
            delay_text = normalize("NFKC", self.delay.get()).strip()
            if delay_text.casefold() in {AUTO_DELAY, "自动", "auto"}:
                delay = None
            elif delay_text.isascii() and delay_text.isdecimal() and len(delay_text) <= 3:
                delay = int(delay_text)
            else:
                raise ValueError("输入滞后请选「自动辨识滞后」或填写 0–600 个样本。")
            if not 1 <= order <= 8 or (delay is not None and not 0 <= delay <= 600):
                raise ValueError("阶次填 1–8，输入滞后请选「自动辨识滞后」或填写 0–600 个样本。")
        except (OSError, ValueError) as error:
            messagebox.showerror("辨识设置", str(error), parent=self.app.root)
            return
        input_point, output_point = self.input_point, self.output_point
        simulation_check = self.simulation_check.get()
        gain_sign = GAIN_DIRECTIONS[self.gain_direction.get()]
        formula_scale = self.formula_views["continuous"].scale

        def work(cancel, progress):
            try:
                from identification import Settings, identify_archive, model_text
                from model_math import model_formulas
            except ImportError as error:
                raise ValueError("模型辨识需要 NumPy 和 SciPy。请通过一键启动脚本启动项目自带运行环境。") from error
            resolved = archive_for_period(archive, (input_point.name, output_point.name), start, end, cancel)
            settings = Settings(order=order, delay=delay, interval_ms=step,
                                simulation_check=simulation_check, gain_sign=gain_sign)
            result = identify_archive(resolved, input_point.name, output_point.name, start, end, settings,
                                      cancel, progress)
            formulas = model_formulas(result)
            times = result.times.tolist()
            def values(source):
                return [value if math.isfinite(value) else None for value in source.tolist()]
            actual = values(result.actual)
            actual_trace = Trace(output_point.name, result.interval_ms, times, actual, "实际输出")
            if result.measurement_stride > 1:
                raw_times, raw_values = zip(*[(stamp, value) for stamp, value in zip(times, actual) if value is not None])
                actual_trace = Trace(output_point.name, output_point.period_ms, list(raw_times), list(raw_values),
                                     f"实际输出（{output_point.period_ms / 1000:g} 秒原始采样）")
            chart = [
                Trace(input_point.name, result.interval_ms, times, values(result.inputs), f"控制量 {input_point.label}"),
                actual_trace,
                Trace("estimated", result.interval_ms, times, values(result.estimate), "估计输出"),
            ]
            from model_math import render_formula
            images = {}
            for name in ("continuous", "discrete", "equation"):
                try:
                    images[name] = render_formula(getattr(formulas, name), formula_scale)
                except Exception:
                    logger.exception("Could not render %s formula", name)
                    images[name] = b""
            from identification import residual_diagnostics
            source_note = (f"已跨天拼接 {archive_label(resolved)}" if resolved.parts
                           else f"已按日期读取 {resolved.path.name}" if resolved.path != archive.path else "")
            return result, model_text(result), formulas, chart, images, residual_diagnostics(result), source_note

        self.clear_result()
        self.app.run_job("正在读取辨识数据", work, lambda result: self.show_result(
            result, input_point, output_point))

    def show_result(self, model, input_point, output_point):
        from identification import PAPER, offset_diagnostics
        result, equations, formulas, chart, images, residual_note, source_note = model
        self.result = result
        times = chart[0].times
        self.chart.show(chart, times[0], times[-1], groups=((0,), (1, 2)))
        search = result.delay_search
        delay_kind = "自动估计" if search is not None else "手动设定"
        delay_seconds = one_decimal(result.delay * result.interval_ms / 1000)
        lag_note = f"输入滞后{delay_kind} {result.delay} 样本（{delay_seconds} 秒）"
        self.plot_hint.set(f"同一时段辨识与自由仿真  ·  {lag_note}")

        metrics = result.metrics
        mixed = result.measurement_stride > 1
        score_total = len(chart[1].times) if mixed else len(times)
        period_note = (f"模型步长 {result.interval_ms / 1000:g} 秒 / 输出实测周期 {output_point.period_ms / 1000:g} 秒"
                       if mixed else f"采样周期 {result.interval_ms / 1000:g} 秒")
        if metrics is not None:
            coverage = (f"{period_note}  ·  实测评分 {metrics.count:,}/{score_total:,} 点"
                        if mixed else f"仿真覆盖 {metrics.count:,}/{score_total:,} 点")
            ambiguity = "  ·  滞后候选接近" if search is not None and search.near_ties else ""
            self.plot_hint.set(f"{coverage}  ·  {lag_note}{ambiguity}")
            rmse = three_significant(metrics.rmse)
            mae = three_significant(metrics.mae)
            fit = f"{three_significant(metrics.fit)}%" if math.isfinite(metrics.fit) else "—"
            self.metric.set(f"训练区间仿真 RMSE {rmse}     MAE {mae}     拟合度 {fit}")
            fit_note = f"训练区间自由仿真 {metrics.count:,}/{score_total:,} 点，RMSE={rmse}，MAE={mae}，拟合度={fit}"
        else:
            reason = "训练区间自由仿真发散" if result.diverged else "有效仿真点不足"
            self.metric.set(reason)
            fit_note = reason
        if result.pole_radius >= 1:
            self.plot_hint.set(f"{self.plot_hint.get()}  ·  模型缺少渐近稳定性")
        eq, discrete, continuous = equations
        zoh = (f"ZOH 回代相对误差 {three_significant(result.continuous.roundtrip_error)}"
               if result.continuous is not None else "ZOH 转换诊断见模型")
        offset_notes = offset_diagnostics(result)
        warnings = [line for line in offset_notes.splitlines() if line.startswith("警告")]
        self.result_summary.set("  ".join(warnings) if warnings else (formulas.summary or zoh))
        for name in ("continuous", "discrete", "equation"):
            image = images[name]
            self.formula_views[name].show(getattr(formulas, name) if image else "",
                                          formulas.summary if name == "continuous" else "公式渲染失败，模型可通过复制查看",
                                          prepared=image)
        lower, upper = result.forgetting
        forgetting = f"，遗忘因子 {lower:.10g}–{upper:.10g}" if lower is not None else ""
        stability = "，极点不在单位圆内" if result.pole_radius >= 1 else ""
        context = (
            f"控制量 {input_point.label}\n被控量 {output_point.label}\n"
            f"时段 {stamp_text(times[0], bool(result.interval_ms % 1000))} 至 "
            f"{stamp_text(times[-1], bool(result.interval_ms % 1000))}\n"
        )
        diagnostics = (
            f"Ts={result.interval_ms / 1000:g} s，{lag_note}。"
            "传递函数描述输入到输出的增量关系，常数项保留在差分方程。\n"
            f"{fit_note}\n"
            f"辨识 {result.train_count:,} 点，降权 {result.downweighted:,} 点，"
            f"残差尺度 {three_significant(result.sigma)}{forgetting}，最大离散极点模 {result.pole_radius:.6g}{stability}。\n"
            f"{zoh}。\n"
            + ("混合周期按照一阶差分方程在相邻真实输出之间逐步递推。"
               if mixed else f"参数辨识参考 {PAPER}。\n滞后局部搜索参考 Björklund（2003），报告 LiTH-ISY-R-2536。")
        )
        direction = next(text for text, value in GAIN_DIRECTIONS.items() if value == result.gain_sign)
        if result.gain_sign:
            self.plot_hint.set(f"{self.plot_hint.get()}  ·  {direction}约束")
        display_notes = [
            lag_note,
            f"静态增益方向　{direction}。",
            "纯滞后为 d×采样周期。一阶采用 K·exp(−Ls)/(Ts+1)，离散驱动取上一保持区间的输入。",
            "时段前的历史用于提供滞后输入和初始化输出。误差统计所选时段内可仿真的点。",
            f"辨识 {result.train_count:,} 点  ·  {period_note}  ·  {zoh}",
            result.calibration,
        ]
        if metrics is not None:
            sample_label = "原始实测输出" if mixed else "所选时段采样点"
            display_notes.append(f"自由仿真误差覆盖 {metrics.count:,}/{score_total:,} 个{sample_label}。")
        if search is not None:
            peaks = "、".join(str(delay) for delay in search.seeds)
            seed_label = "粗搜索初值" if mixed else "相关初值"
            sample_label = "实测点对" if mixed else "样本"
            display_notes.insert(1, f"{seed_label} {peaks} · 在 0–{search.upper_bound} 样本范围内局部比较 "
                                    f"{search.searched} 个候选 · 共用 {search.compare_count:,} 个{sample_label}。")
            if search.near_ties:
                error_label = "实测间隔预测" if mixed else "一步"
                display_notes.insert(2, f"另有 {search.near_ties} 个候选的{error_label}误差与最小值相差约 1% 以内。")
                if search.simulation_candidates:
                    display_notes.insert(3, f"在相同采样点比较了 {search.simulation_candidates} 个稳定一阶自由仿真。滞后仍是该时段估计值。")
            elif search.searched == 1:
                display_notes.insert(2, "当前有效样本长度仅支持比较一个滞后候选。")
        if result.one_step is not None:
            label = "相邻实测点间预测" if mixed else "同区间一步预测"
            display_notes.append(f"{label} RMSE " + three_significant(result.one_step.rmse))
            if metrics is not None and metrics.rmse > 4 * result.one_step.rmse:
                display_notes.append(f"{label}从实测输出开始。本段自由仿真误差显著大于该预测误差。")
        if result.baseline_metrics is not None:
            baseline = result.baseline_metrics
            old_fit = f"{three_significant(baseline.fit)}%" if math.isfinite(baseline.fit) else "—"
            display_notes.append(f"校正前训练区间仿真 RMSE {three_significant(baseline.rmse)}，拟合度 {old_fit}")
        top = f"{eq}\n{discrete}\n{continuous}\n\n"
        display_notes.append(offset_notes)
        display_notes.append("一阶整段仿真校正采用可分离最小二乘思路，极点固定时用 Huber 加权估计 b、c。"
                             "方法参考 Golub & Pereyra (2003), DOI 10.1088/0266-5611/19/2/201。")
        display_notes.append(residual_note)
        self.write_model("\n".join(display_notes))
        self.copy_text = context + top + formulas.physical_values + "\n" + "\n".join(display_notes) + "\n\n" + diagnostics
        self.copy_button.state(["!disabled"])
        base_status = "模型辨识完成" if result.continuous is not None else "已显示辨识诊断，连续传函不可用"
        self.app.status.set(f"{source_note} · {base_status}" if source_note else base_status)

    def write_model(self, text):
        self.model_box.configure(state="normal")
        self.model_box.delete("1.0", "end")
        self.model_box.insert("1.0", text)
        self.model_box.configure(state="disabled")

    def copy_model(self):
        if self.result is not None:
            self.clipboard_clear()
            self.clipboard_append(self.copy_text)
            self.app.status.set("已复制差分方程、传递函数和同区间误差")
