"""Query and export operations for the Windows MACS history viewer."""

import csv
import heapq
import math
import os
import tempfile
from bisect import bisect_left
from datetime import datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from struct import unpack
from typing import NamedTuple

from macs_decoder import (
    ANALOG_SAMPLE,
    DIGITAL_EVENT,
    DIGITAL_STATE,
    LOCAL_TZ,
    Segment,
    find_segments,
    open_input,
    read_analog_groups,
    read_digital_archive,
    read_point_descriptions,
    read_tag_names,
)


MAX_HISTORY_POINTS = 16


class Cancelled(Exception):
    pass


class Point(NamedTuple):
    name: str
    period_ms: int
    description: str = ""

    @property
    def label(self):
        return f"{self.description}（{self.name}）" if self.description else self.name


class Archive(NamedTuple):
    path: Path
    kind: str
    segments: tuple[Segment, ...]
    points: tuple[Point, ...]
    sources: tuple["Archive", ...] = ()
    parts: tuple["Archive", ...] = ()


def archive_label(archive):
    if not archive.parts:
        return archive.path.name
    if len(archive.parts) <= 3:
        return " + ".join(part.path.name for part in archive.parts)
    return f"{archive.parts[0].path.name} … {archive.parts[-1].path.name}（共 {len(archive.parts)} 天）"


class Trace(NamedTuple):
    name: str
    period_ms: int
    times: list[int]
    values: list
    label: str = ""


def check_cancel(cancel):
    if cancel.is_set():
        raise Cancelled()


def open_archive(path, kind):
    if kind == "mixed":
        analog = open_archive(path, "analog")
        digital = open_archive(path, "digital")
        overlap = {p.name for p in analog.points}.intersection(p.name for p in digital.points)
        if overlap:
            raise ValueError(f"两类归档存在同名测点 {min(overlap)}，请分别查询")
        return Archive(path, kind, analog.segments, analog.points + digital.points, (analog, digital))
    with open_input(path) as files:
        segments = tuple(find_segments(files, kind))
        first = segments[0]
        with files.open(first.path) as source:
            header = source.read(24)
            if len(header) != 24:
                raise ValueError(f"{first.path.name} 的文件头不完整")
            configuration = unpack("<I", header[20:])[0]
            if kind == "analog":
                source.seek(0)
                groups = read_analog_groups(source, first)
        if kind == "analog":
            points = tuple(Point(tag, group.period_ms) for group in groups for tag in group.tags)
        else:
            data = read_digital_archive(files, first.path)
            points = tuple(Point(tag, 0) for tag in read_tag_names(data.tags, 2, first.path))
        descriptions = read_point_descriptions(files, configuration, (point.name for point in points))
    points = tuple(Point(point.name, point.period_ms, descriptions.get(point.name)
                         or descriptions.get(point.name.rsplit(".", 1)[0], "")) for point in points)
    return Archive(path, kind, segments, points)



def validate_archive_range(archive, start, end):
    first = archive.segments[0].start * 1000
    last = (archive.segments[-1].end + 1) * 1000 - 1
    if start < first or end > last:
        raise ValueError(
            f"查询时段 {stamp_text(start)} 至 {stamp_text(end)}。\n"
            f"当前归档 {archive.path.name} 覆盖 {stamp_text(first)} 至 {stamp_text(last)}。\n"
            "请选择覆盖该时段的 ZIP，或点击“归档全段”恢复有效查询范围。")
    if not any(intersects(segment, start, end) for segment in archive.segments):
        raise ValueError("查询时段位于归档分段缺口内，请调整查询时段。")


def _find_day_archive(folder, day):
    zip_path = folder / (day.strftime("%Y%m%d") + ".zip")
    if zip_path.is_file():
        return zip_path
    dir_path = folder / day.strftime("%Y%m%d")
    if dir_path.is_dir():
        return dir_path
    return None


