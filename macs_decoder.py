"""五彩湾 MACS 历史归档二进制解码。"""

import mmap
import tempfile
import re
from contextlib import contextmanager
from datetime import timedelta, timezone
from functools import cached_property
from pathlib import PurePosixPath
from struct import Struct, unpack_from
from typing import NamedTuple
from zipfile import BadZipFile, ZipFile
from app_support import CONFIG


LOCAL_TZ = timezone(timedelta(hours=8))
ANALOG_FILE = re.compile(r"ANAHIST([0-9]+)\.dat", re.IGNORECASE)
DIGITAL_FILE = re.compile(r"DIGHIST([0-9]+)\.dat", re.IGNORECASE)
SERVER_DDL = re.compile(r"Server[0-9]+(?:_[0-9]+)?\.ddl", re.IGNORECASE)
DDL_NAME_WIDTH = 32
DDL_DESCRIPTION_WIDTH = 64
DDL_INDEX_ENTRY = 34
DDL_NAME_PADDING = re.compile(rb"(?<=[^\x00])\x00{1,31}(?=[^\x00])")
DDL_RESOURCE_TOKEN = re.compile(r"@[0-9]+@")
TAG_SIZE = 42
ANALOG_SAMPLE = Struct("<fH")
ANALOG_PERIOD = Struct("<HHIIH")
ANALOG_BLOCK = Struct("<4H3IH")
DIGITAL_EVENT = Struct("<IHIiI")
DIGITAL_STATE = Struct("<i")


class SourceFile(NamedTuple):
    name: str
    member: str
    size: int


class ArchiveInput:
    def __init__(self, path, package=None):
        self.path = path
        self.package = package

    @cached_property
    def files(self):
        if self.package is None:
            return tuple(SourceFile(path.name, path.name, path.stat().st_size)
                         for path in self.path.iterdir() if path.is_file())
        members = [(PurePosixPath(info.filename.replace("\\", "/")), info)
                   for info in self.package.infolist() if not info.is_dir()]
        folders = {path.parent for path, _ in members if ANALOG_FILE.fullmatch(path.name)}
        if len(folders) != 1:
            raise ValueError("ZIP 应包含一个 MACS 历史数据目录")
        folder = folders.pop()
        files = tuple(SourceFile(path.name, info.filename, info.file_size)
                      for path, info in members if path.parent == folder)
        if len({file.name.casefold() for file in files}) != len(files):
            raise ValueError("ZIP 历史数据目录中有重复文件名")
        return files

    def open(self, entry):
        if self.package is None:
            return (self.path / entry.member).open("rb")
        return self.package.open(entry.member)

    def read(self, entry):
        limit = CONFIG.get("max_member_memory_mb", 256)
        if not isinstance(limit, (int, float)) or limit <= 0:
            raise ValueError("配置 max_member_memory_mb 须为正数。")
        if entry.size > limit * 1024 * 1024:
            raise ValueError(f"{entry.name} 需要整体解析，大小超过配置的 {limit:g} MB 内存读取上限。"
                             "请确认可用内存后在 config.json 调整 max_member_memory_mb。")
        with self.open(entry) as stream:
            return stream.read()

    @contextmanager
    def buffer(self, stream, entry, check=lambda: None):
        check()
        require(entry.size > 0, entry, "数据文件为空")
        if self.package is None:
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                require(len(data) == entry.size, entry, "数据文件已发生变化，请重新加载")
                yield data
        else:
            stream.seek(0)
            if entry.size > 64 * 1024 * 1024:
                with tempfile.TemporaryFile() as spool:
                    while True:
                        check()
                        block = stream.read(1024 * 1024)
                        if not block:
                            break
                        spool.write(block)
                    require(spool.tell() == entry.size, entry, "ZIP 分段大小已变动，请重新加载")
                    spool.flush()
                    with mmap.mmap(spool.fileno(), 0, access=mmap.ACCESS_READ) as data:
                        yield data
            else:
                chunks = bytearray()
                while len(chunks) < entry.size:
                    check()
                    block = stream.read(min(1024 * 1024, entry.size - len(chunks)))
                    if not block:
                        break
                    chunks.extend(block)
                with memoryview(chunks) as data:
                    require(len(data) == entry.size, entry, "ZIP 分段大小已变动，请重新加载")
                    yield data


