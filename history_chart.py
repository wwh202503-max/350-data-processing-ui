"""Synchronized time-series charts with no plotting dependencies."""

import tkinter as tk
from bisect import bisect_left, bisect_right
from datetime import datetime
from math import ceil, isqrt
from io import BytesIO
from tkinter.font import Font

from macs_decoder import LOCAL_TZ


INK = "#193446"
MUTED = "#526979"
GRID = "#DDE8EC"
BAND = "#F6FAFA"
COLORS = (
    "#007A73", "#2468AC", "#A95A13", "#7650A3", "#BD414C", "#4F781F", "#A63C89", "#366160",
    "#4555AB", "#8F551E", "#017D9E", "#64413A", "#79345C", "#557027", "#A53421", "#3C5470",
)
OVERLAY_DASH = (5, 3)
TIME_STEPS = (1, 2, 5, 10, 20, 50, 100, 200, 500,
              1000, 2000, 5000, 10000, 15000, 30000, 60000,
              120000, 300000, 600000, 900000, 1800000,
              3600000, 7200000, 14400000, 21600000, 43200000)


def time_label(stamp, millis=False):
    seconds, decimal = divmod(stamp, 1000)
    clock = datetime.fromtimestamp(seconds, LOCAL_TZ).strftime("%H:%M:%S")
    return f"{clock}.{decimal:03d}" if millis else clock


def visible_runs(trace, left, right):
    times, values = trace.times, trace.values
    start = max(0, bisect_left(times, left) - 1)
    stop = min(len(times), bisect_right(times, right) + 1)
    last = None
    run = []
    for idx in range(start, stop):
        stamp, value = times[idx], values[idx]
        gap = trace.period_ms and last is not None and stamp - last > trace.period_ms
        if (value is None or gap) and run:
            yield run
            run = []
        if value is not None:
            run.append((stamp, value))
        last = stamp
    if run:
        yield run


def clip_run(run, left, right, hold_previous):
    if run[-1][0] < left or run[0][0] > right:
        return []
    if len(run) < 2:
        return run

    def boundary(first, second, stamp):
        if hold_previous:
            return stamp, first[1]
        fraction = (stamp - first[0]) / (second[0] - first[0])
        return stamp, first[1] + fraction * (second[1] - first[1])

    if run[0][0] < left:
        if run[1][0] == left:
            run.pop(0)
        else:
            run[0] = boundary(run[0], run[1], left)
    if len(run) > 1 and run[-1][0] > right:
        run[-1] = boundary(run[-2], run[-1], right)
    return run


def pixel_envelope(run, x_for_time):
    """Include first, minimum, maximum and last values in each screen pixel."""
    bucket = None
    first = low = high = last = None
    for index, (stamp, value) in enumerate(run):
        x_pixel = int(x_for_time(stamp))
        item = (index, stamp, value)
        if bucket != x_pixel:
            if first is not None:
                yield from sorted({first, low, high, last})
            bucket = x_pixel
            first = low = high = last = item
        else:
            if value < low[2]:
                low = item
            if value > high[2]:
                high = item
            last = item
    if first is not None:
        yield from sorted({first, low, high, last})


def trace_levels(trace, start, end):
    levels = [list(visible_runs(trace, start, end))]
    while sum(len(run) for run in levels[-1]) > 4000:
        reduced = []
        for run in levels[-1]:
            points = []
            for first in range(0, len(run), 16):
                block = run[first:first + 16]
                selected = {0, len(block) - 1,
                            min(range(len(block)), key=lambda i: block[i][1]),
                            max(range(len(block)), key=lambda i: block[i][1])}
                points.extend(block[i] for i in sorted(selected))
            reduced.append(points)
        if sum(map(len, reduced)) >= sum(map(len, levels[-1])):
            break
        levels.append(reduced)
    return levels


def sample_at(trace, stamp):
    index = bisect_right(trace.times, stamp) - 1
    if index < 0 or stamp > trace.times[-1]:
        return None
    if trace.period_ms and stamp - trace.times[index] >= trace.period_ms:
        return None
    return trace.values[index]