def stitch_archives(archives):
    ordered = sorted(archives, key=lambda item: item.segments[0].start)
    if len(ordered) == 1:
        return ordered[0]
    for previous, current in zip(ordered, ordered[1:]):
        if previous.segments[-1].end >= current.segments[0].start:
            raise ValueError(
                f"跨天归档 {previous.path.name} 与 {current.path.name} 的时间范围存在重叠，无法连续拼接。")
    common_maps = [{point.name: point.period_ms for point in item.points} for item in ordered[1:]]
    common_points = tuple(
        point for point in ordered[0].points
        if all(mapping.get(point.name) == point.period_ms for mapping in common_maps)
    )
    if not common_points:
        raise ValueError("所选跨天归档没有采样周期一致的共同测点，无法连续拼接。")
    segments = tuple(seg for item in ordered for seg in item.segments)
    if ordered[0].kind == "mixed":
        analog = stitch_archives([item.sources[0] for item in ordered])
        digital = stitch_archives([item.sources[1] for item in ordered])
        return Archive(ordered[0].path, "mixed", segments, common_points,
                       (analog, digital), tuple(ordered))
    return Archive(ordered[0].path, ordered[0].kind, segments, common_points, (), tuple(ordered))


def _check_part_points(part, names, reference_periods):
    by_name = {point.name: point for point in part.points}
    missing = [name for name in names if name not in by_name]
    if missing:
        raise ValueError(f"对应归档 {part.path.name} 中缺少所选测点："
                         + "、".join(sorted(missing)[:5]) + "。请核对该日测点配置。")
    for name in names:
        expected = reference_periods.get(name)
        actual = by_name[name].period_ms
        if expected is not None and actual != expected:
            raise ValueError(f"归档 {part.path.name} 中测点 {name} 的采样周期（{actual / 1000:g} 秒）"
                             f"与前一日（{expected / 1000:g} 秒）不一致，无法直接拼接。")


def archive_for_period(archive, names, start, end, cancel):
    """Resolve a same-folder dated ZIP or stitch consecutive daily archives when needed."""
    check_cancel(cancel)
    try:
        validate_archive_range(archive, start, end)
        return archive
    except ValueError as original_error:
        first_day = datetime.fromtimestamp(start / 1000, LOCAL_TZ).date()
        last_day = datetime.fromtimestamp(end / 1000, LOCAL_TZ).date()
        folder = archive.path.parent
        if first_day == last_day:
            candidate = _find_day_archive(folder, first_day)
            if candidate is None or candidate.resolve() == archive.path:
                raise
            replacement = open_archive(candidate, archive.kind)
            check_cancel(cancel)
            validate_archive_range(replacement, start, end)
            _check_part_points(replacement, names, {})
            return replacement
        span_days = (last_day - first_day).days + 1
        if span_days > 31:
            raise ValueError(f"跨天查询最多支持连续拼接 31 天归档（当前跨度 {span_days} 天）。") from original_error
        loaded_first = archive.segments[0].start * 1000
        loaded_last = (archive.segments[-1].end + 1) * 1000 - 1
        collected = []
        seen_paths = set()
        missing_days = []
        current_day = first_day
        while current_day <= last_day:
            check_cancel(cancel)
            candidate = _find_day_archive(folder, current_day)
            day_start = int(datetime.combine(current_day, time(0, 0), LOCAL_TZ).timestamp()) * 1000
            day_end = day_start + 86_400_000 - 1
            if candidate is not None and candidate.resolve() == archive.path:
                part = archive
            elif candidate is not None:
                part = open_archive(candidate, archive.kind)
            elif loaded_first <= day_end and loaded_last >= day_start:
                part = archive
            else:
                missing_days.append(current_day.strftime("%Y%m%d.zip"))
                current_day += timedelta(days=1)
                continue
            if part.path not in seen_paths:
                seen_paths.add(part.path)
                collected.append(part)
            current_day += timedelta(days=1)
        if missing_days:
            raise ValueError(
                f"{original_error}\n"
                f"尝试跨天拼接时缺少以下同目录归档：{', '.join(missing_days[:5])}"
                + (f" 等共 {len(missing_days)} 个文件。" if len(missing_days) > 5 else "。")
            ) from original_error
        stitched = stitch_archives(collected)
        check_cancel(cancel)
        reference_periods = {point.name: point.period_ms for point in stitched.parts[0].points} if stitched.parts else {}
        for part in stitched.parts or (stitched,):
            _check_part_points(part, names, reference_periods)
        validate_archive_range(stitched, start, end)
        return stitched