@contextmanager
def open_input(path):
    if path.is_dir():
        yield ArchiveInput(path)
    elif path.is_file() and path.suffix.lower() == ".zip":
        try:
            with ZipFile(path) as package:
                yield ArchiveInput(path, package)
        except BadZipFile as error:
            raise ValueError(f"ZIP 无法读取或校验失败：{error}") from error
    else:
        raise ValueError("请选择有效的历史数据目录或 ZIP 文件")


class Segment(NamedTuple):
    start: int
    end: int
    path: SourceFile


class AnalogGroup(NamedTuple):
    period_ms: int
    samples: int
    offset: int
    tags: tuple[str, ...]


class DigitalArchive(NamedTuple):
    tags: bytes
    states: bytes
    events: bytes


def require(condition, path, message):
    if not condition:
        raise ValueError(f"{path.name}：{message}")


def find_segments(archive, kind):
    analog = {}
    digital = {}
    for path in archive.files:
        match = ANALOG_FILE.fullmatch(path.name)
        if match:
            with archive.open(path) as source:
                header = source.read(48)
            require(len(header) == 48 and header[:8] == b"MACS\x03\0\0\0",
                    path, "无法识别模拟量文件头")
            start, end = unpack_from("<II", header, 24)
            require(0 < start <= end, path, "文件头中的时间范围无效")
            analog[match[1]] = Segment(start, end, path)
        match = DIGITAL_FILE.fullmatch(path.name)
        if match:
            digital[match[1]] = path

    if kind == "digital":
        segments = []
        for number, path in digital.items():
            require(number in analog, path, "缺少同编号的模拟量文件，无法确认快照时间")
            start, end, _ = analog[number]
            segments.append(Segment(start, end, path))
    else:
        segments = list(analog.values())

    segments.sort()
    if not segments:
        raise ValueError(f"{archive.path} 中没有可用的 {kind} 历史分段")
    for previous, current in zip(segments, segments[1:]):
        require(previous.end < current.start, current.path,
                f"原始分段的时间与 {previous.path.name} 重叠")
    return segments


def read_tag_names(data, expected_type, path):
    tags = []
    for offset in range(0, len(data), TAG_SIZE):
        record = data[offset:offset + TAG_SIZE]
        tag = record[:32].split(b"\0", 1)[0].decode("gb18030")
        field = record[32:40].split(b"\0", 1)[0].decode("gb18030")
        require(tag and unpack_from("<H", record, 40)[0] == expected_type,
                path, "测点定义无效或类型不受支持")
        tags.append(f"{tag}.{field}" if field else tag)
    require(len(set(tags)) == len(tags), path, "测点位号重复")
    return tuple(tags)


def read_analog_groups(source, segment):
    path = segment.path
    header = source.read(48)
    require(len(header) == 48 and header[:8] == b"MACS\x03\0\0\0",
            path, "无法识别模拟量文件头")
    table, _, data_offset, data_size = unpack_from("<4I", header, 32)
    require(48 <= table and table + 14 <= data_offset, path, "模拟量表偏移异常")
    require(data_offset + data_size + 4 == path.size,
            path, "模拟量数据长度与文件头不符")
    metadata = source.read(data_offset - 48)
    require(len(metadata) == data_offset - 48, path, "模拟量测点表读取不完整")
    table -= 48
    group_count, _, _, entry_size = unpack_from("<4H", metadata, table + 4)
    first_period = table + 14
    require(group_count and entry_size == ANALOG_PERIOD.size
            and first_period + group_count * entry_size <= len(metadata),
            path, "采样周期表无效")

    groups = []
    data_end = 0
    tag_end = first_period + group_count * entry_size
    duration = segment.end - segment.start + 1
    for period_index in range(group_count):
        period_offset = first_period + period_index * entry_size
        period_code, block_count, samples, block_offset, _ = ANALOG_PERIOD.unpack_from(metadata, period_offset)
        period_ms = period_code * 500
        block_offset += table
        require(period_ms > 0 and samples > 0 and period_ms * samples == duration * 1000,
                path, "模拟量采样周期、样本数和时间跨度不符")
        require(block_count and tag_end <= block_offset
                and block_offset + block_count * ANALOG_BLOCK.size <= len(metadata),
                path, "模拟量分块表无效")
        for block_index in range(block_count):
            entry = block_offset + block_index * ANALOG_BLOCK.size
            _, count, _, _, names_offset, values_offset, _, _ = ANALOG_BLOCK.unpack_from(metadata, entry)
            names_offset += table
            names_end = names_offset + count * TAG_SIZE
            values_end = values_offset + count * samples * ANALOG_SAMPLE.size
            require(block_offset + block_count * ANALOG_BLOCK.size <= names_offset <= names_end <= len(metadata)
                    and values_offset == data_end and values_end <= data_size,
                    path, "模拟量测点表或数据块长度异常")
            data_end = values_end
            if count:
                tags = read_tag_names(metadata[names_offset:names_end], 1, path)
                groups.append(AnalogGroup(period_ms, samples, data_offset + values_offset, tags))

    require(groups and data_end == data_size, path, "模拟量分块未覆盖数据区")
    all_tags = [tag for group in groups for tag in group.tags]
    require(len(set(all_tags)) == len(all_tags), path, "不同采样周期的测点位号重复")
    return groups


