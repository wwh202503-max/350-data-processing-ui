"""Local configuration, saved preferences and diagnostic logging."""
import json
import logging
import os
import tempfile
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

FOLDER = Path(__file__).resolve().parent
STATE_FOLDER = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "MACSHistory"
try:
    STATE_FOLDER.mkdir(parents=True, exist_ok=True)
except OSError:
    STATE_FOLDER = Path(tempfile.gettempdir()) / "MACSHistory"
    STATE_FOLDER.mkdir(parents=True, exist_ok=True)
LOG_FILE = STATE_FOLDER / "macs.log"
logger = logging.getLogger("macs")
if not logger.handlers:
    try:
        handler = RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    except OSError:
        STATE_FOLDER = Path(tempfile.gettempdir()) / "MACSHistory"
        STATE_FOLDER.mkdir(parents=True, exist_ok=True)
        LOG_FILE = STATE_FOLDER / "macs.log"
        handler = RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

def read_json(path):
    try:
        with path.open(encoding="utf-8-sig") as stream:
            result = json.load(stream)
        return result if isinstance(result, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.exception("Configuration could not be read from %s", path)
        return {}

CONFIG = read_json(FOLDER / "config.json")
STATE = read_json(STATE_FOLDER / "settings.json")

def save_state(values):
    target = STATE_FOLDER / "settings.json"
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=STATE_FOLDER, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(values, stream, ensure_ascii=False, indent=2)
        temporary.replace(target)
    except OSError:
        logger.exception("Could not save preferences")


def load_point_groups():
    raw = read_json(STATE_FOLDER / "point_groups.json")
    groups = {}
    for name, tags in raw.items():
        if isinstance(name, str) and name.strip() and isinstance(tags, list):
            cleaned = [tag for tag in tags if isinstance(tag, str) and tag]
            if cleaned:
                groups[name.strip()] = cleaned
    return groups


def save_point_groups(groups):
    target = STATE_FOLDER / "point_groups.json"
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=STATE_FOLDER, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(groups, stream, ensure_ascii=False, indent=2)
        temporary.replace(target)
    except OSError:
        logger.exception("Could not save point groups")


def format_range_fields(start_ms, end_ms, local_tz):
    start_dt = datetime.fromtimestamp(start_ms / 1000, local_tz)
    end_dt = datetime.fromtimestamp(end_ms / 1000, local_tz)
    day_text = start_dt.date().isoformat()
    start_text = start_dt.strftime("%H:%M:%S")
    if start_ms % 1000:
        start_text += f".{start_ms % 1000:03d}"
    end_fmt = "%Y-%m-%d %H:%M:%S" if end_dt.date() != start_dt.date() else "%H:%M:%S"
    end_text = end_dt.strftime(end_fmt)
    if end_ms % 1000:
        end_text += f".{end_ms % 1000:03d}"
    return day_text, start_text, end_text

def query_bounds(day_text, start_text, end_text, parse_clock, to_ms):
    try:
        day = date.fromisoformat(day_text.strip())
    except ValueError as error:
        raise ValueError("日期请填写 YYYY-MM-DD。") from error
    def parse(text):
        text = text.strip()
        try:
            if " " in text or "T" in text:
                value = datetime.fromisoformat(text)
                if value.tzinfo is not None:
                    raise ValueError("请使用北京时间，不附加时区。")
                return value.date(), value.time()
            return day, parse_clock(text)
        except ValueError as error:
            raise ValueError("时间请填写 HH:MM:SS，跨日时可填写 YYYY-MM-DD HH:MM:SS。") from error
    start_day, start_clock = parse(start_text)
    end_day, end_clock = parse(end_text)
    if " " not in end_text and "T" not in end_text and (end_day, end_clock) < (start_day, start_clock):
        end_day = start_day + timedelta(days=1)
    start, end = to_ms(start_day, start_clock), to_ms(end_day, end_clock)
    if end < start:
        raise ValueError("结束日期时间须晚于开始日期时间。")
    return start, end

def friendly_error(error):
    logger.error("Operation failed", exc_info=(type(error), error, error.__traceback__))
    if isinstance(error, (ValueError, FileExistsError)) and any("\u4e00" <= c <= "\u9fff" for c in str(error)):
        return str(error)
    if isinstance(error, PermissionError):
        text = "无法访问文件，请检查文件权限及文件是否被其他程序占用。"
    elif isinstance(error, FileNotFoundError):
        text = "文件已不存在，请重新选择数据来源或输出位置。"
    elif isinstance(error, MemoryError):
        text = "可用内存不足，请缩短时段或减少所选测点。"
    elif isinstance(error, OSError):
        text = "文件读写失败，请检查磁盘空间、路径及归档完整性。"
    else:
        text = "处理过程中出现异常，详细原因已写入日志。"
    return f"{text}\n日志文件 {LOG_FILE}"