def selected_points(archive, names):
    wanted = set(names)
    points = [point for point in archive.points if point.name in wanted]
    if not points or len(points) != len(wanted):
        raise ValueError("请选择当前目录中的测点")
    return points


def interval_end(segment):
    return (segment.end + 1) * 1000 - 1


def intersects(segment, start, end):
    return segment.start * 1000 <= end and interval_end(segment) >= start


def grid(segment, start, end, step, anchor):
    low = max(start, segment.start * 1000)
    return range(low + (anchor - low) % step, min(end, interval_end(segment)) + 1, step)


def analog_groups(source, segment, points):
    groups = read_analog_groups(source, segment)
    wanted = {point.name: position for position, point in enumerate(points)}
    result = []
    count = 0
    for group in groups:
        columns = []
        for index, tag in enumerate(group.tags):
            if tag in wanted:
                col = wanted[tag]
                if points[col].period_ms != group.period_ms:
                    raise ValueError(f"{segment.path.name} 中测点 {tag} 的采样周期发生变化")
                offset = group.offset + index * group.samples * ANALOG_SAMPLE.size
                columns.append((col, offset))
        if columns:
            result.append((group.period_ms, columns))
            count += len(columns)
    if count != len(points):
        raise ValueError(f"{segment.path.name} 缺少部分所选测点")
    return result


def _points_in_order(archive, points):
    by_name = {point.name: point for point in archive.points}
    return [by_name[point.name] for point in points]