def read_digital_archive(archive, path):
    data = archive.read(path)
    require(len(data) >= 92 and data[:8] == b"MACS\x01\0\0\0",
            path, "无法识别开关量文件头")
    event_count, node_table, _, state_offset, state_size, index_offset, index_size, _, event_offset, event_size = (
        unpack_from("<10I", data, 24)
    )
    tag_offset = node_table + 28
    require(node_table == 64 and state_size % DIGITAL_STATE.size == 0
            and tag_offset + state_size // DIGITAL_STATE.size * TAG_SIZE == state_offset
            and state_offset + state_size == index_offset
            and index_offset + index_size == event_offset
            and event_size == event_count * DIGITAL_EVENT.size
            and event_offset + event_size == len(data),
            path, "开关量测点、快照或事件区长度异常")
    return DigitalArchive(data[tag_offset:state_offset], data[state_offset:index_offset],
                          data[event_offset:])


def read_point_descriptions(archive, configuration, points):
    """Read descriptions belonging to this archive's own Server DDL."""
    wanted = {name.encode("gb18030") for point in points
              for name in (point, point.rsplit(".", 1)[0])}
    descriptions = {}
    ambiguous = set()
    for path in archive.files:
        if not SERVER_DDL.fullmatch(path.name):
            continue
        try:
            data = archive.read(path)
        except OSError:
            continue
        if len(data) < 64 or unpack_from("<I", data, 16)[0] != configuration:
            continue
        index_size, index_start, _, records_start, records_size = unpack_from("<5I", data, 40)
        if not (64 <= index_start < records_start
                and index_size % DDL_INDEX_ENTRY == 0
                and index_start + index_size == records_start
                and records_start + records_size == len(data)):
            continue
        indexed = {data[offset:offset + DDL_NAME_WIDTH].split(b"\0", 1)[0]
                   for offset in range(index_start, records_start, DDL_INDEX_ENTRY)}
        matching = wanted & indexed
        if not matching:
            continue

        # A definition starts with the fixed-width point name followed by its
        # description. Require an exact match with this file's point index.
        for padding in DDL_NAME_PADDING.finditer(data, records_start, len(data)):
            description_start = padding.end()
            name_start = description_start - DDL_NAME_WIDTH
            if name_start < records_start:
                continue
            name = data[name_start:padding.start()]
            if name not in matching:
                continue
            field = data[description_start:description_start + DDL_DESCRIPTION_WIDTH]
            text, _, unused = field.partition(b"\0")
            if len(field) != DDL_DESCRIPTION_WIDTH or any(unused):
                continue
            try:
                description = text.decode("gb18030").strip()
            except UnicodeError:
                continue
            if not description or not description.isprintable() or DDL_RESOURCE_TOKEN.search(description):
                continue
            existing = descriptions.setdefault(name, description)
            if existing != description:
                ambiguous.add(name)
    return {name.decode("gb18030"): label for name, label in descriptions.items() if name not in ambiguous}