class HistoryChart(tk.Canvas):
    def __init__(self, master, empty_title="历史曲线", empty_text="选择最多 4 个测点，再点击「查询曲线」",
                 *, line_width=1.5):
        super().__init__(master, bg="#FFFFFF", highlightthickness=0, width=660, height=420)
        self.empty_title = empty_title
        self.empty_text = empty_text
        self.line_width = line_width
        self.traces = []
        self.groups = ()
        self.home = self.view = None
        self.bounds = None
        self.lanes = []
        self.drag_start = None
        self.pending = None
        self.levels = []
        self.wheel_pending = None
        self.title_font = Font(self, family="Microsoft YaHei UI", size=9, weight="bold")
        self.bind("<Configure>", self.on_resize)
        self.bind("<Motion>", self.on_motion)
        self.bind("<Leave>", lambda event: self.delete("ruler"))
        self.bind("<ButtonPress-1>", self.on_press)
        self.bind("<B1-Motion>", self.on_drag)
        self.bind("<ButtonRelease-1>", self.on_release)
        self.bind("<Double-Button-1>", self.reset_view)
        self.bind("<MouseWheel>", self.on_wheel)

    def show(self, traces, start, end, groups=None, *, levels=None):
        self.traces = traces
        self.levels = levels if levels is not None else [trace_levels(trace, start, end) for trace in traces]
        self.groups = groups or [(number,) for number in range(len(traces))]
        self.home = (start, end) if start < end else (start - 500, end + 500)
        self.view = self.home
        self.drag_start = None
        self.draw()

    def clear(self):
        self.traces = []
        self.home = self.view = None
        self.levels = []
        self.drag_start = None
        self.draw()

    def on_resize(self, _event):
        if self.pending is not None:
            self.after_cancel(self.pending)
        self.pending = self.after(70, self.draw)

    def trace_title(self, trace, width):
        label = trace.label or trace.name
        if self.title_font.measure(label) <= width:
            return label
        suffix = f"（{trace.name}）"
        if label.endswith(suffix) and self.title_font.measure("…" + suffix) < width:
            label = label[:-len(suffix)]
        else:
            suffix = ""
        while label and self.title_font.measure(label + "…" + suffix) > width:
            label = label[:-1]
        return label + "…" + suffix

    def draw(self):
        if self.pending is not None:
            self.after_cancel(self.pending)
            self.pending = None
        self.delete("all")
        self.bounds = None
        width, height = self.winfo_width(), self.winfo_height()
        if not self.traces or width < 160 or height < 140:
            self.create_text(width / 2, height / 2 - 14, text=self.empty_title,
                             fill=INK, font=("Microsoft YaHei UI", 14, "bold"))
            self.create_text(width / 2, height / 2 + 13,
                             text=self.empty_text,
                             fill=MUTED, font=("Microsoft YaHei UI", 10))
            return

        left, right = self.view
        x0, x1, y0, y1 = 78, width - 22, 8, height - 34
        self.bounds = (x0, x1, y0, y1)
        self.lanes = [None] * len(self.traces)
        band_height = (y1 - y0) / len(self.groups)

        def x_for_time(stamp):
            return x0 + (stamp - left) * (x1 - x0) / (right - left)

        ideal = (right - left) / max(2, (x1 - x0) // 134)
        step = next((value for value in TIME_STEPS if value >= ideal), TIME_STEPS[-1])
        edge_spacing = (right - left) * 90 / (x1 - x0)
        interior = [stamp for stamp in range(left + (-left) % step, right, step)
                    if left + edge_spacing < stamp < right - edge_spacing]
        ticks = [left, *interior, right]
        for lane, group in enumerate(self.groups):
            band_top = y0 + lane * band_height
            top = band_top + 23
            bottom = band_top + band_height - 9
            self.create_rectangle(x0, top, x1, bottom, outline="", fill=BAND)
            for stamp in ticks:
                x = x_for_time(stamp)
                self.create_line(x, top, x, bottom, fill=GRID)
            runs = []
            cell = (x1 - x0) / len(group)
            for slot, number in enumerate(group):
                trace = self.traces[number]
                self.lanes[number] = (band_top, x0 + (slot + 1) * cell - 2)
                title = self.trace_title(trace, cell - 88)
                self.create_text(x0 + slot * cell, band_top + 10, text=title, anchor="w",
                                 fill=COLORS[number], font=self.title_font)
                runs.extend((number, run) for run in self.trace_runs(number, x1 - x0))
            if not runs:
                self.create_text((x0 + x1) / 2, (top + bottom) / 2, text="该时段无数据",
                                 fill=MUTED, font=("Microsoft YaHei UI", 9))
                continue

            minimum = min(min(value for _, value in run) for _, run in runs)
            maximum = max(max(value for _, value in run) for _, run in runs)
            if minimum == maximum:
                pad = max(abs(minimum) * 0.05, 0.5)
            else:
                pad = (maximum - minimum) * 0.08
            lower, upper = minimum - pad, maximum + pad

            def y_for_value(value):
                return bottom - (value - lower) * (bottom - top) / (upper - lower)

            guides = (minimum,) if minimum == maximum else (minimum, (minimum + maximum) / 2, maximum)
            if bottom - top < 56 and len(guides) == 3:
                guides = guides[::2]
            for value in guides:
                y = y_for_value(value)
                self.create_line(x0, y, x1, y, fill=GRID)
                self.create_text(x0 - 7, y, text=f"{value:.5g}", anchor="e", fill=MUTED,
                                 font=("Segoe UI", 8))
            for number, run in runs:
                dash = OVERLAY_DASH if len(group) > 1 and number == group[-1] else ()
                self.draw_trace(number, run, x_for_time, y_for_value, dash)

        self.create_line(x0, y1, x1, y1, fill=GRID)
        for stamp in ticks:
            x = x_for_time(stamp)
            self.create_line(x, y1, x, y1 + 4, fill=MUTED)
            anchor = "w" if x < x0 + 43 else "e" if x > x1 - 43 else "center"
            self.create_text(x, y1 + 16, text=time_label(stamp, step < 1000), anchor=anchor,
                             font=("Segoe UI", 8), fill=MUTED)

    def trace_runs(self, number, plot_width):
        left, right = self.view
        trace = self.traces[number]
        level = self.levels[number][0]
        for candidate in self.levels[number][1:]:
            visible = sum(bisect_right(run, (right, float("inf"))) -
                          bisect_left(run, (left, float("-inf"))) for run in candidate)
            if visible < plot_width * 2:
                break
            level = candidate
        for run in level:
            first = max(0, bisect_left(run, (left, float("-inf"))) - 1)
            stop = min(len(run), bisect_right(run, (right, float("inf"))) + 1)
            if first < stop:
                clipped = clip_run(run[first:stop], left, right, not trace.period_ms)
                if clipped:
                    yield clipped

    def curve_coordinates(self, number, run, x_for_time, y_for_value):
        coordinates = []
        for _, stamp, value in pixel_envelope(run, x_for_time):
            x, y = x_for_time(stamp), y_for_value(value)
            if coordinates and not self.traces[number].period_ms:
                coordinates.extend((x, coordinates[-1]))
            coordinates.extend((x, y))
        return coordinates

    def draw_trace(self, number, run, x_for_time, y_for_value, dash=()):
        color = COLORS[number]
        coordinates = self.curve_coordinates(number, run, x_for_time, y_for_value)
        if len(coordinates) > 2:
            self.create_line(*coordinates, fill=color, width=self.line_width, dash=dash,
                             tags=("curve", f"trace-{number}"))
        elif coordinates:
            x, y = coordinates
            self.create_oval(x - 2.5, y - 2.5, x + 2.5, y + 2.5, fill=color, outline="",
                             tags=("curve", f"trace-{number}"))

    def time_at(self, x):
        x0, x1, _, _ = self.bounds
        left, right = self.view
        return left + round((max(x0, min(x, x1)) - x0) * (right - left) / (x1 - x0))

    def on_motion(self, event):
        self.delete("ruler")
        if self.bounds is None or self.drag_start is not None:
            return
        x0, x1, y0, y1 = self.bounds
        if not (x0 <= event.x <= x1 and y0 <= event.y <= y1):
            return
        stamp = self.time_at(event.x)
        self.create_line(event.x, y0, event.x, y1, fill="#678591", dash=(3, 3), tags="ruler")
        label_x = max(x0 + 50, min(event.x, x1 - 50))
        label = self.create_text(label_x, y1 + 16, text=time_label(stamp, True), fill="white",
                                 font=("Segoe UI", 9, "bold"), tags="ruler")
        xa, ya, xb, yb = self.bbox(label)
        box = self.create_rectangle(xa - 5, ya - 2, xb + 5, yb + 2, fill=INK, outline="", tags="ruler")
        self.tag_raise(label, box)
        for number, trace in enumerate(self.traces):
            value = sample_at(trace, stamp)
            text = f"{value:.7g}" if value is not None else "—"
            band_top, right_edge = self.lanes[number]
            self.create_text(right_edge, band_top + 10, anchor="e", text=text,
                             fill=COLORS[number], font=("Segoe UI", 9, "bold"), tags="ruler")

    def on_press(self, event):
        if self.bounds and self.bounds[0] <= event.x <= self.bounds[1]:
            self.delete("ruler")
            self.drag_start = event.x

    def on_drag(self, event):
        if self.drag_start is None:
            return
        self.delete("selection")
        x0, x1, y0, y1 = self.bounds
        endpoint = max(x0, min(x1, event.x))
        self.create_rectangle(self.drag_start, y0, endpoint, y1, fill="#74BEB5", stipple="gray25",
                              outline="#007A73", tags="selection")

    def on_release(self, event):
        self.delete("selection")
        start, self.drag_start = self.drag_start, None
        if start is not None and abs(event.x - start) >= 8:
            left, right = sorted((self.time_at(start), self.time_at(event.x)))
            if left < right:
                self.view = (left, right)
                self.draw()

    def on_wheel(self, event):
        if self.bounds is None or not self.bounds[0] <= event.x <= self.bounds[1]:
            return
        x0, x1, _, _ = self.bounds
        left, right = self.view
        earliest, latest = self.home
        fraction = (event.x - x0) / (x1 - x0)
        span = round((right - left) * (0.72 if event.delta > 0 else 1.4))
        span = min(max(span, 20), latest - earliest)
        anchor = self.time_at(event.x)
        new_left = max(earliest, min(round(anchor - span * fraction), latest - span))
        self.view = (new_left, new_left + span)
        if self.wheel_pending is None:
            self.wheel_pending = self.after(35, self.draw_wheel)

    def draw_wheel(self):
        self.wheel_pending = None
        self.draw()

    def reset_view(self, _event=None):
        if self.home is not None:
            self.drag_start = None
            self.view = self.home
            self.draw()


def grid_shape(count):
    columns = isqrt(count)
    if columns * columns < count:
        columns += 1
    return ceil(count / columns), columns


def curve_limits(runs):
    if not runs:
        return None
    return (min(min(value for _, value in run) for run in runs),
            max(max(value for _, value in run) for run in runs))


CURSOR_INTERVAL_MS = 25


class HistoricalPlot(HistoryChart):
    """Layout for the historical query tab, with a shared time viewport."""

    def __init__(self, master, max_traces):
        super().__init__(master, empty_text=f"选择最多 {max_traces} 个测点，再点击「查询曲线」")
        self.overlay = False
        self.panels = []
        self.readouts = []
        self.legend = []
        self.axis_font = ("Segoe UI", 8)
        self.overlay_image = None
        self.cursor_pending = None
        self.cursor_event = None
        self.bind("<Motion>", self.schedule_motion)
        self.bind("<Leave>", self.clear_cursor)

    def set_overlay(self, enabled):
        self.overlay = enabled
        self.drag_start = None
        self.draw()

    def panel_at(self, event):
        for x0, x1, top, bottom in self.panels:
            if x0 <= event.x <= x1 and top <= event.y <= bottom:
                return x0, x1, top, bottom
        return None

    def time_x(self, stamp, bounds):
        left, right = self.view
        x0, x1, _, _ = bounds
        return x0 + (stamp - left) * (x1 - x0) / (right - left)

    def draw_axes(self, bounds, guides, painter=None):
        x0, x1, top, bottom = bounds
        if painter is None:
            self.create_rectangle(x0, top, x1, bottom, outline="", fill=BAND)
        for fraction, label in guides:
            y = bottom - fraction * (bottom - top)
            if painter is None:
                self.create_line(x0, y, x1, y, fill=GRID)
            else:
                painter.line((0, y - top, x1 - x0, y - top), fill=GRID)
            self.create_text(x0 - 5, y, text=label, anchor="e", fill=MUTED, font=self.axis_font)
        left, right = self.view
        ideal = (right - left) / max(2, (x1 - x0) // 112)
        spacing = next((value for value in TIME_STEPS if value >= ideal), TIME_STEPS[-1])
        margin = (right - left) * 72 / (x1 - x0)
        ticks = [left, *(stamp for stamp in range(left + (-left) % spacing, right, spacing)
                         if left + margin < stamp < right - margin), right]
        for index, stamp in enumerate(ticks):
            x = self.time_x(stamp, bounds)
            if painter is None:
                self.create_line(x, top, x, bottom + 3, fill=GRID)
            else:
                painter.line((x - x0, 0, x - x0, bottom - top), fill=GRID)
                self.create_line(x, bottom, x, bottom + 3, fill=GRID)
            anchor = "w" if index == 0 else "e" if index == len(ticks) - 1 else "center"
            self.create_text(x, bottom + 11, text=time_label(stamp, spacing < 1000 and x1 - x0 > 140),
                             anchor=anchor, font=self.axis_font, fill=MUTED)

    def draw_curves(self, number, runs, bounds, limits, painter=None):
        left, _, top, bottom = bounds
        low, high = limits
        x_origin, y_origin = (0, 0) if painter is None else (left, top)

        def x_for_time(stamp):
            return self.time_x(stamp, bounds) - x_origin

        def y_for_value(value):
            if low == high:
                return (top + bottom) / 2 - y_origin
            return bottom - y_origin - (value - low) * (bottom - top) / (high - low)

        for run in runs:
            if painter is None:
                self.draw_trace(number, run, x_for_time, y_for_value)
            else:
                coordinates = self.curve_coordinates(number, run, x_for_time, y_for_value)
                color = COLORS[number]
                if len(coordinates) > 2:
                    painter.line(coordinates, fill=color, width=ceil(self.line_width))
                elif coordinates:
                    x, y = coordinates
                    painter.ellipse((x - 2, y - 2, x + 2, y + 2), fill=color)

    def draw(self):
        self.clear_cursor()
        self.panels = []
        self.readouts = []
        self.legend = []
        width, height = self.winfo_width(), self.winfo_height()
        if not self.traces or width < 160 or height < 140:
            super().draw()
            self.overlay_image = None
            return
        if self.pending is not None:
            self.after_cancel(self.pending)
            self.pending = None
        self.delete("all")
        self.overlay_image = None
        self.bounds = None
        if self.overlay:
            self.draw_overlay(width, height)
        else:
            self.draw_grid(width, height)

    def draw_grid(self, width, height):
        rows, columns = grid_shape(len(self.traces))
        tile_width, tile_height = (width - 8) / columns, (height - 6) / rows
        if tile_width < 116 or tile_height < 46:
            self.create_text(width / 2, height / 2, text="请增大窗口以显示全部分图", fill=MUTED)
            return
        for number, trace in enumerate(self.traces):
            row, column = divmod(number, columns)
            x, y = 4 + column * tile_width, 3 + row * tile_height
            x0, x1 = x + 50, x + tile_width - 13
            top, bottom = y + 24, y + tile_height - 19
            bounds = (x0, x1, top, bottom)
            self.panels.append(bounds)
            self.create_text(x + 3, y + 9, text=self.trace_title(trace, tile_width - 14),
                             anchor="w", fill=COLORS[number], font=self.title_font)
            self.legend.append((x, y, x + tile_width - 8, top, number))
            runs = list(self.trace_runs(number, x1 - x0))
            limits = curve_limits(runs)
            if not trace.period_ms and limits is not None and 0 <= limits[0] <= limits[1] <= 1:
                limits = (0, 1)
            guides = []
            if limits is not None:
                low, high = limits
                pad = (high - low) * 0.08 if low != high else max(abs(low) * 0.05, 0.5)
                scale = (low - pad, high + pad)
                markers = (low,) if low == high else (low, high)
                if low != high and bottom - top >= 74:
                    markers = (low, (low + high) / 2, high)
                guides = [((value - scale[0]) / (scale[1] - scale[0]), f"{value:.5g}") for value in markers]
                self.draw_axes(bounds, guides)
                self.draw_curves(number, runs, bounds, scale)
            else:
                self.draw_axes(bounds, guides)
                self.create_text((x0 + x1) / 2, (top + bottom) / 2, text="该时段无数据",
                                 fill=MUTED, font=self.axis_font)
            self.readouts.append((x1 - 3, top + 7))

    def draw_overlay(self, width, height):
        from PIL import Image, ImageDraw

        columns = min(4, max(1, (width - 16) // 143), len(self.traces))
        legend_width = (width - 16) / columns
        legend_height = 33 * ceil(len(self.traces) / columns)
        bounds = (48, width - 17, 12 + legend_height, height - 21)
        x0, x1, top, bottom = bounds
        if bottom <= top:
            self.create_text(width / 2, height / 2, text="请增大窗口以显示叠加曲线", fill=MUTED)
            return
        self.panels.append(bounds)
        # Keep the traces in one static image so moving the cursor only blits
        # pixels instead of repainting every line segment in the Tk canvas.
        pixels = Image.new("RGB", (x1 - x0 + 1, bottom - top + 1), BAND)
        painter = ImageDraw.Draw(pixels)
        self.draw_axes(bounds, [(0, "0%"), (0.5, "50%"), (1, "100%")], painter)
        for number, trace in enumerate(self.traces):
            row, column = divmod(number, columns)
            x, y = 8 + column * legend_width, 5 + row * 33
            self.create_line(x, y + 6, x + 16, y + 6, fill=COLORS[number], width=2)
            self.create_text(x + 21, y + 6, text=self.trace_title(trace, legend_width - 29),
                             anchor="w", fill=COLORS[number], font=self.title_font)
            self.legend.append((x, y, x + legend_width - 4, y + 31, number))
            runs = list(self.trace_runs(number, x1 - x0))
            limits = curve_limits(runs)
            if not trace.period_ms and limits is not None and 0 <= limits[0] <= limits[1] <= 1:
                limits = (0, 1)
            if limits is not None:
                self.draw_curves(number, runs, bounds, limits, painter)
                text = f"{limits[0]:.6g} ~ {limits[1]:.6g}"
            else:
                text = "该时段无数据"
            self.create_text(x + 21, y + 22, text=text, anchor="w", fill=MUTED, font=self.axis_font)
            self.readouts.append((x + legend_width - 8, y + 22))
        image_bytes = BytesIO()
        pixels.save(image_bytes, format="PPM")
        self.overlay_image = tk.PhotoImage(master=self, data=image_bytes.getvalue(), format="PPM")
        self.create_image(x0, top, anchor="nw", image=self.overlay_image, tags="overlay-curves")

    def clear_cursor(self, _event=None):
        if self.cursor_pending is not None:
            self.after_cancel(self.cursor_pending)
            self.cursor_pending = None
        self.cursor_event = None
        self.delete("ruler")

    def schedule_motion(self, event):
        self.cursor_event = event
        if self.cursor_pending is None:
            self.cursor_pending = self.after(CURSOR_INTERVAL_MS, self.update_cursor)

    def update_cursor(self):
        self.cursor_pending = None
        event, self.cursor_event = self.cursor_event, None
        if event is not None:
            self.on_motion(event)

    def on_motion(self, event):
        self.delete("ruler")
        if self.drag_start is not None:
            return
        self.bounds = self.panel_at(event)
        if self.bounds is None:
            for x0, top, x1, bottom, number in self.legend:
                if x0 <= event.x <= x1 and top <= event.y <= bottom:
                    trace = self.traces[number]
                    self.draw_hover_label(trace.label or trace.name, event.x, bottom + 12)
                    break
            return
        stamp = self.time_at(event.x)
        for bounds in self.panels:
            _, _, top, bottom = bounds
            x = self.time_x(stamp, bounds)
            self.create_line(x, top, x, bottom, fill="#678591", dash=(3, 3), tags="ruler")
        self.draw_hover_label(time_label(stamp, True), event.x, self.bounds[3] + 11)
        for number, trace in enumerate(self.traces):
            value = sample_at(trace, stamp)
            text = f"{value:.7g}" if value is not None else "—"
            x, y = self.readouts[number]
            self.draw_hover_label(text, x, y, anchor="e", color=COLORS[number], background="#F6FAFA")

    def draw_hover_label(self, text, x, y, *, anchor="center", color="white", background=INK):
        font = self.title_font
        width = font.measure(text)
        if anchor == "center":
            x = max(width / 2 + 4, min(self.winfo_width() - width / 2 - 4, x))
        label = self.create_text(x, y, text=text, fill=color, anchor=anchor, font=font, tags="ruler")
        xa, ya, xb, yb = self.bbox(label)
        box = self.create_rectangle(xa - 2, ya - 1, xb + 2, yb + 1, fill=background,
                                    outline="", tags="ruler")
        self.tag_raise(label, box)

    def on_press(self, event):
        self.clear_cursor()
        self.bounds = self.panel_at(event)
        super().on_press(event)

    def on_wheel(self, event):
        if self.drag_start is None:
            self.bounds = self.panel_at(event)
            super().on_wheel(event)