def analog_export(archive, points, start, end, step, quality, cancel):
    if getattr(archive, "parts", ()):
        for part in archive.parts:
            if any(intersects(segment, start, end) for segment in part.segments):
                yield from analog_export(part, _points_in_order(part, points), start, end, step, quality, cancel)
        return
    width = 2 if quality else 1
    with open_input(archive.path) as files:
        for segment in archive.segments:
            if not intersects(segment, start, end):
                continue
            check_cancel(cancel)
            origin = segment.start * 1000
            period = math.gcd(*(point.period_ms for point in points))
            times = grid(segment, start, end, step or period, start if step else origin)
            if not times:
                continue
            with files.open(segment.path) as source:
                groups = analog_groups(source, segment, points)
                with files.buffer(source, segment.path, lambda: check_cancel(cancel)) as data:
                    for block in range(0, len(times), 64):
                        check_cancel(cancel)
                        stamps = times[block:block + 64]
                        rows = [[""] * (len(points) * width) for _ in stamps]
                        has_sample = [False] * len(rows)
                        for period, columns in groups:
                            positions = [(row, (stamp - origin) // period)
                                         for row, stamp in enumerate(stamps)
                                         if step or (stamp - origin) % period == 0]
                            for row, _ in positions:
                                has_sample[row] = True
                            for col, offset in columns:
                                for row, index in positions:
                                    value, flag = ANALOG_SAMPLE.unpack_from(data, offset + index * ANALOG_SAMPLE.size)
                                    rows[row][col * width] = format(value, ".9g") if math.isfinite(value) else ""
                                    if quality:
                                        rows[row][col * width + 1] = flag
                        for stamp, row, present in zip(stamps, rows, has_sample):
                            if present:
                                yield stamp, row


def digital_data(archive, points, start, end, cancel, progress):
    if getattr(archive, "parts", ()):
        all_snapshots = []
        all_events = []
        total_parts = len(archive.parts)
        for idx, part in enumerate(archive.parts):
            check_cancel(cancel)
            part_points = _points_in_order(part, points)
            snaps, evts = digital_data(
                part, part_points, start, end, cancel,
                lambda fraction, text, i=idx: progress((i + fraction) / total_parts, f"[{part.path.name}] {text}"),
            )
            all_snapshots.extend(snaps)
            all_events.extend(evts)
        all_events.sort(key=lambda event: event[0])
        return all_snapshots, all_events
    indices = {point.name: index for index, point in enumerate(archive.points)}
    columns = {indices[point.name]: col for col, point in enumerate(points)}
    earliest = next((s.start for s in archive.segments if intersects(s, start, end)), end // 1000 + 1)
    reference = None
    snapshots = []
    events = []
    with open_input(archive.path) as files:
        for number, segment in enumerate(archive.segments):
            check_cancel(cancel)
            if number % 10 == 0:
                progress(0, f"正在读取开关量分段 {number + 1}/{len(archive.segments)}")
            data = read_digital_archive(files, segment.path)
            if reference is None:
                reference = data.tags
                names = read_tag_names(reference, 2, segment.path)
                if names != tuple(point.name for point in archive.points):
                    raise ValueError("开关量测点表已更新，请重新加载目录")
            if data.tags != reference:
                raise ValueError(f"{segment.path.name} 的开关量测点表发生变化")
            if intersects(segment, start, end):
                states = [0] * len(points)
                for index, col in columns.items():
                    states[col] = DIGITAL_STATE.unpack_from(data.states, index * DIGITAL_STATE.size)[0]
                snapshots.append((segment, states))
            # 毫秒级事件有时位于文件名所指分段以外，按自身时间归段。
            for seconds, millis, index, value, _ in DIGITAL_EVENT.iter_unpack(data.events):
                if index >= len(archive.points):
                    raise ValueError(f"{segment.path.name} 开关量事件索引越界 {index}")
                # Include events before the query start that establish the initial state.
                if index not in columns or not earliest <= seconds <= end // 1000:
                    continue
                if millis >= 1000:
                    raise ValueError(f"{segment.path.name} 的 {archive.points[index].name} 在 "
                                     f"{stamp_text(seconds * 1000)} 毫秒字段异常（{millis}），无法确定切换时间")
                stamp = seconds * 1000 + millis
                if stamp <= end:
                    events.append((stamp, columns[index], value))
    events.sort(key=lambda event: event[0])
    return snapshots, events


def digital_windows(snapshots, events):
    times = [event[0] for event in events]
    for segment, states in snapshots:
        first = bisect_left(times, segment.start * 1000)
        last = bisect_left(times, (segment.end + 1) * 1000, first)
        yield segment, states, events[first:last]


def digital_export(archive, points, start, end, step, cancel, progress):
    snapshots, events = digital_data(archive, points, start, end, cancel, progress)
    if step is None:
        for segment, states, changes in digital_windows(snapshots, events):
            check_cancel(cancel)
            begin = max(start, segment.start * 1000)
            stop = min(end, interval_end(segment))
            before = 0
            while before < len(changes) and changes[before][0] < begin:
                _, column, value = changes[before]
                states[column] = value
                before += 1
            # Snapshot is the state immediately before any events at the same timestamp.
            for point, value in zip(points, states):
                yield begin, (point.name, "snapshot", value)
            for stamp, column, value in changes[before:]:
                if stamp > stop:
                    break
                check_cancel(cancel)
                yield stamp, (points[column].name, "change", value)
        return
    for segment, states, changes in digital_windows(snapshots, events):
        check_cancel(cancel)
        change = 0
        for stamp in grid(segment, start, end, step, start):
            while change < len(changes) and changes[change][0] <= stamp:
                _, column, value = changes[change]
                states[column] = value
                change += 1
            yield stamp, states


@lru_cache(maxsize=1024)
def stamp_text(ms, detail=False):
    seconds, millis = divmod(ms, 1000)
    local = datetime.fromtimestamp(seconds, LOCAL_TZ).replace(tzinfo=None)
    label = local.isoformat(" ", timespec="seconds")
    return f"{label}.{millis:03d}" if detail else label


def export_source(archive, points, step):
    if archive.kind != "mixed":
        return archive
    if all(p.period_ms for p in points):
        return archive.sources[0]
    if not any(p.period_ms for p in points):
        return archive.sources[1]
    if step is None:
        raise ValueError("两类测点合并导出请选择固定采样间隔。保留原始事件时间请单独导出开关量。")
    return archive


def mixed_rows(archive, points, start, end, step, quality, cancel, progress):
    # Digital segments inherit the corresponding analog segment's clock.
    analog, digital = archive.sources
    ap = [p for p in points if p.period_ms]
    dp = [p for p in points if not p.period_ms]
    samples = analog_export(analog, ap, start, end, step, quality, cancel)
    switches = digital_export(digital, dp, start, end, step, cancel, progress)
    try:
        current = next(switches, None)
        for stamp, row in samples:
            while current and current[0] < stamp:
                current = next(switches, None)
            yield stamp, row + (current[1] if current and current[0] == stamp else [""] * len(dp))
    finally:
        samples.close()
        switches.close()


def output_rows(archive, names, start, end, step, quality, cancel, progress):
    points = selected_points(archive, names)
    archive = export_source(archive, points, step)
    columns = ["timestamp"]
    detailed = bool(start % 1000 or (step and step % 1000) or (step is None and any(p.period_ms % 1000 for p in points)))
    if archive.kind in ("analog", "mixed"):
        for point in points:
            columns.append(point.name)
            if quality and point.period_ms:
                columns.append(f"{point.name}__quality")
        if archive.kind == "mixed":
            rows = mixed_rows(archive, points, start, end, step, quality, cancel, progress)
        else:
            rows = analog_export(archive, points, start, end, step, quality, cancel)
    else:
        if step is None:
            columns += ["tag", "record_type", "value"]
            detailed = True
        else:
            columns += [point.name for point in points]
        rows = digital_export(archive, points, start, end, step, cancel, progress)
    return columns, rows, detailed


def save_export(archive, names, start, end, step, quality, fmt, output, cancel, progress):
    validate_archive_range(archive, start, end)
    if output.exists():
        raise FileExistsError(f"输出已存在，请选择其他文件名。\n{output}")
    columns, rows, detailed = output_rows(archive, names, start, end, step, quality, cancel, progress)
    check_cancel(cancel)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="",
                                         dir=output.parent, suffix=".tmp", delete=False) as target:
            temporary = Path(target.name)
            writer = csv.writer(target, delimiter="," if fmt == "csv" else "\t")
            writer.writerow(columns)
            count = 0
            for stamp, values in rows:
                if count % 32 == 0:
                    check_cancel(cancel)
                if count % 256 == 0:
                    fraction = min(0.99, max(0, (stamp - start) / max(1, end - start)))
                    progress(fraction, f"正在写入 · {count:,} 行")
                writer.writerow((stamp_text(stamp, detailed), *values))
                count += 1
        if not count:
            raise ValueError("指定时段内没有所选测点的记录")
        check_cancel(cancel)
        if os.name == "nt":
            temporary.rename(output)
        else:
            os.link(temporary, output)
        return count
    finally:
        rows.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def analog_history(archive, points, start, end, traces, cancel, progress):
    if getattr(archive, "parts", ()):
        active_parts = [part for part in archive.parts if any(intersects(seg, start, end) for seg in part.segments)]
        total_parts = max(1, len(active_parts))
        for idx, part in enumerate(active_parts):
            check_cancel(cancel)
            part_points = _points_in_order(part, points)
            analog_history(
                part, part_points, start, end, traces, cancel,
                lambda fraction, text, i=idx, p=part: progress((i + fraction) / total_parts, f"[{p.path.name}] {text}"),
            )
        return
    segments = [seg for seg in archive.segments if intersects(seg, start, end)]
    with open_input(archive.path) as files:
        for index, segment in enumerate(segments):
            check_cancel(cancel)
            if index % 8 == 0:
                progress(index / len(segments), f"正在读取历史分段 {index + 1}/{len(segments)}")
            origin = segment.start * 1000
            with files.open(segment.path) as source:
                groups = analog_groups(source, segment, points)
                with files.buffer(source, segment.path, lambda: check_cancel(cancel)) as data:
                    for period, columns in groups:
                        times = grid(segment, start, end, period, origin)
                        if not times:
                            continue
                        for col, offset in columns:
                            check_cancel(cancel)
                            first = offset + (times.start - origin) // period * ANALOG_SAMPLE.size
                            last = first + len(times) * ANALOG_SAMPLE.size
                            trace = traces[col]
                            trace.times.extend(times)
                            trace.values.extend(value if math.isfinite(value) else None
                                                for value, _ in ANALOG_SAMPLE.iter_unpack(data[first:last]))


def digital_history(archive, points, start, end, traces, cancel, progress):
    snapshots, events = digital_data(archive, points, start, end, cancel, progress)
    previous_end = None
    for segment, states, changes in digital_windows(snapshots, events):
        check_cancel(cancel)
        first = max(start, segment.start * 1000)
        last = min(end, interval_end(segment))
        change = 0
        while change < len(changes) and changes[change][0] <= first:
            _, col, value = changes[change]
            states[col] = value
            change += 1
        for trace, value in zip(traces, states):
            if previous_end is not None and first > previous_end + 1:
                trace.times.append(previous_end + 1)
                trace.values.append(None)
            trace.times.append(first)
            trace.values.append(value)
        for stamp, col, value in changes[change:]:
            trace = traces[col]
            trace.times.append(stamp)
            trace.values.append(value)
            states[col] = value
        for trace, value in zip(traces, states):
            if trace.times[-1] != last:
                trace.times.append(last)
                trace.values.append(value)
        previous_end = last


def query_history(archive, names, start, end, cancel, progress):
    validate_archive_range(archive, start, end)
    points = selected_points(archive, names)
    if len(points) > MAX_HISTORY_POINTS:
        raise ValueError(f"历史曲线最多同时显示 {MAX_HISTORY_POINTS} 个测点")
    traces = [Trace(point.name, point.period_ms, [], [], point.label) for point in points]
    for source in archive.sources or (archive,):
        analog = source.kind == "analog"
        pairs = [(p, t) for p, t in zip(points, traces) if bool(p.period_ms) == analog]
        if pairs:
            subset, curves = zip(*pairs)
            query = analog_history if analog else digital_history
            query(source, subset, start, end, curves, cancel, progress)
    if not any(any(value is not None for value in trace.values) for trace in traces):
        raise ValueError("指定时段内没有可绘制的采样点")
    return traces


def export_estimate(archive, names, start, end, step, quality):
    points = selected_points(archive, names)
    archive = export_source(archive, points, step)
    columns = 1 + len(points) + (sum(bool(p.period_ms) for p in points) if quality else 0)
    if archive.kind == "digital" and step is None:
        # Each binary event consumes at least DIGITAL_EVENT.size bytes.
        events = sum(segment.path.size // DIGITAL_EVENT.size for segment in archive.segments)
        rows = events + len(archive.segments) * len(points)
        columns = 4
    else:
        period = step or math.gcd(*(point.period_ms for point in points))
        rows = sum(len(grid(segment, start, end, period, start if step else segment.start * 1000))
                   for segment in archive.segments if intersects(segment, start, end))
    cells = rows * columns
    byte_estimate = rows * (32 + (columns - 1) * 24)
    if archive.kind == "digital" and step is None:
        byte_estimate += rows * max(len(p.name.encode("utf-8")) for p in points)
    return rows, columns, cells, byte_estimate
