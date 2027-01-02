import asyncio
import atexit
import collections
import contextlib
import hashlib
import logging
from logging.handlers import QueueHandler as StdQueueHandler, QueueListener, RotatingFileHandler
import os
import platform
import queue
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import aiofiles
import aiohttp
import orjson

from config_store import (
    CONTROL_CHARS,
    FIXED_OUTPUT_DIR,
    TWITCASTING_COOKIE_NAMES,
    ConfigError,
    is_valid_channel_id,
    normalize_h264_settings,
    normalize_log_level,
    sanitize_channel_password,
    sanitize_cookie,
    update_channel_name,
)
from process_utils import (
    above_normal_creationflags,
    console_python,
    elevate_current_process_priority,
    hidden_process_kwargs,
    sanitize_terminal_text,
    terminal_display_mode,
)
from encoding_h264 import build_h264_encoding_args, probe_h264_encoder
from platforms import (
    PLATFORM_CHZZK,
    PLATFORM_TWITCASTING,
    build_base_output_name,
    channel_key,
    channel_platform,
    get_twitcasting_live_info,
    twitcasting_http_header_args,
)
from recording_options import (
    DEFAULT_RECORDING_SPLIT_MODE,
    DEFAULT_RECORDING_SPLIT_SIZE_MB,
    H264_ENCODERS,
    add_video_filters,
    effective_previous_hour,
    effective_split,
    effective_split_settings,
    normalize_channel_options,
    normalize_quality,
    normalize_split_mode,
    normalize_split_size_mb,
    quality_plan,
)
from recording_buffer import (
    buffer_dir_prefix,
    cleanup_buffer_directory,
    cleanup_stale_buffer_dirs,
)
from recording_continuity import EVENT_PREFIX, RecordingContinuity, parse_event
from size_splitter import MatroskaSegmentSplitter
from stream_probe import (
    StreamProbeResult,
    decide_video_adaptation,
    prefetch_and_probe,
)
from dns_over_https import install_doh_dns
from i18n import (
    DEFAULT_LANGUAGE,
    format_split_interval as localized_split_interval,
    normalize_language,
    translate,
)
from native_backend import NativeLiveClient, NativeRequestError

# Import Rich library components
from rich.console import Console, Group
from rich.live import Live
from rich.table import Table
from rich.layout import Layout
from rich.panel import Panel
from rich.text import Text

# Global paths
BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE_PATH = BASE_DIR / "config.json"
LOG_FILE_PATH = BASE_DIR / "log.log"
DEFAULT_DOH_URL = "https://dns.adguard-dns.com/dns-query"
STREAMLINK_DNS_PATCH_DIR = BASE_DIR / "streamlink_dns_patch"

DEFAULT_RESCAN_INTERVAL_SECONDS = 10
MIN_RESCAN_INTERVAL_SECONDS = 1
MAX_RESCAN_INTERVAL_SECONDS = 3600
DEFAULT_ERROR_RESCAN_INTERVAL_SECONDS = 60
MIN_ERROR_RESCAN_INTERVAL_SECONDS = 1
MAX_ERROR_RESCAN_INTERVAL_SECONDS = 3600
DEFAULT_CHZZK_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CHZZK_REFERER = "https://chzzk.naver.com/"
CHZZK_AUTH_COOLDOWN_SECONDS = 1200
GLOBAL_RATE_LIMIT_BASE_SECONDS = 30
GLOBAL_RATE_LIMIT_MAX_SECONDS = 120
GLOBAL_RATE_LIMIT_JITTER_SECONDS = 15.0
_global_rate_limit_until: float = 0.0
_global_rate_limit_streak: int = 0
_global_rate_limit_logged_until: float = 0.0
DEFAULT_OUTPUT_FORMAT = "mkv"
SUPPORTED_OUTPUT_FORMATS = {"ts", "mkv", "webm"}
DEFAULT_RECORDING_SPLIT_MINUTES = 0
MAX_RECORDING_SPLIT_MINUTES = 10080
FFMPEG_FINALIZE_TIMEOUT_SECONDS = 60
RECORDING_SHUTDOWN_TIMEOUT_SECONDS = 90
STREAMLINK_SEGMENT_ATTEMPTS = 6
STREAMLINK_SEGMENT_TIMEOUT_SECONDS = 15
STREAMLINK_PLAYLIST_RELOAD_ATTEMPTS = 6
STREAMLINK_OUTPUT_TIMEOUT_SECONDS = 90
STREAMLINK_RECONNECT_BASE_DELAY_SECONDS = 2
STREAMLINK_RECONNECT_MAX_DELAY_SECONDS = 30
STREAMLINK_STABLE_RECORDING_SECONDS = 60
STREAMLINK_SHUTDOWN_TIMEOUT_SECONDS = 20
STREAMLINK_COOPERATIVE_STOP_SECONDS = 15
PIPE_DRAIN_TIMEOUT_SECONDS = 10
ENCODER_PROBE_TESTSRC = "testsrc2=size=640x480:rate=1"
MAX_UI_LOG_MESSAGES = 1000
UI_LOG_HISTORY_SIZE = 15
UI_REFRESH_INTERVAL_SECONDS = 2.0
LOG_FILE_MAX_BYTES = 50 * 1024 * 1024
LOG_FILE_BACKUP_COUNT = 3

# Global console instance for Rich
console = Console(emoji=False)

# Shared data structure for channel progress
channel_progress: Dict[str, Dict[str, Any]] = {}
channel_progress_lock = asyncio.Lock()

# Create a queue for log messages
log_queue: asyncio.Queue = asyncio.Queue(maxsize=MAX_UI_LOG_MESSAGES)

# Share the last valid configuration across channel polling tasks.
config_cache_path: Optional[Path] = None
config_cache_signature: Optional[Tuple[int, int, int]] = None
config_cache_value: Dict[str, Any] = {}
config_cache_lock = asyncio.Lock()
config_cache_unavailable = False

# Cache language lookups; the live UI asks for translated labels often.
language_cache_mtime_ns: Optional[int] = None
language_cache_value = DEFAULT_LANGUAGE


# Helper function to load log_enabled
def load_config_sync() -> Dict[str, Any]:
    if os.path.exists(CONFIG_FILE_PATH):
        try:
            with open(CONFIG_FILE_PATH, "rb") as f:
                config = orjson.loads(f.read())
                return config if isinstance(config, dict) else {}
        except Exception:
            pass
    return {}


def extract_live_channel_name(platform_name: str, live_info: Dict[str, Any]) -> str:
    if not isinstance(live_info, dict):
        return ""
    if platform_name == PLATFORM_TWITCASTING:
        raw = live_info.get("channelName")
    else:
        channel_obj = live_info.get("channel")
        raw = (
            channel_obj.get("channelName")
            if isinstance(channel_obj, dict)
            else live_info.get("channelName")
        )
    if not isinstance(raw, str):
        return ""
    return CONTROL_CHARS.sub("", raw).strip()


async def sync_live_channel_name(
    platform_name: str, channel: Dict[str, Any], live_info: Dict[str, Any]
) -> str:
    global config_cache_signature
    current_name = str(channel.get("name") or "")
    fetched_name = extract_live_channel_name(platform_name, live_info)
    if not fetched_name or fetched_name == current_name:
        return current_name
    channel["name"] = fetched_name
    logger.info(
        tr(
            "record.channel_name_updated",
            old_name=current_name or str(channel.get("id", "")),
            new_name=fetched_name,
        )
    )
    try:
        saved = await asyncio.to_thread(
            update_channel_name,
            platform_name,
            str(channel.get("id", "")),
            fetched_name,
            CONFIG_FILE_PATH,
        )
        if saved:
            async with config_cache_lock:
                config_cache_signature = None
    except (ConfigError, OSError, ValueError) as error:
        logger.warning(
            tr(
                "record.channel_name_save_failed",
                channel_name=fetched_name,
                error=error,
            )
        )
    return fetched_name


def get_log_enabled() -> bool:
    return bool(load_config_sync().get("log_enabled", True))


def get_log_level() -> int:
    level_name = normalize_log_level(load_config_sync().get("log_level", "INFO"))
    return getattr(logging, level_name, logging.INFO)


def get_no_tui() -> bool:
    return load_config_sync().get("no_tui") is True


def get_language_sync() -> str:
    global language_cache_mtime_ns, language_cache_value

    try:
        mtime_ns = CONFIG_FILE_PATH.stat().st_mtime_ns
    except OSError:
        language_cache_mtime_ns = None
        language_cache_value = DEFAULT_LANGUAGE
        return language_cache_value

    if language_cache_mtime_ns == mtime_ns:
        return language_cache_value

    language_cache_mtime_ns = mtime_ns
    language_cache_value = normalize_language(
        load_config_sync().get("language", DEFAULT_LANGUAGE)
    )
    return language_cache_value


def tr(key: str, **kwargs: Any) -> str:
    return translate(get_language_sync(), key, **kwargs)


def normalize_doh_url(value: Any) -> str:
    text = str(value or DEFAULT_DOH_URL).strip()
    try:
        parsed = urlparse(text)
    except ValueError:
        return DEFAULT_DOH_URL
    if parsed.scheme != "https" or not parsed.hostname:
        return DEFAULT_DOH_URL
    return text


def normalize_dns_settings(value: Any) -> Dict[str, Any]:
    defaults = {"enable": False, "doh_url": DEFAULT_DOH_URL}
    settings = defaults | value if isinstance(value, dict) else defaults
    return {
        "enable": bool(settings.get("enable")),
        "doh_url": normalize_doh_url(settings.get("doh_url")),
    }


def get_dns_settings_sync() -> Dict[str, Any]:
    return normalize_dns_settings(load_config_sync().get("dns_settings"))


# Custom logging handler to put log messages into the queue
class QueueHandler(logging.Handler):
    def __init__(self, queue: asyncio.Queue):
        super().__init__()
        self.queue = queue

    def emit(self, record):
        msg = self.format(record)
        try:
            if self.queue.full():
                self.queue.get_nowait()
                self.queue.task_done()
            self.queue.put_nowait(msg)
        except asyncio.QueueFull:
            pass


_FFMPEG_PROGRESS_LINE_RE = re.compile(
    r"ffmpeg\s+(?:stdout|stderr)\s+\[[^\]]+\]:\s*"
    r"(?:frame|fps|bitrate|total_size|out_time(?:_us|_ms)?|dup_frames|drop_frames|speed|progress|stream_\d+_\d+_q)\s*=",
    re.IGNORECASE,
)
_FFMPEG_KEEP_KEYWORDS = (
    "error", "fail", "corrupt", "invalid", "broken", "pipe", "warning", "fatal",
)


# Logger setup
class FfmpegStderrFilter(logging.Filter):
    def filter(self, record):
        msg = record.getMessage()
        if "ffmpeg stderr" in msg and "Invalid DTS" in msg:
            return False
        if _FFMPEG_PROGRESS_LINE_RE.search(msg):
            lowered = msg.lower()
            if not any(keyword in lowered for keyword in _FFMPEG_KEEP_KEYWORDS):
                return False
        return True


_file_log_listener: Optional[QueueListener] = None


def stop_file_log_listener() -> None:
    global _file_log_listener
    listener = _file_log_listener
    _file_log_listener = None
    if listener is not None:
        with contextlib.suppress(Exception):
            listener.stop()


def setup_logger(no_tui: bool = False) -> logging.Logger:
    global _file_log_listener
    logger = logging.getLogger("Recorder")
    logger.setLevel(logging.DEBUG)

    if logger.handlers:
        return logger

    # Check if logging is enabled
    log_enabled = get_log_enabled()

    if log_enabled:
        formatter = logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
        )
        file_handler = RotatingFileHandler(
            LOG_FILE_PATH,
            maxBytes=LOG_FILE_MAX_BYTES,
            backupCount=LOG_FILE_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setLevel(get_log_level())
        file_handler.setFormatter(formatter)
        file_handler.addFilter(FfmpegStderrFilter())

        file_log_queue: queue.Queue = queue.Queue(-1)
        std_queue_handler = StdQueueHandler(file_log_queue)
        std_queue_handler.setLevel(get_log_level())
        std_queue_handler.addFilter(FfmpegStderrFilter())
        logger.addHandler(std_queue_handler)

        _file_log_listener = QueueListener(
            file_log_queue, file_handler, respect_handler_level=True
        )
        _file_log_listener.start()
        atexit.register(stop_file_log_listener)

    # QueueHandler is always active (for UI display)
    queue_handler = QueueHandler(log_queue)
    queue_handler.setLevel(logging.INFO)
    queue_handler.setFormatter(logging.Formatter("%(asctime)s - %(message)s"))
    logger.addHandler(queue_handler)

    if no_tui:
        if hasattr(sys.stdout, "reconfigure"):
            with contextlib.suppress(Exception):
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        stdout_handler = logging.StreamHandler(sys.stdout)
        stdout_handler.setLevel(logging.INFO)
        stdout_handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        logger.addHandler(stdout_handler)

    logger.propagate = False

    return logger


logger = logging.getLogger("Recorder")
continuity_report = None


class DohResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        # uvloop's resolver bypasses the patched Python socket resolver.
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, port, family, socket.SOCK_STREAM
        )
        return [
            {
                "hostname": host,
                "host": socket.getnameinfo(
                    address, socket.NI_NUMERICHOST | socket.NI_NUMERICSERV
                )[0],
                "port": address[1],
                "family": address_family,
                "proto": proto,
                "flags": socket.AI_NUMERICHOST | socket.AI_NUMERICSERV,
            }
            for address_family, _, proto, _, address in infos
        ]

    async def close(self):
        pass


def install_internal_dns_resolver() -> Optional[DohResolver]:
    dns_settings = get_dns_settings_sync()
    if not dns_settings["enable"]:
        return

    doh_url = dns_settings["doh_url"]
    try:
        install_doh_dns(url=doh_url)
        logger.info(tr("record.doh_using", url=doh_url))
        return DohResolver()
    except Exception as e:
        logger.warning(tr("record.doh_install_failed", error=e))


# Runtime initialization belongs to main(), so imports have no file/UI effects.

# Constants
LIVE_DETAIL_API = (
    "https://api.chzzk.naver.com/service/v3/channels/{channel_id}/live-detail"
)
RCLONE_HAZARD_REMOVER = re.compile(r"[\u2400-\u2421\uff0e]")
NON_ASCII_SPACES = re.compile(r"[\u00a0\u2000-\u200a\u3000]")
INVISIBLE_CHARS_REMOVER = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u00ad\u200b\u200c\u200e\u200f"
    r"\u202a-\u202e\u2060-\u206f\ufeff]"
)
SPECIAL_CHARS_REMOVER = re.compile(r'[\\/:*?"<>|#%`$;]')
FULLWIDTH_TO_HALFWIDTH = str.maketrans(
    {chr(c): chr(c - 0xFEE0) for c in range(0xFF01, 0xFF5F)}
)
TITLE_SIDECAR_DIR_NAME = "titles"
LOW_DISK_SPACE_BYTES = 2 * 1024 * 1024 * 1024
LIVE_INFO_ERROR_LOG_INTERVAL = 12
_live_info_error_state: Dict[str, Tuple[str, int]] = {}
CONTROL_CHARS_REMOVER = re.compile(r"[\x00-\x1f\x7f]")
SAFE_CHANNEL_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
SAFE_FFMPEG_VALUE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
SAFE_BITRATE = re.compile(r"^\d+[kKmM]?$")
WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
KNOWN_HEVC_ENCODERS = {
    "libx265",
    "hevc_nvenc",
    "hevc_qsv",
    "hevc_amf",
    "hevc_vaapi",
    "hevc_videotoolbox",
}
HARDWARE_HEVC_ENCODERS = KNOWN_HEVC_ENCODERS - {"libx265"}
HEVC_SOFTWARE_FALLBACK_ENCODERS = ("libx265",)
HEVC_ENCODER_PROBE_CACHE: Dict[Tuple[str, str, str, str, str], Tuple[bool, str]] = {}
HEVC_ENCODER_PROBE_LOCK = asyncio.Lock()
LIBX265_PRESETS = {
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
    "placebo",
}
NVENC_P_LEVEL_PRESETS = {f"p{number}" for number in range(1, 8)}
HEVC_NVENC_PRESETS = NVENC_P_LEVEL_PRESETS | {
    "default",
    "slow",
    "medium",
    "fast",
    "hp",
    "hq",
    "bd",
    "ll",
    "llhq",
    "llhp",
    "lossless",
    "losslesshp",
}
AV1_NVENC_PRESETS = NVENC_P_LEVEL_PRESETS | {
    "default",
    "slow",
    "medium",
    "fast",
}
ALL_NVENC_PRESETS = HEVC_NVENC_PRESETS | AV1_NVENC_PRESETS
QSV_NAMED_PRESETS = {
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
}
QSV_PRESETS = QSV_NAMED_PRESETS | {str(number) for number in range(8)}
HEVC_AMF_PRESETS = {"speed", "balanced", "quality"}
AV1_AMF_PRESETS = {"speed", "balanced", "quality", "high_quality"}
SVT_AV1_PRESETS = {str(number) for number in range(-2, 14)}
LIBAOM_AV1_PRESETS = {str(number) for number in range(9)}
ENCODER_PRESETS = {
    "libx265": LIBX265_PRESETS,
    "hevc_nvenc": HEVC_NVENC_PRESETS,
    "hevc_qsv": QSV_PRESETS,
    "hevc_amf": HEVC_AMF_PRESETS,
    "libsvtav1": SVT_AV1_PRESETS,
    "libaom-av1": LIBAOM_AV1_PRESETS,
    "av1_nvenc": AV1_NVENC_PRESETS,
    "av1_qsv": QSV_PRESETS,
    "av1_amf": AV1_AMF_PRESETS,
}
ENCODER_DEFAULT_PRESETS = {
    "libx265": "ultrafast",
    "hevc_nvenc": "p4",
    "hevc_qsv": "medium",
    "hevc_amf": "balanced",
    "hevc_vaapi": "auto",
    "hevc_videotoolbox": "auto",
    "libsvtav1": "8",
    "libaom-av1": "6",
    "av1_nvenc": "p4",
    "av1_qsv": "medium",
    "av1_amf": "balanced",
    "av1_vaapi": "auto",
}
KNOWN_AV1_ENCODERS = {
    "libsvtav1",
    "libaom-av1",
    "av1_nvenc",
    "av1_qsv",
    "av1_amf",
    "av1_vaapi",
}
HARDWARE_AV1_ENCODERS = KNOWN_AV1_ENCODERS - {"libsvtav1", "libaom-av1"}
AV1_SOFTWARE_FALLBACK_ENCODERS = ("libsvtav1", "libaom-av1")
AV1_ENCODER_PROBE_CACHE: Dict[Tuple[str, str, str, str, str], Tuple[bool, str]] = {}
AV1_ENCODER_PROBE_LOCK = asyncio.Lock()
PLUGIN_DIR_PATH = BASE_DIR / "plugin"

# Max filename length constants
MAX_FILENAME_BYTES = 240
MAX_WINDOWS_PATH_CHARS = 250
MAX_HASH_LENGTH = 8
RESERVED_BYTES = MAX_HASH_LENGTH + 1  # Hash length and one underscore

# Global variables for graceful shutdown
shutdown_event = asyncio.Event()
H264_ENCODER_PROBE_LOCK = asyncio.Lock()


def normalize_encoder_preset(encoder: str, value: Any) -> str:
    default = ENCODER_DEFAULT_PRESETS[encoder]
    preset = default if value is None else str(value).strip().lower()
    if not preset:
        preset = default
    options = ENCODER_PRESETS.get(encoder)
    if options is None:
        return default
    if encoder in {"hevc_nvenc", "av1_nvenc"}:
        if preset in {"ultrafast", "superfast", "veryfast", "faster"}:
            return "p1"
        if preset in {"slower", "veryslow"}:
            return "p6"
    if encoder == "hevc_amf" and "fast" in preset:
        return "speed"
    return preset if preset in options else default


def sanitize_cookie_value(value: Any) -> str:
    text = CONTROL_CHARS_REMOVER.sub("", str(value or ""))
    return text.replace(";", "").strip()


def sanitize_filename_component(value: Any, fallback: str = "untitled") -> str:
    text = unicodedata.normalize("NFC", str(value or ""))
    # Remove rclone hazard chars (including U+FF0E fullwidth period) BEFORE
    # folding fullwidth ASCII so U+FF0E never turns into a literal '.'.
    text = RCLONE_HAZARD_REMOVER.sub("", text)
    text = text.translate(FULLWIDTH_TO_HALFWIDTH)
    text = INVISIBLE_CHARS_REMOVER.sub("", text)
    text = NON_ASCII_SPACES.sub(" ", text)
    text = SPECIAL_CHARS_REMOVER.sub("", text)
    text = CONTROL_CHARS_REMOVER.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" .-\u200d")
    if not text:
        text = fallback
    if text.upper().split(".", 1)[0] in WINDOWS_RESERVED_NAMES:
        text = f"_{text}"
    return text


def _truncate_stem(name: str, max_bytes: int, max_chars: int) -> str:
    trimmed = name[: max(1, max_chars)]
    encoded = trimmed.encode("utf-8")
    if len(encoded) > max_bytes:
        trimmed = encoded[: max(1, max_bytes)].decode("utf-8", "ignore")
    return trimmed.strip(" .-\u200d") or "recording"


def _guard_leading_filename(name: str) -> str:
    return name.lstrip(".- ") or "recording"


def resolve_output_dir(value: Any = None) -> Path:
    output_dir_text = str(value or "").strip()
    if output_dir_text and output_dir_text != ".":
        candidate = Path(output_dir_text).expanduser()
        if candidate.is_absolute():
            return candidate
    return Path(FIXED_OUTPUT_DIR)


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path

    for index in range(1, 1000):
        candidate = path.with_name(f"{path.stem}_{index}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"Could not find an available filename for {path}")


def clamp_int(value: Any, default: int, min_value: int, max_value: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(min_value, min(max_value, parsed))


def streamlink_reconnect_delay(failure_count: int) -> int:
    capped_failure_count = min(max(failure_count, 1), 5)
    delay = STREAMLINK_RECONNECT_BASE_DELAY_SECONDS * (
        2 ** (capped_failure_count - 1)
    )
    return min(delay, STREAMLINK_RECONNECT_MAX_DELAY_SECONDS)


def normalize_bitrate(value: Any, default: str) -> str:
    text = str(value or default).strip()
    if not SAFE_BITRATE.fullmatch(text):
        return default
    if text[-1].isdigit():
        text = f"{text}k"
    return text.lower()


def normalize_output_format(value: Any) -> str:
    text = str(value or DEFAULT_OUTPUT_FORMAT).strip().lower().lstrip(".")
    return text if text in SUPPORTED_OUTPUT_FORMATS else DEFAULT_OUTPUT_FORMAT


def normalize_recording_split_minutes(
    value: Any, legacy_hours: Any = None
) -> int:
    if value is None and legacy_hours is not None:
        legacy_minutes = clamp_int(
            legacy_hours,
            default=DEFAULT_RECORDING_SPLIT_MINUTES,
            min_value=0,
            max_value=MAX_RECORDING_SPLIT_MINUTES // 60,
        ) * 60
        return min(legacy_minutes, MAX_RECORDING_SPLIT_MINUTES)

    return clamp_int(
        value,
        default=DEFAULT_RECORDING_SPLIT_MINUTES,
        min_value=0,
        max_value=MAX_RECORDING_SPLIT_MINUTES,
    )


def format_recording_split_interval(minutes: int) -> str:
    return localized_split_interval(get_language_sync(), minutes)


def normalize_hevc_settings(value: Any) -> Dict[str, Any]:
    defaults = {
        "enable": False,
        "encoder": "libx265",
        "bitrate": "2500k",
        "max_bitrate": "10000k",
        "preset": "ultrafast",
    }
    if not isinstance(value, dict):
        return defaults

    settings = defaults | value
    settings["enable"] = bool(settings.get("enable", False))
    encoder = str(settings.get("encoder", defaults["encoder"])).strip()
    if encoder not in KNOWN_HEVC_ENCODERS:
        logger.warning(tr("record.unknown_hevc_encoder", encoder=encoder))
        encoder = defaults["encoder"]
    settings["encoder"] = encoder
    settings["bitrate"] = normalize_bitrate(settings.get("bitrate"), defaults["bitrate"])
    settings["max_bitrate"] = normalize_bitrate(
        settings.get("max_bitrate"), defaults["max_bitrate"]
    )
    settings["preset"] = normalize_encoder_preset(
        encoder, settings.get("preset")
    )
    return settings


def normalize_av1_settings(value: Any) -> Dict[str, Any]:
    defaults = {
        "enable": False,
        "encoder": "libsvtav1",
        "bitrate": "2500k",
        "max_bitrate": "10000k",
        "preset": "8",
    }
    if not isinstance(value, dict):
        return defaults

    settings = defaults | value
    settings["enable"] = bool(settings.get("enable", False))
    encoder = str(settings.get("encoder", defaults["encoder"])).strip()
    if encoder not in KNOWN_AV1_ENCODERS:
        logger.warning(tr("record.unknown_av1_encoder", encoder=encoder))
        encoder = defaults["encoder"]
    settings["encoder"] = encoder
    settings["bitrate"] = normalize_bitrate(settings.get("bitrate"), defaults["bitrate"])
    settings["max_bitrate"] = normalize_bitrate(
        settings.get("max_bitrate"), defaults["max_bitrate"]
    )
    settings["preset"] = normalize_encoder_preset(
        encoder, settings.get("preset")
    )
    return settings


def normalize_channels(value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        return []

    reserved_identifiers = {
        str(channel.get("identifier", "")).strip()
        for channel in value
        if isinstance(channel, dict)
        and SAFE_FFMPEG_VALUE.fullmatch(
            str(channel.get("identifier", "")).strip()
        )
    }
    normalized = []
    seen_channel_ids = set()
    used_identifiers = set()
    for index, raw_channel in enumerate(value, start=1):
        if not isinstance(raw_channel, dict):
            logger.warning(tr("record.skip_invalid_channel_entry", index=index))
            continue

        platform_name = channel_platform(raw_channel)
        channel_id = str(raw_channel.get("id", "")).strip()
        if not is_valid_channel_id(platform_name, channel_id):
            logger.warning(tr("record.skip_invalid_channel_id", channel_id=channel_id))
            continue

        dedup_key = (platform_name, channel_id)
        if dedup_key in seen_channel_ids:
            logger.warning(
                tr("settings.duplicate_channel_skipped", channel_id=channel_id)
            )
            continue
        seen_channel_ids.add(dedup_key)

        identifier = str(raw_channel.get("identifier") or f"ch{index}").strip()
        if (
            not SAFE_FFMPEG_VALUE.fullmatch(identifier)
            or identifier in used_identifiers
        ):
            base_identifier = f"ch{index}"
            identifier = base_identifier
            suffix = 2
            while (
                identifier in used_identifiers
                or identifier in reserved_identifiers
            ):
                identifier = f"{base_identifier}_{suffix}"
                suffix += 1
        used_identifiers.add(identifier)

        raw_dir = str(raw_channel.get("output_dir") or "").strip()
        resolved_dir = (
            raw_dir if raw_dir and os.path.isabs(raw_dir) else FIXED_OUTPUT_DIR
        )
        normalized.append(
            normalize_channel_options({
                **raw_channel,
                "platform": platform_name,
                "id": channel_id,
                "name": sanitize_filename_component(
                    raw_channel.get("name"), fallback=channel_id
                ),
                "output_dir": resolved_dir,
                "password": (
                    sanitize_channel_password(raw_channel.get("password", ""))
                    if platform_name == PLATFORM_TWITCASTING
                    else ""
                ),
                "identifier": identifier,
                "active": "off" if raw_channel.get("active") == "off" else "on",
            })
        )
    return normalized


async def drain_task(task: asyncio.Task, timeout: float = 5.0) -> None:
    if task.done():
        await asyncio.gather(task, return_exceptions=True)
        return

    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except asyncio.TimeoutError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    except asyncio.CancelledError:
        if task.cancelled():
            return
        raise


def is_enospc_returncode(code: Optional[int]) -> bool:
    return (
        isinstance(code, int)
        and code != 0
        and (code == -28 or (code & 0xFFFFFFFF) == 0xFFFFFFE4)
    )


def warn_if_low_disk_space(output_dir: Path, channel_name: str) -> None:
    try:
        free_bytes = shutil.disk_usage(output_dir).free
    except OSError:
        return
    if free_bytes < LOW_DISK_SPACE_BYTES:
        logger.warning(
            tr(
                "record.low_disk_space",
                channel_name=channel_name,
                path=output_dir,
                free=format_size(free_bytes),
            )
        )


def _log_live_info_error(
    channel: Dict[str, Any], error_key: str, message: str
) -> None:
    cid = str(channel.get("id", ""))
    prev = _live_info_error_state.get(cid)
    count = (prev[1] + 1) if (prev is not None and prev[0] == error_key) else 1
    _live_info_error_state[cid] = (error_key, count)
    if count == 1 or count % LIVE_INFO_ERROR_LOG_INTERVAL == 0:
        logger.error(message)
    else:
        logger.debug(message)


def isolated_subprocess_kwargs() -> Dict[str, Any]:
    if os.name == "nt":
        return {
            "creationflags": above_normal_creationflags(
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            )
        }
    return {"start_new_session": True}


def streamlink_subprocess_env() -> Dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONUNBUFFERED", None)
    dns_settings = get_dns_settings_sync()
    need_sitecustomize = os.name == "nt" or dns_settings["enable"]
    if not need_sitecustomize:
        return env

    python_paths = [str(STREAMLINK_DNS_PATCH_DIR), str(BASE_DIR)]
    existing_python_path = env.get("PYTHONPATH")
    if existing_python_path:
        python_paths.append(existing_python_path)

    env["PYTHONPATH"] = os.pathsep.join(python_paths)
    if os.name == "nt":
        env["CHZZK_REKODA_PRIORITY"] = "above_normal"
    if dns_settings["enable"]:
        env["CHZZK_REKODA_ENABLE_DOH_DNS"] = "1"
        env["CHZZK_REKODA_DOH_DNS_URL"] = dns_settings["doh_url"]
    else:
        env.pop("CHZZK_REKODA_ENABLE_DOH_DNS", None)
        env.pop("CHZZK_REKODA_DOH_DNS_URL", None)
    return env


async def create_isolated_subprocess_exec(
    *cmd: str, **kwargs: Any
) -> asyncio.subprocess.Process:
    process_kwargs: Dict[str, Any] = {"cwd": str(BASE_DIR)}
    process_kwargs.update(isolated_subprocess_kwargs())
    process_kwargs.update(kwargs)
    return await asyncio.create_subprocess_exec(*cmd, **process_kwargs)


def signal_process_group(
    process: asyncio.subprocess.Process, force: bool = False
) -> None:
    if os.name != "nt":
        sig = signal.SIGKILL if force else signal.SIGTERM
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(os.getpgid(process.pid), sig)
            return

    with contextlib.suppress(ProcessLookupError):
        if force:
            process.kill()
        else:
            process.terminate()


async def terminate_process(
    process: Optional[asyncio.subprocess.Process], name: str, timeout: float = 5.0
) -> None:
    if process is None or process.returncode is not None:
        return

    signal_process_group(process)
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning(tr("record.process_timeout_kill", name=name))
        signal_process_group(process, force=True)
        await process.wait()


async def wait_for_task_completion(
    task: Optional[asyncio.Task], name: str, timeout: float
) -> bool:
    if task is None or task.done():
        return True

    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        logger.warning(tr("record.task_timeout", name=name, timeout=timeout))
        return False


class PrefetchedStreamReader:
    """Replay prefetched header bytes transparently before delegating to StreamReader."""

    def __init__(self, initial_bytes: bytes, inner: asyncio.StreamReader) -> None:
        self._buffer = memoryview(initial_bytes)
        self._offset = 0
        self._inner = inner

    async def read(self, n: int = -1) -> bytes:
        if self._offset < len(self._buffer):
            if n is None or n < 0:
                chunk = bytes(self._buffer[self._offset :])
                self._offset = len(self._buffer)
                return chunk
            end = min(len(self._buffer), self._offset + n)
            chunk = bytes(self._buffer[self._offset : end])
            self._offset = end
            return chunk
        return await self._inner.read(n)


class RecordingProcessSandbox:
    def __init__(
        self,
        channel_name: str,
        channel_id: str,
        *,
        use_stop_file: bool = True,
    ) -> None:
        self.channel_name = channel_name
        self.channel_id = channel_id
        self.use_stop_file = use_stop_file
        self.stream_process: Optional[asyncio.subprocess.Process] = None
        self.ffmpeg_process: Optional[asyncio.subprocess.Process] = None
        self.splitter: Optional[MatroskaSegmentSplitter] = None
        self._tasks: List[asyncio.Task] = []
        self._cancel_on_cleanup: List[asyncio.Task] = []
        self.output_errors = set()
        self.stop_directory = None
        self.stop_file = None
        if self.use_stop_file:
            try:
                self.stop_directory = tempfile.TemporaryDirectory(prefix='chzzk-stop-')
                self.stop_file = Path(self.stop_directory.name) / 'stop'
            except OSError:
                logger.warning(tr('record.stream_stop_request_failed', channel_name=channel_name))

    def stop_arguments(self) -> List[str]:
        if not self.use_stop_file or self.stop_file is None:
            return []
        return ['--chzzk-stop-file', str(self.stop_file)]

    def record_output_error(self, category: str) -> None:
        if category in self.output_errors:
            return
        self.output_errors.add(category)
        if continuity_report is not None:
            continuity_report.output_error(self.channel_id, category)
        logger.warning(tr('record.output_error', channel_name=self.channel_name,
                          category=tr('record.output_error_' + category)))

    async def stop_streamlink(self) -> None:
        process = self.stream_process
        if process is None or process.returncode is not None:
            return
        if not self.use_stop_file:
            await terminate_process(
                process,
                f'streamlink [{self.channel_name}/{self.channel_id}]',
                timeout=STREAMLINK_SHUTDOWN_TIMEOUT_SECONDS,
            )
            return
        try:
            if self.stop_file is None:
                raise OSError('Stop control unavailable')
            self.stop_file.touch(mode=0o600, exist_ok=True)
            await asyncio.wait_for(asyncio.shield(process.wait()),
                                   timeout=STREAMLINK_COOPERATIVE_STOP_SECONDS)
            return
        except OSError:
            logger.warning(tr('record.stream_stop_request_failed', channel_name=self.channel_name))
        except asyncio.TimeoutError:
            logger.warning(tr('record.stream_stop_timeout', channel_name=self.channel_name))
        self.record_output_error('forced_stop')
        await terminate_process(process, f'streamlink [{self.channel_name}/{self.channel_id}]',
                                timeout=STREAMLINK_SHUTDOWN_TIMEOUT_SECONDS - STREAMLINK_COOPERATIVE_STOP_SECONDS)

    async def start_streamlink(
        self,
        command: List[str],
        *,
        env: Optional[Dict[str, str]] = None,
    ) -> asyncio.subprocess.Process:
        self.stream_process = await create_isolated_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env if env is not None else streamlink_subprocess_env(),
        )
        return self.stream_process

    async def start_ffmpeg(
        self,
        command: List[str],
        *,
        stdout: int = asyncio.subprocess.DEVNULL,
    ) -> asyncio.subprocess.Process:
        self.ffmpeg_process = await create_isolated_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=stdout,
            stderr=asyncio.subprocess.PIPE,
        )
        return self.ffmpeg_process

    def create_task(
        self, coro: Any, cancel_on_cleanup: bool = False
    ) -> asyncio.Task:
        task = asyncio.create_task(coro)
        if cancel_on_cleanup:
            self._cancel_on_cleanup.append(task)
        else:
            self._tasks.append(task)
        return task

    async def cleanup(self) -> None:
        await self.stop_streamlink()
        if self.ffmpeg_process is not None and self.ffmpeg_process.returncode is None:
            try:
                await asyncio.wait_for(asyncio.shield(self.ffmpeg_process.wait()),
                                       timeout=FFMPEG_FINALIZE_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                self.record_output_error('forced_stop')
                await terminate_process(
                    self.ffmpeg_process, f"ffmpeg [{self.channel_name}/{self.channel_id}]"
                )
        if self.splitter is not None:
            with contextlib.suppress(Exception):
                await self.splitter.terminate()
            self.splitter = None
        for task in self._cancel_on_cleanup:
            if not task.done():
                task.cancel()
        if self._cancel_on_cleanup:
            await asyncio.gather(*self._cancel_on_cleanup, return_exceptions=True)

        for task in self._tasks:
            await drain_task(task)
        self._tasks.clear()
        self._cancel_on_cleanup.clear()
        if self.stop_directory is not None:
            try:
                self.stop_directory.cleanup()
            except OSError:
                logger.warning(tr('record.stop_cleanup_failed', channel_name=self.channel_name))


async def pipe_stream_to_stdin(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, channel_name: str
) -> int:
    transferred = 0
    try:
        while True:
            chunk = await reader.read(256 * 1024)
            if not chunk:
                break
            writer.write(chunk)
            transferred += len(chunk)
            await writer.drain()
    except (BrokenPipeError, ConnectionResetError):
        logger.debug(tr("record.pipe_closed", channel_name=channel_name))
    except Exception as e:
        logger.error(tr("record.pipe_error", channel_name=channel_name, error=e))
    finally:
        if not writer.is_closing():
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
    return transferred


async def read_log_stream(
    stream: Optional[asyncio.StreamReader], process_name: str, channel_id: str,
    continuity: Optional[RecordingContinuity] = None, channel_name: str = "",
    on_stderr_line: Optional[Callable[[str], None]] = None,
) -> None:
    if stream is None:
        return

    while not stream.at_eof():
        line = await stream.readline()
        if not line:
            break
        line_str = line.decode(errors="replace").strip()
        if not line_str:
            continue

        if process_name == "streamlink":
            if line_str.startswith(EVENT_PREFIX):
                event = parse_event(line_str)
                if continuity_report is not None:
                    continuity_report.record(channel_id, event if event is not None else {})
                if event is not None and continuity is not None:
                    message = continuity.accept(event)
                    if message:
                        key, fields, warning = message
                        fields = {k: v if v is not None else tr("common.unknown")
                                  for k, v in fields.items()}
                        if "reason" in fields:
                            fields["reason"] = tr("record.continuity_reason_" + fields["reason"])
                        is_dup_source = False
                        if event["kind"] == "source":
                            source_sig = (
                                event.get("cdn"),
                                event.get("mode"),
                                event.get("state"),
                                event.get("independent_cdn"),
                            )
                            source_key = event.get("cdn")
                            is_dup_source = (
                                continuity.last_source_states.get(source_key) == source_sig
                            )
                            continuity.last_source_states[source_key] = source_sig
                            fields["cdn"] = tr("record.cdn_" + fields["cdn"])
                            fields["mode"] = tr("record.mode_" + fields["mode"])
                        log_message = (
                            logger.debug
                            if (event["kind"] in {"diagnostic", "recovery_snapshot"} or is_dup_source)
                            else logger.warning if warning else logger.info
                        )
                        log_message(tr(key, channel_name=channel_name, **fields))
                continue
            line_str = re.sub(
                r"([?&]word=)[^&\s\"']+",
                r"\1[REDACTED]",
                line_str,
            )
            line_str = re.sub(
                r"https?://[^\s\"']+",
                lambda match: "[URL " + (urlparse(match[0]).hostname or "") + "]",
                line_str,
            )
            logger.info(f"{process_name} stderr [{channel_id}]: {line_str}")
            if on_stderr_line is not None:
                on_stderr_line(line_str)
        else:
            logger.debug(f"{process_name} stderr [{channel_id}]: {line_str}")


async def setup_paths() -> Optional[Path]:
    os_name = platform.system()

    if os_name == "Windows":
        logger.info(tr("record.running_windows"))
        bundled_ffmpeg = BASE_DIR / "ffmpeg" / "bin" / "ffmpeg.exe"
        if bundled_ffmpeg.exists():
            logger.info(tr("record.using_bundled_ffmpeg", path=bundled_ffmpeg))
            return bundled_ffmpeg

        ffmpeg_on_path = shutil.which("ffmpeg")
        if ffmpeg_on_path:
            ffmpeg_path = Path(ffmpeg_on_path)
            logger.info(tr("record.using_path_ffmpeg", path=ffmpeg_path))
            return ffmpeg_path

        logger.error(tr("record.ffmpeg_not_found_windows"))
    else:
        ffmpeg_on_path = shutil.which("ffmpeg")
        if ffmpeg_on_path:
            ffmpeg_path = Path(ffmpeg_on_path)
            logger.info(tr("record.running_os_ffmpeg_found", os_name=os_name, path=ffmpeg_path))
            return ffmpeg_path

        logger.error(tr("record.ffmpeg_not_found_path"))

    return None


async def load_json_async(file_path: Path) -> Any:
    try:
        async with aiofiles.open(file_path, "rb") as file:
            content = await file.read()
            return orjson.loads(content)
    except FileNotFoundError:
        return None
    except orjson.JSONDecodeError as e:
        logger.error(tr("record.json_decode_error", file_path=file_path, error=e))
        return None
    except Exception as e:
        logger.error(tr("record.json_load_error", file_path=file_path, error=e))
        return None


async def load_config_async() -> Dict[str, Any]:
    global config_cache_path, config_cache_signature, config_cache_value
    global config_cache_unavailable

    async with config_cache_lock:
        if config_cache_path != CONFIG_FILE_PATH:
            config_cache_path = CONFIG_FILE_PATH
            config_cache_signature = None
            config_cache_value = {}
            config_cache_unavailable = False

        try:
            stat = await asyncio.to_thread(CONFIG_FILE_PATH.stat)
            signature = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        except OSError:
            signature = None

        if signature is not None and signature == config_cache_signature:
            return config_cache_value

        config = (
            await load_json_async(CONFIG_FILE_PATH)
            if signature is not None else None
        )
        if isinstance(config, dict):
            config_cache_value = config
            config_cache_signature = signature
            config_cache_unavailable = False
        else:
            # A partial save or temporarily inaccessible file must not cancel
            # active recordings or drop the authentication cookies.
            if not config_cache_unavailable:
                logger.warning(
                    tr("record.config_reload_kept", file_path=CONFIG_FILE_PATH)
                )
            config_cache_unavailable = True
            config_cache_signature = None
        return config_cache_value


async def previous_hour_for_start(channel: Dict[str, Any], global_value: bool) -> bool:
    # A channel task can wait through several broadcasts. Read this preference
    # again at a new start, without restarting the recording already in progress.
    config = await load_config_async()
    target_platform = channel_platform(channel)
    current = next(
        (
            item
            for item in config.get("channels", [])
            if isinstance(item, dict)
            and channel_platform(item) == target_platform
            and str(item.get("id")) == str(channel.get("id"))
        ),
        None,
    )
    if current is None:
        return effective_previous_hour(channel, global_value)
    return effective_previous_hour(current, config.get("record_previous_hour"))


async def load_settings() -> (
    Tuple[
        int,
        int,
        List[Dict[str, Any]],
        Dict[str, int],
        Dict[str, Any],
        Dict[str, Any],
        str,
        int,
        Dict[str, Any],
        Dict[str, Any],
        bool,
    ]
):
    config = await load_config_async()

    timeout = clamp_int(
        config.get("timeout"),
        default=DEFAULT_RESCAN_INTERVAL_SECONDS,
        min_value=MIN_RESCAN_INTERVAL_SECONDS,
        max_value=MAX_RESCAN_INTERVAL_SECONDS,
    )
    stream_segment_threads = clamp_int(
        config.get("stream_segment_threads"), default=4, min_value=1, max_value=16
    )
    channels = normalize_channels(config.get("channels", []))
    raw_delays = config.get("delays", {})
    delays = {
        str(key): clamp_int(value, default=0, min_value=0, max_value=3600)
        for key, value in raw_delays.items()
    } if isinstance(raw_delays, dict) else {}
    hevc_settings = normalize_hevc_settings(config.get("hevc_settings"))
    av1_settings = normalize_av1_settings(config.get("av1_settings"))
    if av1_settings.get("enable"):
        hevc_settings["enable"] = False
    output_format = normalize_output_format(config.get("output_format"))
    recording_split_minutes = normalize_recording_split_minutes(
        config.get("recording_split_minutes"),
        config.get("recording_split_hours"),
    )
    h264_settings = normalize_h264_settings(config.get("h264_settings"))
    if h264_settings["enable"]:
        hevc_settings["enable"] = av1_settings["enable"] = False
    quality_settings = normalize_quality(config.get("quality_settings"))

    return (
        timeout,
        stream_segment_threads,
        channels,
        delays,
        hevc_settings,
        av1_settings,
        output_format,
        recording_split_minutes,
        h264_settings,
        quality_settings,
        config.get("record_previous_hour") is True,
    )


def cookie_header_from(cookies: Dict[str, str]) -> str:
    nid_aut = sanitize_cookie_value(cookies.get("NID_AUT", ""))
    nid_ses = sanitize_cookie_value(cookies.get("NID_SES", ""))
    return f"NID_AUT={nid_aut}; NID_SES={nid_ses}"


def has_auth_cookies(cookies: Dict[str, str]) -> bool:
    return all(
        sanitize_cookie_value(cookies.get(name, ""))
        for name in ("NID_AUT", "NID_SES")
    )


def get_chzzk_user_agent(config: Optional[Dict[str, Any]] = None) -> str:
    source = config if isinstance(config, dict) else load_config_sync()
    ua = CONTROL_CHARS_REMOVER.sub("", str(source.get("user_agent") or "")).strip()
    return ua or DEFAULT_CHZZK_USER_AGENT


def chzzk_cookie_signature(cookies: Dict[str, str]) -> str:
    nid_aut = sanitize_cookie_value(cookies.get("NID_AUT", ""))
    nid_ses = sanitize_cookie_value(cookies.get("NID_SES", ""))
    return hashlib.sha256(f"{nid_aut}|{nid_ses}".encode("utf-8")).hexdigest()


def live_info_requires_auth(content: Dict[str, Any]) -> bool:
    if not isinstance(content, dict):
        return False
    return bool(
        content.get("adult")
        or content.get("membershipBenefitType") == "MEMBER_ONLY"
        or content.get("livePlaybackJson") is None
    )


def register_global_rate_limit() -> float:
    global _global_rate_limit_until, _global_rate_limit_streak, _global_rate_limit_logged_until
    _global_rate_limit_streak += 1
    base = min(
        GLOBAL_RATE_LIMIT_MAX_SECONDS,
        GLOBAL_RATE_LIMIT_BASE_SECONDS * (2 ** min(_global_rate_limit_streak - 1, 3)),
    )
    delay = base + random.uniform(0.0, GLOBAL_RATE_LIMIT_JITTER_SECONDS)
    until = time.monotonic() + delay
    if until > _global_rate_limit_logged_until:
        logger.warning(tr("record.global_rate_limit_backoff", seconds=round(delay)))
        _global_rate_limit_logged_until = until
    _global_rate_limit_until = max(_global_rate_limit_until, until)
    return delay


def clear_global_rate_limit_streak() -> None:
    global _global_rate_limit_streak
    _global_rate_limit_streak = 0


def global_rate_limit_remaining() -> float:
    return max(0.0, _global_rate_limit_until - time.monotonic())


def get_public_headers(user_agent: Optional[str] = None) -> Dict[str, str]:
    return {
        "User-Agent": user_agent or get_chzzk_user_agent(),
        "Origin": "https://chzzk.naver.com",
        "DNT": "1",
        "Sec-GPC": "1",
        "Connection": "keep-alive",
        "Referer": CHZZK_REFERER,
    }


def get_auth_headers(
    cookies: Dict[str, str], user_agent: Optional[str] = None
) -> Dict[str, str]:
    headers = get_public_headers(user_agent=user_agent)
    if has_auth_cookies(cookies):
        headers["Cookie"] = cookie_header_from(cookies)
    return headers


def streamlink_http_header_args(
    cookies: Dict[str, str],
    *,
    include_auth: bool = True,
    user_agent: Optional[str] = None,
) -> List[str]:
    headers: List[str] = []
    if include_auth and has_auth_cookies(cookies):
        headers.append(f"Cookie={cookie_header_from(cookies)}")
    headers.extend(
        [
            f"User-Agent={user_agent or get_chzzk_user_agent()}",
            "Origin=https://chzzk.naver.com",
            "DNT=1",
            "Sec-GPC=1",
            "Connection=keep-alive",
            f"Referer={CHZZK_REFERER}",
        ]
    )

    args = []
    for header in headers:
        args.extend(["--http-header", header])
    return args


async def get_session_cookies() -> Dict[str, str]:
    config = await load_config_async()
    cookies = config.get("cookies", {})
    if not isinstance(cookies, dict):
        return {"NID_AUT": "", "NID_SES": ""}
    return {
        "NID_AUT": sanitize_cookie_value(cookies.get("NID_AUT", "")),
        "NID_SES": sanitize_cookie_value(cookies.get("NID_SES", "")),
    }


async def get_twitcasting_cookies() -> Dict[str, str]:
    config = await load_config_async()
    cookies = config.get("twitcasting_cookies", {})
    if not isinstance(cookies, dict):
        return {name: "" for name in TWITCASTING_COOKIE_NAMES}
    return {
        name: sanitize_cookie(cookies.get(name, ""))
        for name in TWITCASTING_COOKIE_NAMES
    }


def ffprobe_executable(ffmpeg_path: Optional[Path]) -> Optional[Path]:
    if ffmpeg_path is not None:
        sibling = ffmpeg_path.with_name(
            "ffprobe.exe" if os.name == "nt" else "ffprobe"
        )
        if sibling.is_file():
            return sibling
    found = shutil.which("ffprobe")
    return Path(found) if found else None


async def get_live_info(
    channel: Dict[str, Any],
    headers: Dict[str, str],
    cookies: Dict[str, str],
    session: aiohttp.ClientSession,
    *,
    native: Optional[NativeLiveClient] = None,
) -> Tuple[str, Dict[str, Any]]:
    logger.debug(f"Fetching live info for channel: {channel.get('name', 'Unknown')}")

    async def _fetch(req_headers: Dict[str, str]) -> Any:
        result_data = None
        if native is not None:
            was_available = native.available
            result_data = await native.live(str(channel["id"]), req_headers)
            if was_available and not native.available:
                logger.warning(tr("record.native_fallback"))
        if result_data is None:
            async with session.get(
                LIVE_DETAIL_API.format(channel_id=channel["id"]), headers=req_headers
            ) as response:
                response.raise_for_status()
                result_data = await response.json()
        return result_data

    used_cookie = "Cookie" in headers
    try:
        data = await _fetch(headers)
        clear_global_rate_limit_streak()
        logger.debug(
            f"Successfully fetched live info for channel: {channel.get('name', 'Unknown')}"
        )

        content = data.get("content") if isinstance(data, dict) else None
        if not isinstance(content, dict):
            _live_info_error_state.pop(str(channel.get("id", "")), None)
            return "CLOSE", {}

        # P0-1: Only attach Naver cookies once when an OPEN broadcast actually
        # requires authentication (adult / member-only / missing playback).
        if (
            content.get("status") == "OPEN"
            and live_info_requires_auth(content)
            and has_auth_cookies(cookies)
            and not used_cookie
        ):
            auth_headers = get_auth_headers(
                cookies, user_agent=headers.get("User-Agent")
            )
            used_cookie = True
            data = await _fetch(auth_headers)
            clear_global_rate_limit_streak()
            content = data.get("content") if isinstance(data, dict) else None
            if not isinstance(content, dict):
                _live_info_error_state.pop(str(channel.get("id", "")), None)
                return "CLOSE", {}

        _live_info_error_state.pop(str(channel.get("id", "")), None)
        status = content.get("status", "")
        is_member_only = content.get("membershipBenefitType") == "MEMBER_ONLY"
        if status == "OPEN" and is_member_only and not has_auth_cookies(cookies):
            logger.warning(tr(
                "record.member_only_cookies_required",
                channel_name=channel.get("name", tr("common.unknown")),
            ))
            return "MEMBER_ONLY_AUTH_REQUIRED", {}
        if (status == "OPEN" and is_member_only
                and content.get("livePlaybackJson") is None):
            logger.warning(tr(
                "record.member_only_access_required",
                channel_name=channel.get("name", tr("common.unknown")),
            ))
            return "MEMBER_ONLY_ACCESS_REQUIRED", {}
        if status == "CLOSE":
            logger.debug(tr(
                "record.channel_not_live",
                channel_name=channel.get("name", tr("common.unknown")),
            ))
        if status == "BLOCK":
            logger.info(tr(
                "record.channel_blocked",
                channel_name=channel.get("name", tr("common.unknown")),
            ))
            return status, {}
        return status, content
    except NativeRequestError as error:
        if error.status == 429:
            register_global_rate_limit()
        reason = (f"HTTP {error.status}" if error.status is not None
                  else tr("record.native_request_error"))
        _log_live_info_error(
            channel,
            f"native:{error.status}",
            tr(
                "record.http_live_info_error",
                channel_name=channel.get("name", tr("common.unknown")),
                error=reason,
            ),
        )
        if used_cookie and error.status in (401, 403):
            return "AUTH_ERROR", {"status": error.status}
    except aiohttp.ClientError as e:
        http_status = getattr(e, "status", None)
        if http_status == 429:
            register_global_rate_limit()
        _log_live_info_error(
            channel,
            f"http:{type(e).__name__}:{http_status or ''}",
            tr("record.http_live_info_error", channel_name=channel.get("name", tr("common.unknown")), error=e),
        )
        if used_cookie and http_status in (401, 403):
            return "AUTH_ERROR", {"status": http_status}
    except Exception as e:
        _log_live_info_error(
            channel,
            f"exc:{type(e).__name__}",
            tr("record.live_info_failed", channel_name=channel.get("name", tr("common.unknown")), error=e),
        )
    return "", {}


def shorten_filename(filename: str, output_dir: Optional[Path] = None) -> str:
    if filename.endswith(".part"):
        final_name = filename[: -len(".part")]
        name, final_ext = os.path.splitext(final_name)
        compound_ext = f"{final_ext}.part"
    else:
        name, compound_ext = os.path.splitext(filename)

    name = _guard_leading_filename(name)
    filename = f"{name}{compound_ext}"

    dir_len = (len(str(output_dir)) + 1) if output_dir is not None else 0
    max_total_chars = max(64, MAX_WINDOWS_PATH_CHARS - dir_len)
    filename_bytes = filename.encode("utf-8")
    over_bytes = len(filename_bytes) > MAX_FILENAME_BYTES
    over_chars = len(filename) > max_total_chars
    if over_bytes or over_chars:
        hash_value = hashlib.sha256(filename_bytes).hexdigest()[:MAX_HASH_LENGTH]
        max_name_bytes = MAX_FILENAME_BYTES - (
            len(compound_ext.encode("utf-8")) + MAX_HASH_LENGTH + 1
        )
        max_name_chars = max(
            1, max_total_chars - (len(compound_ext) + MAX_HASH_LENGTH + 1)
        )
        shortened_name = _guard_leading_filename(
            _truncate_stem(name, max_name_bytes, max_name_chars)
        )
        shortened_filename = f"{shortened_name}_{hash_value}{compound_ext}"
        logger.warning(
            tr("record.filename_too_long", filename=filename, shortened=shortened_filename)
        )
        return shortened_filename

    return filename


def save_original_title(media_path: Path, title: str) -> None:
    """Sidecar for each retained media file, stored inside a dedicated titles subfolder."""
    name = media_path.name.removesuffix(".part")
    stem = Path(name).stem
    titles_dir = media_path.parent / TITLE_SIDECAR_DIR_NAME
    titles_dir.mkdir(parents=True, exist_ok=True)
    for index in range(1000):
        suffix = "" if index == 0 else ("_title" if index == 1 else f"_title_{index}")
        sidecar = titles_dir / shorten_filename(f"{stem}{suffix}.txt", output_dir=titles_dir)
        try:
            with sidecar.open("x", encoding="utf-8", newline="") as output:
                output.write(title)
            return
        except FileExistsError:
            # Preserve unrelated notes, including non-UTF-8 files. Shorten each
            # collision candidate separately to stay within filesystem limits.
            with contextlib.suppress(UnicodeError):
                with sidecar.open(encoding="utf-8", newline="") as existing:
                    if existing.read() == title:
                        return
    raise FileExistsError(stem)


async def discover_stream_qualities(
    stream_url, cookies, ffmpeg_path, *, include_auth: bool = True, user_agent: Optional[str] = None
):
    """Read Streamlink's actual quality names without exposing stream URLs."""
    process = await create_isolated_subprocess_exec(
        console_python(), "-m", "streamlink", "--json", stream_url,
        "--plugin-dirs", str(PLUGIN_DIR_PATH),
        "--ffmpeg-ffmpeg", str(ffmpeg_path),
        *streamlink_http_header_args(cookies, include_auth=include_auth, user_agent=user_agent),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=streamlink_subprocess_env(),
    )
    try:
        async with asyncio.timeout(30):
            data = bytearray()
            while chunk := await process.stdout.read(65536):
                data.extend(chunk)
                if len(data) > 2 * 1024 * 1024:
                    raise ValueError("quality_unavailable")
            await process.wait()
        if process.returncode:
            raise ValueError("quality_unavailable")
        payload = orjson.loads(data)
        if not isinstance(payload, dict) or not isinstance(payload.get("streams"), dict):
            raise ValueError("quality_unavailable")
        return list(payload["streams"])
    finally:
        await terminate_process(process, "quality lookup")


async def prepare_recording_quality(
    stream_url, cookies, ffmpeg_path, settings, *, include_auth: bool = True, user_agent: Optional[str] = None
):
    """Resolve a quality plan, or stop and reap the lookup on shutdown."""
    if shutdown_event.is_set():
        return None
    if settings["mode"] == "best" and not settings["fps"]:
        return quality_plan(settings, [])

    lookup = asyncio.create_task(
        discover_stream_qualities(
            stream_url, cookies, ffmpeg_path, include_auth=include_auth, user_agent=user_agent
        )
    )
    stopped = asyncio.create_task(shutdown_event.wait())
    try:
        await asyncio.wait((lookup, stopped), return_when=asyncio.FIRST_COMPLETED)
        if shutdown_event.is_set():
            return None
        return quality_plan(settings, await lookup)
    finally:
        for task in (lookup, stopped):
            if not task.done():
                task.cancel()
        await asyncio.gather(lookup, stopped, return_exceptions=True)


async def resolve_h264_settings(settings, ffmpeg_path, failures):
    settings = normalize_h264_settings(settings)
    if not settings["enable"]:
        return settings
    async with H264_ENCODER_PROBE_LOCK:
        for encoder in dict.fromkeys((settings["encoder"], "libx264")):
            candidate = dict(settings, encoder=encoder)
            if encoder != settings["encoder"]:
                candidate["preset"] = "veryfast"
            if encoder in failures:
                continue
            task = asyncio.create_task(asyncio.to_thread(probe_h264_encoder, ffmpeg_path, candidate))
            try:
                works = await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.shield(task)
                raise
            if works:
                if encoder != settings["encoder"]:
                    logger.warning(tr("gui.h264_fallback", encoder=settings["encoder"]))
                return candidate
    raise RuntimeError(tr("gui.h264_unavailable"))


def unique_recording_paths(
    output_dir: Path, base_name: str, extension: str
) -> Tuple[Path, Path]:
    for index in range(1000):
        candidate_base = base_name if index == 0 else f"{base_name}_{index}"
        temp_name = shorten_filename(f"{candidate_base}.{extension}.part", output_dir=output_dir)
        final_name = temp_name[: -len(".part")]
        temp_path = output_dir / temp_name
        final_path = output_dir / final_name
        try:
            with temp_path.open("xb"):
                pass
        except FileExistsError:
            continue
        if final_path.exists():
            temp_path.unlink(missing_ok=True)
            continue
        return temp_path, final_path

    raise FileExistsError(base_name)


def shorten_segment_template(
    base_name: str, extension: str, output_dir: Optional[Path] = None
) -> str:
    base_name = _guard_leading_filename(base_name)
    suffix = f"_%03d.{extension}"
    part_reserve = len(".part".encode("utf-8"))
    filename = f"{base_name}{suffix}"
    filename_bytes = filename.encode("utf-8")
    dir_len = (len(str(output_dir)) + 1) if output_dir is not None else 0
    max_total_chars = max(64, MAX_WINDOWS_PATH_CHARS - dir_len)
    over_bytes = len(filename_bytes) + part_reserve > MAX_FILENAME_BYTES
    over_chars = len(filename) + part_reserve > max_total_chars
    if not over_bytes and not over_chars:
        return filename

    hash_value = hashlib.sha256(filename_bytes).hexdigest()[:MAX_HASH_LENGTH]
    max_name_bytes = MAX_FILENAME_BYTES - (
        len(suffix.encode("utf-8")) + part_reserve + MAX_HASH_LENGTH + 1
    )
    max_name_chars = max(
        1, max_total_chars - (len(suffix) + part_reserve + MAX_HASH_LENGTH + 1)
    )
    shortened_name = _guard_leading_filename(
        _truncate_stem(base_name, max_name_bytes, max_name_chars)
    )
    shortened_filename = f"{shortened_name}_{hash_value}{suffix}"
    logger.warning(
        tr(
            "record.segment_template_too_long",
            filename=filename,
            shortened=shortened_filename,
        )
    )
    return shortened_filename


def segment_template_regex(template_name: str) -> re.Pattern:
    prefix, _, suffix = template_name.rpartition("%03d")
    part_suffix = "" if template_name.endswith(".part") else r"(?:\.part)?"
    pattern = re.escape(prefix) + r"(?P<index>\d+)" + re.escape(suffix) + part_suffix
    return re.compile(f"^{pattern}$")


def segment_filename(template_name: str, index: int) -> str:
    prefix, _, suffix = template_name.rpartition("%03d")
    return f"{prefix}{index:03d}{suffix}"


def segment_output_files(output_dir: Path, template_name: str) -> List[Path]:
    if not output_dir.exists():
        return []

    pattern = segment_template_regex(template_name)

    def sort_key(path: Path) -> int:
        match = pattern.match(path.name)
        if not match:
            return 0
        return int(match.group("index"))

    return sorted(
        (path for path in output_dir.iterdir() if pattern.match(path.name)),
        key=sort_key,
    )


def unique_segment_template(
    output_dir: Path,
    base_name: str,
    extension: str,
    *,
    reserve_part: bool = True,
) -> Tuple[Path, str]:
    for index in range(1000):
        candidate_base = base_name if index == 0 else f"{base_name}_{index}"
        template_name = shorten_segment_template(
            candidate_base, extension, output_dir=output_dir
        )
        first_name = segment_filename(template_name, 1)
        first_segment = output_dir / first_name
        first_part = output_dir / f"{first_name}.part"
        if first_segment.exists() or first_part.exists():
            continue
        reserve_path = first_part if reserve_part else first_segment
        try:
            with reserve_path.open("xb"):
                pass
        except FileExistsError:
            continue

        existing_segments = segment_output_files(output_dir, template_name)
        if existing_segments != [reserve_path]:
            reserve_path.unlink(missing_ok=True)
            continue
        return output_dir / template_name, template_name
    raise FileExistsError(base_name)


def build_stage1_matroska_output_args() -> List[str]:
    return [
        "-progress",
        "pipe:2",
        "-f",
        "matroska",
        "-live",
        "1",
        "-cluster_size_limit",
        "2097152",
        "-cluster_time_limit",
        "2000",
        "pipe:1",
    ]


def build_output_args(
    recording_format: str, output_path: Path, split_seconds: int = 0
) -> List[str]:
    output_args = ["-progress", "pipe:2"]
    if recording_format in {"ts", "mkv"}:
        output_args.append("-copy_unknown")

    if split_seconds > 0:
        segment_format = {
            "ts": "mpegts",
            "mkv": "matroska",
            "webm": "webm",
        }[recording_format]
        output_args.extend(
            [
                "-f",
                "segment",
                "-segment_time",
                str(split_seconds),
                "-segment_start_number",
                "1",
                "-reset_timestamps",
                "1",
                "-segment_format",
                segment_format,
            ]
        )
        if recording_format == "ts":
            output_args.extend(
                [
                    "-segment_format_options",
                    "mpegts_flags=resend_headers:mpegts_copyts=0",
                ]
            )
        # Only the final placeholder belongs to the segment muxer. Percent
        # signs in the directory, channel name, or title are literal text.
        prefix, placeholder, suffix = str(output_path).rpartition("%03d")
        output_args.append(
            prefix.replace("%", "%%") + placeholder + suffix.replace("%", "%%")
        )
        return output_args

    if recording_format == "ts":
        output_args.extend(
            [
                "-f",
                "mpegts",
                "-mpegts_flags",
                "resend_headers",
                "-mpegts_copyts",
                "0",
                "-avoid_negative_ts",
                "make_zero",
                "-muxpreload",
                "0",
                "-muxdelay",
                "0",
                "-avioflags",
                "direct",
                str(output_path),
            ]
        )
    elif recording_format == "mkv":
        output_args.extend(["-f", "matroska", str(output_path)])
    elif recording_format == "webm":
        output_args.extend(["-f", "webm", str(output_path)])

    return output_args


def format_size(size_bytes: float) -> str:
    if size_bytes <= 0:
        return "0 B"
    size_names = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    while size_bytes >= 1024 and i < len(size_names) - 1:
        size_bytes /= 1024.0
        i += 1
    return f"{size_bytes:.2f} {size_names[i]}"


def recording_output_size(progress: Dict[str, Any]) -> int:
    """FFmpeg's segment muxer reports total_size=N/A; measure its files."""
    size_reader = progress.get("size_reader")
    if callable(size_reader):
        return max(0, int(size_reader()))
    template = progress.get("segment_template")
    try:
        if not template:
            path = progress.get("output_path")
            return Path(path).stat().st_size if path else 0
        # Progress needs a sum, not the sorted list used by finalization.
        pattern = segment_template_regex(template)
        total = 0
        with os.scandir(progress["output_dir"]) as entries:
            for entry in entries:
                if pattern.match(entry.name):
                    with contextlib.suppress(FileNotFoundError):
                        total += entry.stat().st_size
        return total
    except FileNotFoundError:
        return 0


time_pattern = re.compile(r"(\d+):(\d+):(\d+)\.(\d+)")


def parse_time(time_str):
    match = time_pattern.match(time_str)
    if not match:
        return 0
    hours, minutes, seconds, fractions = match.groups()
    total_seconds = (
        int(hours) * 3600
        + int(minutes) * 60
        + int(seconds)
        + int(fractions) / (10 ** len(fractions))
    )
    return total_seconds


async def read_stream(
    stream: asyncio.StreamReader, channel_id: str, stream_type: str,
    output_error=None,
) -> str:
    summary: Dict[str, str] = {}
    speed_samples = collections.deque(maxlen=5)
    diagnostics = collections.deque(maxlen=200)

    prev_total_size = None
    prev_time = None

    while not stream.at_eof():
        try:
            line = await stream.readline()
            if not line:
                break
            line_str = line.decode(errors="replace").strip()
            if line_str:
                diagnostics.append(line_str[:1000])
                if output_error is not None:
                    lowered = line_str.lower()
                    if 'packet corrupt' in lowered:
                        output_error('corrupt_packet')
                    if 'partial file' in lowered:
                        output_error('partial_input')

            # Add log
            logger.debug(f"ffmpeg {stream_type} [{channel_id}]: {line_str}")

            if "=" not in line_str:
                continue

            key, value = line_str.split("=", 1)
            key = key.strip()
            if key not in {"total_size", "out_time", "progress"}:
                continue
            summary[key] = value.strip()

            if key == "progress":
                total_size_str = summary.get("total_size", "0")
                out_time_str = summary.get("out_time", "0")

                async with channel_progress_lock:
                    current_progress = dict(channel_progress.get(channel_id, {}))
                try:
                    if current_progress.get("segment_template"):
                        raise ValueError("segment muxer size is not cumulative")
                    total_size = max(0, int(total_size_str))
                except ValueError:
                    try:
                        total_size = await asyncio.to_thread(
                            recording_output_size, current_progress
                        )
                    except OSError:
                        total_size = prev_total_size or 0

                total_size_formatted = format_size(total_size)

                # Convert out_time to seconds
                out_time_seconds = parse_time(out_time_str)

                # Calculate bitrate
                if out_time_seconds > 0:
                    bitrate = (total_size * 8) / out_time_seconds  # bits per second
                    bitrate_kbps = bitrate / 1000  # Convert to kbps
                    bitrate_formatted = f"{bitrate_kbps:.2f} kbps"
                else:
                    bitrate_formatted = "N/A"

                # Calculate download speed
                current_time = time.monotonic()
                if prev_total_size is not None and prev_time is not None:
                    bytes_diff = max(0, total_size - prev_total_size)
                    time_diff = current_time - prev_time
                    if time_diff > 0:
                        instant_speed = bytes_diff / time_diff  # Bytes per second
                        speed_samples.append(instant_speed)
                        average_speed = sum(speed_samples) / len(speed_samples)
                        download_speed_formatted = format_size(average_speed) + "/s"
                    else:
                        download_speed_formatted = "N/A"
                    prev_total_size = total_size
                    prev_time = current_time
                else:
                    download_speed_formatted = "N/A"
                    prev_total_size = total_size
                    prev_time = current_time

                # Update progress data
                async with channel_progress_lock:
                    if channel_id in channel_progress:
                        channel_progress[channel_id].update(
                            {
                                "bitrate": bitrate_formatted,
                                "download_speed": download_speed_formatted,
                                "total_size": total_size_formatted,
                                "total_bytes": total_size,
                                "out_time": out_time_str,
                            }
                        )

                summary.clear()
        except Exception as e:
            logger.error(tr("record.read_stream_error", channel_id=channel_id, error=e))
            break

    return "\n".join(diagnostics)


def bitrate_to_kbps(value: Any) -> Optional[int]:
    text = str(value or "").strip().lower()
    if not text:
        return None

    try:
        if text.endswith("m"):
            return int(text[:-1]) * 1000
        if text.endswith("k"):
            return int(text[:-1])
        return int(text)
    except ValueError:
        return None


def calculate_bufsize(max_bitrate: str, fallback: str = "16000k") -> str:
    max_val = bitrate_to_kbps(max_bitrate)
    if max_val is None:
        return fallback
    return f"{max_val * 2}k"


def capped_vbr_args(bitrate: str, max_bitrate: str, bufsize: str) -> List[str]:
    bitrate_value = bitrate_to_kbps(bitrate)
    max_bitrate_value = bitrate_to_kbps(max_bitrate)
    if (
        bitrate_value is not None
        and max_bitrate_value is not None
        and max_bitrate_value <= bitrate_value
    ):
        return []
    return ["-maxrate", max_bitrate, "-bufsize", bufsize]


def numeric_preset(value: Any, default: str) -> str:
    text = default if value is None else str(value).strip()
    if not text:
        return default
    is_integer = text.isdigit() or (
        text.startswith("-") and text[1:].isdigit()
    )
    return text if is_integer else default


def nvenc_preset(value: Any, default: str = "p4") -> str:
    text = default if value is None else str(value).strip().lower()
    if text in ALL_NVENC_PRESETS:
        return text
    if "fast" in text or "super" in text or "ultra" in text:
        return "p1"
    if "slow" in text:
        return "p6"
    return default


def audio_stripped_encoding_args(args: List[str]) -> List[str]:
    stripped = []
    skip_next = False
    audio_options = {"-c:a", "-b:a"}
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in audio_options:
            skip_next = True
            continue
        stripped.append(arg)
    return stripped


def summarize_probe_error(message: str) -> str:
    for line in message.splitlines():
        line = line.strip()
        if line:
            return line[:300]
    return "no diagnostic output"


ENCODER_BACKEND_MARKERS = {
    "hevc_nvenc": ("hevc_nvenc", "nvenc", "cuda", "nvidia"),
    "av1_nvenc": ("av1_nvenc", "nvenc", "cuda", "nvidia"),
    "hevc_qsv": ("hevc_qsv", "qsv", "mfx", "quick sync"),
    "av1_qsv": ("av1_qsv", "qsv", "mfx", "quick sync"),
    "hevc_amf": ("hevc_amf", "amf"),
    "av1_amf": ("av1_amf", "amf"),
    "hevc_vaapi": ("hevc_vaapi", "vaapi", "/dev/dri", "va display"),
    "av1_vaapi": ("av1_vaapi", "vaapi", "/dev/dri", "va display"),
    "hevc_videotoolbox": ("hevc_videotoolbox", "videotoolbox"),
}
ENCODER_FAILURE_MARKERS = (
    "cannot",
    "could not",
    "does not support",
    "error",
    "failed",
    "failure",
    "no capable",
    "no device",
    "no nvenc",
    "no va",
    "not available",
    "not found",
    "too many concurrent",
    "unable",
    "unsupported",
)
NON_ENCODER_FAILURE_MARKERS = (
    "broken pipe",
    "could not write header",
    "error opening output",
    "error writing trailer",
    "muxer",
    "no space left on device",
    "permission denied",
    "read-only file system",
)


def runtime_encoder_failure_diagnostic(
    message: str, encoder: Optional[str]
) -> Optional[str]:
    if encoder not in HARDWARE_HEVC_ENCODERS | HARDWARE_AV1_ENCODERS | (H264_ENCODERS - {"libx264"}):
        return None

    backend_markers = ENCODER_BACKEND_MARKERS.get(encoder, ENCODER_BACKEND_MARKERS.get(encoder.replace("h264_", "hevc_"), (encoder,)))
    for line in message.splitlines():
        lowered = line.lower()
        if any(marker in lowered for marker in NON_ENCODER_FAILURE_MARKERS):
            continue
        if (
            any(marker in lowered for marker in backend_markers)
            and any(marker in lowered for marker in ENCODER_FAILURE_MARKERS)
        ):
            return line.strip()[:300]
    return None


def latest_progress_time(message: str) -> float:
    latest = 0.0
    for line in message.splitlines():
        if line.startswith("out_time="):
            latest = max(latest, parse_time(line.partition("=")[2]))
    return latest


def probe_av1_encoder(
    ffmpeg_path: Path, av1_settings: Dict[str, Any]
) -> Tuple[bool, str]:
    encoder = str(av1_settings.get("encoder", "libsvtav1"))
    cache_key = (
        str(ffmpeg_path),
        encoder,
        str(av1_settings.get("bitrate", "2500k")),
        str(av1_settings.get("max_bitrate", "10000k")),
        str(av1_settings.get("preset", "8")),
    )
    if cache_key in AV1_ENCODER_PROBE_CACHE:
        return AV1_ENCODER_PROBE_CACHE[cache_key]

    input_args = [str(ffmpeg_path), "-hide_banner", "-loglevel", "error"]
    if encoder == "av1_vaapi":
        input_args.extend(
            [
                "-init_hw_device",
                "vaapi=vaapi0:/dev/dri/renderD128",
                "-filter_hw_device",
                "vaapi0",
            ]
        )
    input_args.extend(
        [
            "-f",
            "lavfi",
            "-i",
            ENCODER_PROBE_TESTSRC,
            "-frames:v",
            "1",
        ]
    )

    video_args = audio_stripped_encoding_args(
        build_av1_encoding_args(av1_settings, "mkv")
    )
    probe_cmd = input_args + video_args + ["-an", "-f", "null", "-"]

    try:
        result = subprocess.run(
            probe_cmd,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **hidden_process_kwargs(),
        )
        message = (result.stderr or result.stdout or "").strip()
        probe_result = (result.returncode == 0, message)
    except (OSError, subprocess.SubprocessError) as e:
        probe_result = (False, str(e))

    AV1_ENCODER_PROBE_CACHE[cache_key] = probe_result
    return probe_result


async def probe_av1_encoder_nonblocking(
    ffmpeg_path: Path, av1_settings: Dict[str, Any]
) -> Tuple[bool, str]:
    async with AV1_ENCODER_PROBE_LOCK:
        probe_task = asyncio.create_task(
            asyncio.to_thread(
                probe_av1_encoder, ffmpeg_path, av1_settings
            )
        )
        try:
            return await asyncio.shield(probe_task)
        except asyncio.CancelledError:
            await asyncio.shield(probe_task)
            raise


async def resolve_av1_settings_for_recording(
    av1_settings: Dict[str, Any],
    ffmpeg_path: Path,
    runtime_failures: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    if not av1_settings.get("enable", False):
        return av1_settings

    active_settings = dict(av1_settings)
    selected_encoder = str(active_settings.get("encoder", "libsvtav1"))
    runtime_failures = runtime_failures or {}
    if selected_encoder in runtime_failures:
        encoder_works = False
        probe_message = runtime_failures[selected_encoder]
    else:
        encoder_works, probe_message = await probe_av1_encoder_nonblocking(
            ffmpeg_path, active_settings
        )
    if encoder_works:
        return active_settings

    logger.warning(
        tr(
            "record.av1_unusable",
            encoder=selected_encoder,
            message=summarize_probe_error(probe_message),
        )
    )

    for fallback_encoder in AV1_SOFTWARE_FALLBACK_ENCODERS:
        if fallback_encoder == selected_encoder:
            continue
        fallback_settings = dict(active_settings)
        fallback_settings["encoder"] = fallback_encoder
        fallback_settings["preset"] = ENCODER_DEFAULT_PRESETS[
            fallback_encoder
        ]
        fallback_works, fallback_message = await probe_av1_encoder_nonblocking(
            ffmpeg_path, fallback_settings
        )
        if fallback_works:
            logger.warning(
                tr(
                    "record.av1_fallback",
                    fallback=fallback_encoder,
                    selected=selected_encoder,
                )
            )
            return fallback_settings
        logger.warning(
            tr(
                "record.av1_fallback_unusable",
                encoder=fallback_encoder,
                message=summarize_probe_error(fallback_message),
            )
        )

    disabled_settings = dict(active_settings)
    disabled_settings["enable"] = False
    logger.warning(tr("record.av1_no_encoder"))
    return disabled_settings


def build_hevc_probe_args(hevc_settings: Dict[str, Any]) -> List[str]:
    encoder = hevc_settings.get("encoder", "libx265")
    bitrate = hevc_settings.get("bitrate", "2500k")
    max_bitrate = hevc_settings.get("max_bitrate", "10000k")
    preset = str(hevc_settings.get("preset", "ultrafast")).strip()
    bufsize = calculate_bufsize(max_bitrate)
    if encoder == "libx265" and preset not in LIBX265_PRESETS:
        preset = "ultrafast"

    if encoder == "hevc_nvenc":
        return [
            "-c:v",
            "hevc_nvenc",
            "-preset",
            nvenc_preset(preset),
            "-b:v",
            bitrate,
            "-maxrate",
            max_bitrate,
            "-bufsize",
            bufsize,
            "-rc",
            "vbr",
        ]
    if encoder == "hevc_qsv":
        return [
            "-c:v",
            "hevc_qsv",
            "-preset",
            preset,
            "-b:v",
            bitrate,
            "-maxrate",
            max_bitrate,
            "-bufsize",
            bufsize,
        ]
    if encoder == "hevc_amf":
        return [
            "-c:v",
            "hevc_amf",
            "-quality",
            preset,
            "-usage",
            "transcoding",
            "-rc",
            "vbr_peak",
            "-b:v",
            bitrate,
            "-maxrate",
            max_bitrate,
            "-bufsize",
            bufsize,
        ]
    if encoder == "hevc_vaapi":
        return [
            "-vf",
            "format=nv12,hwupload",
            "-c:v",
            "hevc_vaapi",
            "-b:v",
            bitrate,
            "-maxrate",
            max_bitrate,
            "-bufsize",
            bufsize,
        ]
    if encoder == "hevc_videotoolbox":
        return [
            "-c:v",
            "hevc_videotoolbox",
            "-allow_sw",
            "1",
            "-realtime",
            "true",
            "-b:v",
            bitrate,
            "-maxrate",
            max_bitrate,
            "-bufsize",
            bufsize,
        ]
    return [
        "-c:v",
        "libx265",
        "-preset",
        preset,
        "-b:v",
        bitrate,
        "-maxrate",
        max_bitrate,
        "-bufsize",
        bufsize,
        "-tune",
        "zerolatency",
    ]


def probe_hevc_encoder(
    ffmpeg_path: Path, hevc_settings: Dict[str, Any]
) -> Tuple[bool, str]:
    encoder = str(hevc_settings.get("encoder", "libx265"))
    cache_key = (
        str(ffmpeg_path),
        encoder,
        str(hevc_settings.get("bitrate", "2500k")),
        str(hevc_settings.get("max_bitrate", "10000k")),
        str(hevc_settings.get("preset", "ultrafast")),
    )
    if cache_key in HEVC_ENCODER_PROBE_CACHE:
        return HEVC_ENCODER_PROBE_CACHE[cache_key]

    input_args = [str(ffmpeg_path), "-hide_banner", "-loglevel", "error"]
    if encoder == "hevc_vaapi":
        input_args.extend(
            [
                "-init_hw_device",
                "vaapi=vaapi0:/dev/dri/renderD128",
                "-filter_hw_device",
                "vaapi0",
            ]
        )
    input_args.extend(
        [
            "-f",
            "lavfi",
            "-i",
            ENCODER_PROBE_TESTSRC,
            "-frames:v",
            "1",
        ]
    )

    probe_cmd = input_args + build_hevc_probe_args(hevc_settings) + [
        "-an",
        "-f",
        "null",
        "-",
    ]

    try:
        result = subprocess.run(
            probe_cmd,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **hidden_process_kwargs(),
        )
        message = (result.stderr or result.stdout or "").strip()
        probe_result = (result.returncode == 0, message)
    except (OSError, subprocess.SubprocessError) as e:
        probe_result = (False, str(e))

    HEVC_ENCODER_PROBE_CACHE[cache_key] = probe_result
    return probe_result


async def probe_hevc_encoder_nonblocking(
    ffmpeg_path: Path, hevc_settings: Dict[str, Any]
) -> Tuple[bool, str]:
    async with HEVC_ENCODER_PROBE_LOCK:
        probe_task = asyncio.create_task(
            asyncio.to_thread(
                probe_hevc_encoder, ffmpeg_path, hevc_settings
            )
        )
        try:
            return await asyncio.shield(probe_task)
        except asyncio.CancelledError:
            await asyncio.shield(probe_task)
            raise


async def resolve_hevc_settings_for_recording(
    hevc_settings: Dict[str, Any],
    ffmpeg_path: Path,
    runtime_failures: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    if not hevc_settings.get("enable", False):
        return hevc_settings

    active_settings = dict(hevc_settings)
    selected_encoder = str(active_settings.get("encoder", "libx265"))
    runtime_failures = runtime_failures or {}
    if selected_encoder in runtime_failures:
        encoder_works = False
        probe_message = runtime_failures[selected_encoder]
    else:
        encoder_works, probe_message = await probe_hevc_encoder_nonblocking(
            ffmpeg_path, active_settings
        )
    if encoder_works:
        return active_settings

    logger.warning(
        tr(
            "record.hevc_unusable",
            encoder=selected_encoder,
            message=summarize_probe_error(probe_message),
        )
    )

    for fallback_encoder in HEVC_SOFTWARE_FALLBACK_ENCODERS:
        if fallback_encoder == selected_encoder:
            continue
        fallback_settings = dict(active_settings)
        fallback_settings["encoder"] = fallback_encoder
        if fallback_encoder == "libx265":
            fallback_preset = str(fallback_settings.get("preset", ""))
            if fallback_preset not in LIBX265_PRESETS:
                fallback_settings["preset"] = "ultrafast"
        fallback_works, fallback_message = await probe_hevc_encoder_nonblocking(
            ffmpeg_path, fallback_settings
        )
        if fallback_works:
            logger.warning(
                tr(
                    "record.hevc_fallback",
                    fallback=fallback_encoder,
                    selected=selected_encoder,
                )
            )
            return fallback_settings
        logger.warning(
            tr(
                "record.hevc_fallback_unusable",
                encoder=fallback_encoder,
                message=summarize_probe_error(fallback_message),
            )
        )

    disabled_settings = dict(active_settings)
    disabled_settings["enable"] = False
    logger.warning(tr("record.hevc_no_encoder"))
    return disabled_settings


def build_av1_encoding_args(
    av1_settings: Dict[str, Any], recording_format: str
) -> List[str]:
    encoder = av1_settings.get("encoder", "libsvtav1")
    bitrate = av1_settings.get("bitrate", "2500k")
    max_bitrate = av1_settings.get("max_bitrate", "10000k")
    preset = str(av1_settings.get("preset", "8")).strip()
    bufsize = calculate_bufsize(max_bitrate)

    if encoder == "libaom-av1":
        encoding_args = [
            "-c:v",
            "libaom-av1",
            "-cpu-used",
            numeric_preset(preset, "6"),
            "-b:v",
            bitrate,
            *capped_vbr_args(bitrate, max_bitrate, bufsize),
        ]
    elif encoder == "av1_nvenc":
        encoding_args = [
            "-c:v",
            "av1_nvenc",
            "-preset",
            nvenc_preset(preset),
            "-b:v",
            bitrate,
            "-maxrate",
            max_bitrate,
            "-bufsize",
            bufsize,
            "-rc",
            "vbr",
        ]
    elif encoder == "av1_qsv":
        encoding_args = [
            "-c:v",
            "av1_qsv",
            "-preset",
            preset,
            "-b:v",
            bitrate,
            *capped_vbr_args(bitrate, max_bitrate, bufsize),
        ]
    elif encoder == "av1_amf":
        encoding_args = [
            "-c:v",
            "av1_amf",
            "-quality",
            preset,
            "-usage",
            "transcoding",
            "-rc",
            "vbr_peak",
            "-b:v",
            bitrate,
            *capped_vbr_args(bitrate, max_bitrate, bufsize),
        ]
    elif encoder == "av1_vaapi":
        encoding_args = [
            "-vf",
            "format=nv12,hwupload",
            "-c:v",
            "av1_vaapi",
            "-rc_mode",
            "VBR",
            "-b:v",
            bitrate,
            *capped_vbr_args(bitrate, max_bitrate, bufsize),
        ]
    else:
        encoding_args = [
            "-c:v",
            "libsvtav1",
            "-preset",
            numeric_preset(preset, "8"),
            "-b:v",
            bitrate,
            "-svtav1-params",
            "rc=1",
        ]

    if recording_format == "webm":
        encoding_args.extend(["-c:a", "libopus", "-b:a", "128k"])
    else:
        encoding_args.extend(["-c:a", "copy"])

    return encoding_args


async def record_stream(
    channel: Dict[str, Any],
    headers: Dict[str, str],
    session: aiohttp.ClientSession,
    delay: int,
    timeout: int,
    ffmpeg_path: Path,
    stream_segment_threads: int,
    hevc_settings: Dict[str, Any],
    av1_settings: Dict[str, Any],
    output_format: str,
    recording_split_minutes: int,
    h264_settings: Optional[Dict[str, Any]] = None,
    quality_settings: Optional[Dict[str, Any]] = None,
    record_previous_hour: bool = False,
    native_live: Optional[NativeLiveClient] = None,
    recording_split_mode: Optional[str] = None,
    recording_split_size_mb: Optional[int] = None,
    auto_upscale: bool = True,
) -> None:
    live_info_reader = (get_live_info if native_live is None
                        else partial(get_live_info, native=native_live))
    platform_name = channel_platform(channel)
    channel_name = channel.get("name", "Unknown")
    channel_id = str(channel.get("id", "Unknown"))
    progress_key = channel_key(platform_name, channel_id)
    channel_password = sanitize_channel_password(channel.get("password", ""))
    output_format = normalize_output_format(output_format)

    def _resolve_split_for_channel(
        ch: Dict[str, Any],
        raw_cfg: Dict[str, Any],
        mode_hint: Optional[str],
        minutes_hint: int,
        size_mb_hint: Optional[int],
    ) -> Tuple[str, int, int]:
        if (
            mode_hint is None
            and ch.get("recording_split_mode") is None
            and raw_cfg.get("recording_split_mode") is None
        ):
            mins = effective_split(ch, minutes_hint)
            return ("time", mins * 60, 0) if mins > 0 else ("off", 0, 0)
        effective_cfg = dict(raw_cfg)
        if "recording_split_mode" not in effective_cfg:
            effective_cfg["recording_split_mode"] = (
                mode_hint if mode_hint is not None else DEFAULT_RECORDING_SPLIT_MODE
            )
        if "recording_split_minutes" not in effective_cfg:
            effective_cfg["recording_split_minutes"] = minutes_hint
        if "recording_split_size_mb" not in effective_cfg:
            effective_cfg["recording_split_size_mb"] = (
                size_mb_hint
                if size_mb_hint is not None
                else DEFAULT_RECORDING_SPLIT_SIZE_MB
            )
        return effective_split_settings(ch, effective_cfg)

    split_mode, split_seconds, split_size_bytes = _resolve_split_for_channel(
        channel, {}, recording_split_mode, recording_split_minutes, recording_split_size_mb
    )
    recording_split_minutes = split_seconds // 60 if split_seconds > 0 else 0
    continuity = RecordingContinuity()
    h264_settings = normalize_h264_settings(h264_settings)
    quality_settings = normalize_quality(channel.get("quality_settings") or quality_settings)
    if h264_settings["enable"]:
        hevc_settings = dict(hevc_settings, enable=False)
        av1_settings = dict(av1_settings, enable=False)
    logger.info(tr("record.attempting_channel", channel_name=channel_name))
    if delay > 0:
        try:
            await asyncio.wait_for(
                shutdown_event.wait(), timeout=delay
            )
            return
        except asyncio.TimeoutError:
            pass

    if channel.get("active", "on") == "off":
        logger.info(tr("record.channel_inactive", channel_name=channel_name))
        return

    recording_started = False
    temp_output_path: Optional[Path] = None
    final_output_path: Optional[Path] = None
    segment_output_template: Optional[str] = None
    active_attempt: Optional[RecordingProcessSandbox] = None
    runtime_av1_failures: Dict[str, str] = {}
    runtime_hevc_failures: Dict[str, str] = {}
    runtime_h264_failures: Dict[str, str] = {}
    consecutive_streamlink_failures = 0
    media_buffer_directory = None
    media_buffer_live_id = None
    last_tc_live_id = None
    rejected_auth_signature: Optional[Tuple[str, str, str]] = None
    force_password_retry = False
    chzzk_auth_cooldown: Optional[Tuple[Any, str, float]] = None
    consecutive_auth_http_errors = 0

    async def _wait_chzzk_cooldown(initial_cookie_sig: str, until_mono: float) -> bool:
        while not shutdown_event.is_set():
            remaining = until_mono - time.monotonic()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(
                    shutdown_event.wait(), timeout=min(5.0, remaining)
                )
                return False
            except asyncio.TimeoutError:
                pass
            if chzzk_cookie_signature(await get_session_cookies()) != initial_cookie_sig:
                return True
        return False

    try:
        while not shutdown_event.is_set():
            stream_url = (
                f"https://twitcasting.tv/{quote(channel_id, safe=':')}"
                if platform_name == PLATFORM_TWITCASTING
                else f"https://chzzk.naver.com/live/{channel['id']}"
            )
            if stream_url:
                logger.debug(f"Found stream URL for channel: {channel_name}")
                try:
                    tc_cookies: Dict[str, str] = {}
                    cookies: Dict[str, str] = {}
                    user_agent = DEFAULT_CHZZK_USER_AGENT
                    chzzk_needs_auth = False
                    plan: Optional[Dict[str, Any]] = None
                    auth_sig: Optional[Tuple[str, str, str]] = None
                    consecutive_live_info_errors = 0
                    last_idle_logged_status: Optional[str] = None
                    while not shutdown_event.is_set():
                        raw_config = await load_config_async()
                        latest = await load_settings()
                        current = next(
                            (
                                item
                                for item in latest[2]
                                if channel_platform(item) == platform_name
                                and item["id"] == channel_id
                            ),
                            None,
                        )
                        if current is not None:
                            if current.get("active") == "off":
                                return
                            timeout = latest[0]
                            if platform_name == PLATFORM_TWITCASTING:
                                channel_password = sanitize_channel_password(
                                    current.get("password", "")
                                )

                        if platform_name == PLATFORM_TWITCASTING:
                            tc_cookies = await get_twitcasting_cookies()
                            status, live_info = await get_twitcasting_live_info(
                                channel, tc_cookies, session
                            )
                            if shutdown_event.is_set():
                                break
                            if status == "OPEN":
                                current_tc_live_id = str(live_info.get("liveId", ""))
                                auth_sig = (
                                    current_tc_live_id,
                                    hashlib.sha256(
                                        channel_password.encode("utf-8")
                                    ).hexdigest(),
                                    hashlib.sha256(
                                        "|".join(
                                            f"{k}={tc_cookies.get(k, '')}"
                                            for k in TWITCASTING_COOKIE_NAMES
                                        ).encode("utf-8")
                                    ).hexdigest(),
                                )
                                if rejected_auth_signature == auth_sig:
                                    wait_budget = min(max(timeout, 60), 120)
                                    slept = 0
                                    while (
                                        slept < wait_budget
                                        and not shutdown_event.is_set()
                                    ):
                                        try:
                                            await asyncio.wait_for(
                                                shutdown_event.wait(), timeout=5
                                            )
                                            break
                                        except asyncio.TimeoutError:
                                            slept += 5
                                        fresh = await load_settings()
                                        fresh_ch = next(
                                            (
                                                item
                                                for item in fresh[2]
                                                if channel_platform(item)
                                                == PLATFORM_TWITCASTING
                                                and item["id"] == channel_id
                                            ),
                                            None,
                                        )
                                        fresh_pw = (
                                            sanitize_channel_password(
                                                fresh_ch.get("password", "")
                                            )
                                            if fresh_ch is not None
                                            else channel_password
                                        )
                                        fresh_tc = await get_twitcasting_cookies()
                                        fresh_sig = (
                                            current_tc_live_id,
                                            hashlib.sha256(
                                                fresh_pw.encode("utf-8")
                                            ).hexdigest(),
                                            hashlib.sha256(
                                                "|".join(
                                                    f"{k}={fresh_tc.get(k, '')}"
                                                    for k in TWITCASTING_COOKIE_NAMES
                                                ).encode("utf-8")
                                            ).hexdigest(),
                                        )
                                        if fresh_sig != rejected_auth_signature:
                                            rejected_auth_signature = None
                                            break
                                    continue
                                if (
                                    current is not None
                                    and current_tc_live_id != last_tc_live_id
                                ):
                                    (
                                        timeout,
                                        stream_segment_threads,
                                        _,
                                        _,
                                        hevc_settings,
                                        av1_settings,
                                        output_format,
                                        recording_split_minutes,
                                        h264_settings,
                                        quality_settings,
                                        record_previous_hour,
                                    ) = latest
                                    channel = current
                                    channel_name = channel["name"]
                                    channel_password = sanitize_channel_password(
                                        channel.get("password", "")
                                    )
                                    split_mode, split_seconds, split_size_bytes = (
                                        _resolve_split_for_channel(
                                            channel,
                                            raw_config,
                                            recording_split_mode,
                                            recording_split_minutes,
                                            recording_split_size_mb,
                                        )
                                    )
                                    recording_split_minutes = (
                                        split_seconds // 60 if split_seconds > 0 else 0
                                    )
                                    quality_settings = normalize_quality(
                                        channel.get("quality_settings")
                                        or quality_settings
                                    )
                                if current_tc_live_id != last_tc_live_id:
                                    channel_name = await sync_live_channel_name(
                                        platform_name, channel, live_info
                                    )
                                last_tc_live_id = current_tc_live_id
                                plan = {"stream": "best", "filters": []}
                                break
                            if status == "CLOSE":
                                rejected_auth_signature = None
                                force_password_retry = False
                                runtime_av1_failures.clear()
                                runtime_hevc_failures.clear()
                                runtime_h264_failures.clear()
                        else:
                            rl_remaining = global_rate_limit_remaining()
                            if rl_remaining > 0:
                                try:
                                    await asyncio.wait_for(
                                        shutdown_event.wait(),
                                        timeout=min(
                                            rl_remaining,
                                            GLOBAL_RATE_LIMIT_MAX_SECONDS
                                            + GLOBAL_RATE_LIMIT_JITTER_SECONDS,
                                        ),
                                    )
                                except asyncio.TimeoutError:
                                    pass
                                continue
                            cookies = await get_session_cookies()
                            user_agent = get_chzzk_user_agent(raw_config)
                            if chzzk_auth_cooldown is not None:
                                _, cd_sig, cd_until = chzzk_auth_cooldown
                                cur_sig = chzzk_cookie_signature(cookies)
                                if cur_sig == cd_sig and time.monotonic() < cd_until:
                                    await _wait_chzzk_cooldown(cd_sig, cd_until)
                                    chzzk_auth_cooldown = None
                                    continue
                                chzzk_auth_cooldown = None
                            headers = get_public_headers(user_agent=user_agent)
                            status, live_info = await live_info_reader(
                                channel, headers, cookies, session
                            )
                            if shutdown_event.is_set():
                                break
                            if status == "AUTH_ERROR":
                                consecutive_auth_http_errors += 1
                                if consecutive_auth_http_errors >= 2:
                                    err_status = live_info.get("status", 401)
                                    logger.warning(
                                        tr(
                                            "record.chzzk_auth_http_cooldown",
                                            channel_name=channel_name,
                                            status=err_status,
                                            minutes=CHZZK_AUTH_COOLDOWN_SECONDS // 60,
                                        )
                                    )
                                    await _wait_chzzk_cooldown(
                                        chzzk_cookie_signature(cookies),
                                        time.monotonic() + CHZZK_AUTH_COOLDOWN_SECONDS,
                                    )
                                    consecutive_auth_http_errors = 0
                                    continue
                                status = ""
                            if status == "OPEN":
                                consecutive_auth_http_errors = 0
                                chzzk_needs_auth = live_info_requires_auth(live_info)
                                # Keep the rendition and resume cursor stable during recovery.
                                if (current is not None
                                        and live_info.get("liveId") != continuity.live_id):
                                    (
                                        timeout, stream_segment_threads, _, _,
                                        hevc_settings, av1_settings, output_format,
                                        recording_split_minutes, h264_settings,
                                        quality_settings, record_previous_hour,
                                    ) = latest
                                    channel = current
                                    channel_name = channel["name"]
                                    split_mode, split_seconds, split_size_bytes = (
                                        _resolve_split_for_channel(
                                            channel,
                                            raw_config,
                                            recording_split_mode,
                                            recording_split_minutes,
                                            recording_split_size_mb,
                                        )
                                    )
                                    recording_split_minutes = (
                                        split_seconds // 60 if split_seconds > 0 else 0
                                    )
                                    quality_settings = normalize_quality(
                                        channel.get("quality_settings") or quality_settings
                                    )
                                if live_info.get("liveId") != continuity.live_id:
                                    channel_name = await sync_live_channel_name(
                                        platform_name, channel, live_info
                                    )
                                try:
                                    plan = await prepare_recording_quality(
                                        stream_url,
                                        cookies,
                                        ffmpeg_path,
                                        quality_settings,
                                        include_auth=chzzk_needs_auth,
                                        user_agent=user_agent,
                                    )
                                except (ValueError, OSError, TimeoutError):
                                    if shutdown_event.is_set():
                                        break
                                    # The broadcast may have ended between the live
                                    # check and Streamlink's separate quality lookup.
                                    status, live_info = await live_info_reader(
                                        channel, headers, cookies, session
                                    )
                                    if shutdown_event.is_set():
                                        break
                                    if status == "OPEN":
                                        logger.warning(
                                            "%s: %s", channel_name,
                                            tr("gui.quality_unavailable"),
                                        )
                                else:
                                    if plan is None:
                                        return
                                    break
                            if status == "CLOSE":
                                chzzk_auth_cooldown = None
                                consecutive_auth_http_errors = 0
                                if media_buffer_directory is not None:
                                    try:
                                        await asyncio.to_thread(cleanup_buffer_directory, media_buffer_directory)
                                    except OSError:
                                        logger.warning(tr('record.buffer_cleanup_failed', channel_name=channel_name))
                                    media_buffer_directory = None
                                runtime_av1_failures.clear()
                                runtime_hevc_failures.clear()
                                runtime_h264_failures.clear()

                        if status == "OPEN":
                            consecutive_live_info_errors = 0
                            last_idle_logged_status = None
                        if status != "OPEN":
                            if status == "":
                                consecutive_live_info_errors += 1
                                error_timeout = clamp_int(
                                    raw_config.get("error_timeout"),
                                    default=DEFAULT_ERROR_RESCAN_INTERVAL_SECONDS,
                                    min_value=MIN_ERROR_RESCAN_INTERVAL_SECONDS,
                                    max_value=MAX_ERROR_RESCAN_INTERVAL_SECONDS,
                                )
                                wait_seconds = max(
                                    timeout,
                                    min(
                                        error_timeout,
                                        timeout
                                        * (2 ** min(consecutive_live_info_errors - 1, 20)),
                                    ),
                                )
                            else:
                                consecutive_live_info_errors = 0
                                wait_seconds = timeout
                            idle_msg = tr("record.waiting_live", channel_name=channel_name)
                            if status != last_idle_logged_status:
                                logger.info(idle_msg)
                                last_idle_logged_status = status
                            else:
                                logger.debug(idle_msg)
                        else:
                            wait_seconds = timeout
                        try:
                            await asyncio.wait_for(
                                shutdown_event.wait(), timeout=wait_seconds
                            )
                        except asyncio.TimeoutError:
                            continue

                    if shutdown_event.is_set() or plan is None:
                        break
                    last_idle_logged_status = None

                    if platform_name == PLATFORM_CHZZK:
                        continuity.begin(live_info.get("liveId"))
                        if not continuity.initial_handled:
                            record_previous_hour = await previous_hour_for_start(
                                channel, record_previous_hour
                            )

                    active_av1_settings = (
                        await resolve_av1_settings_for_recording(
                            av1_settings,
                            ffmpeg_path,
                            runtime_av1_failures,
                        )
                    )
                    enable_av1 = active_av1_settings.get("enable", False)
                    av1_encoder = (
                        active_av1_settings.get("encoder", "libsvtav1")
                        if enable_av1
                        else None
                    )
                    active_hevc_settings = hevc_settings
                    if not enable_av1 and output_format != "webm":
                        active_hevc_settings = (
                            await resolve_hevc_settings_for_recording(
                                hevc_settings,
                                ffmpeg_path,
                                runtime_hevc_failures,
                            )
                        )
                    enable_hevc = (
                        active_hevc_settings.get("enable", False)
                        and not enable_av1
                    )
                    encoder = (
                        active_hevc_settings.get("encoder", "libx265")
                        if enable_hevc
                        else None
                    )
                    active_h264_settings = dict(h264_settings)
                    if plan["filters"] and not enable_av1 and not enable_hevc:
                        active_h264_settings["enable"] = True
                    # WebM requires VP9/AV1. Explicit H.264 selects MKV instead.
                    if output_format == "webm" and not h264_settings["enable"]:
                        active_h264_settings["enable"] = False
                    active_h264_settings = await resolve_h264_settings(
                        active_h264_settings, ffmpeg_path, runtime_h264_failures
                    )
                    enable_h264 = active_h264_settings["enable"] and not enable_av1 and not enable_hevc
                    if enable_h264:
                        encoder = active_h264_settings["encoder"]
                    logger.info(tr("gui.quality_selected", channel_name=channel_name,
                                   quality=plan["stream"], filters=", ".join(plan["filters"]) or tr("gui.quality_original")))

                    current_time = time.strftime("%Y-%m-%d %H:%M:%S")
                    original_live_title = str(live_info.get("liveTitle") or "")
                    output_dir = resolve_output_dir(
                        channel.get("output_dir", FIXED_OUTPUT_DIR)
                    )
                    recording_format = output_format
                    if enable_h264 and recording_format == "webm":
                        recording_format = "mkv"
                        logger.warning(tr("gui.h264_webm_fallback"))
                    if enable_av1 and recording_format == "ts":
                        logger.warning(
                            tr("record.av1_ts_fallback", channel_name=channel_name)
                        )
                        recording_format = "mkv"
                    base_output_name = build_base_output_name(
                        current_time,
                        platform_name,
                        channel_name,
                        original_live_title,
                        sanitize_filename_component,
                    )
                    output_dir.mkdir(parents=True, exist_ok=True)
                    warn_if_low_disk_space(output_dir, channel_name)
                    current_live_id = live_info.get('liveId')
                    if platform_name == PLATFORM_CHZZK:
                        if media_buffer_directory is not None and media_buffer_live_id != current_live_id:
                            try:
                                await asyncio.to_thread(cleanup_buffer_directory, media_buffer_directory)
                            except OSError:
                                logger.warning(tr('record.buffer_cleanup_failed', channel_name=channel_name))
                            media_buffer_directory = None
                        if media_buffer_directory is None:
                            try:
                                media_buffer_directory = tempfile.TemporaryDirectory(
                                    prefix=buffer_dir_prefix(BASE_DIR))
                                media_buffer_live_id = current_live_id
                            except OSError:
                                logger.warning(tr('record.buffer_unavailable', channel_name=channel_name))
                    is_split_active = split_seconds > 0 or split_size_bytes > 0
                    segment_output_template = None
                    reserved_output_path: Optional[Path] = None
                    if is_split_active:
                        segment_output_path, segment_output_template = (
                            unique_segment_template(
                                output_dir, base_output_name, recording_format
                            )
                        )
                        first_seg = output_dir / segment_filename(
                            segment_output_template, 1
                        )
                        first_part = output_dir / f"{first_seg.name}.part"
                        if first_seg.exists() and not first_part.exists():
                            with contextlib.suppress(OSError):
                                first_seg.replace(first_part)
                        reserved_output_path = first_part
                        temp_output_path = None
                        final_output_path = None
                        if split_size_bytes > 0:
                            logger.info(
                                tr(
                                    "record.split_size_enabled",
                                    channel_name=channel_name,
                                    size=f"{split_size_bytes // 1_000_000:,} MB",
                                )
                            )
                        else:
                            logger.info(
                                tr(
                                    "record.split_enabled",
                                    channel_name=channel_name,
                                    interval=format_recording_split_interval(
                                        recording_split_minutes
                                    ),
                                )
                            )
                    else:
                        temp_output_path, final_output_path = (
                            unique_recording_paths(
                                output_dir, base_output_name, recording_format
                            )
                        )
                        reserved_output_path = temp_output_path

                    output_name = segment_output_template or temp_output_path.name
                    title_was_shortened = not output_name.startswith(base_output_name)
                    active_attempt = RecordingProcessSandbox(
                        channel_name,
                        channel_id,
                        use_stop_file=(platform_name == PLATFORM_CHZZK),
                    )
                    streamlink_retry_delay: Optional[int] = None
                    attempt_started_at = time.monotonic()
                    try:
                        # On resume the plugin exposes the checkpoint's rendition
                        # under its base name even if the master changed order.
                        stream_name = plan["stream"]
                        if (
                            platform_name == PLATFORM_CHZZK
                            and continuity.resume
                            and continuity.resume["rendition"] != "unknown"
                        ):
                            stream_name = stream_name.partition("_alt")[0]

                        stream_env: Optional[Dict[str, str]] = None
                        attempt_with_password = False
                        if platform_name == PLATFORM_TWITCASTING:
                            attempt_with_password = bool(
                                channel_password
                                and (
                                    live_info.get("passwordRequired")
                                    or force_password_retry
                                )
                            )
                            if attempt_with_password:
                                stream_env = streamlink_subprocess_env()
                                stream_env["CHZZK_REKODA_TC_PASSWORD"] = (
                                    channel_password
                                )
                            streamlink_cmd = [
                                console_python(),
                                "-m",
                                "streamlink",
                                "--stdout",
                                stream_url,
                                stream_name,
                                "--stream-segment-attempts",
                                str(STREAMLINK_SEGMENT_ATTEMPTS),
                                "--stream-segment-timeout",
                                str(STREAMLINK_SEGMENT_TIMEOUT_SECONDS),
                                "--hls-playlist-reload-attempts",
                                str(STREAMLINK_PLAYLIST_RELOAD_ATTEMPTS),
                                "--stream-timeout",
                                str(STREAMLINK_OUTPUT_TIMEOUT_SECONDS),
                                "--plugin-dirs",
                                str(PLUGIN_DIR_PATH),
                                "--stream-segment-threads",
                                str(min(10, stream_segment_threads)),
                                *twitcasting_http_header_args(channel_id, tc_cookies),
                                "--ffmpeg-ffmpeg",
                                str(ffmpeg_path),
                                "--ffmpeg-copyts",
                                "--ffmpeg-start-at-zero",
                            ]
                        else:
                            streamlink_cmd = [
                                console_python(), "-m", "streamlink",
                                "--stdout",
                                stream_url,
                                stream_name,
                                *continuity.arguments(record_previous_hour),
                                *(["--chzzk-prefer-standard-hls"] if raw_config.get("prefer_standard_hls") is True else []),
                                '--chzzk-buffer-dir',
                                media_buffer_directory.name if media_buffer_directory is not None else '-',
                                *active_attempt.stop_arguments(),
                                "--stream-segment-attempts",
                                str(STREAMLINK_SEGMENT_ATTEMPTS),
                                "--stream-segment-timeout",
                                str(STREAMLINK_SEGMENT_TIMEOUT_SECONDS),
                                "--hls-playlist-reload-attempts",
                                str(STREAMLINK_PLAYLIST_RELOAD_ATTEMPTS),
                                "--stream-timeout",
                                str(STREAMLINK_OUTPUT_TIMEOUT_SECONDS),
                                "--plugin-dirs",
                                str(PLUGIN_DIR_PATH),
                                "--stream-segment-threads",
                                str(min(10, stream_segment_threads)),
                                *streamlink_http_header_args(
                                    cookies,
                                    include_auth=chzzk_needs_auth,
                                    user_agent=user_agent,
                                ),
                                "--ffmpeg-ffmpeg",
                                str(ffmpeg_path),
                                "--ffmpeg-copyts",
                                "--ffmpeg-start-at-zero",
                            ]

                        if stream_env is not None:
                            stream_process = await active_attempt.start_streamlink(
                                streamlink_cmd, env=stream_env
                            )
                        else:
                            stream_process = await active_attempt.start_streamlink(
                                streamlink_cmd
                            )
                        if stream_process.stdout is None:
                            raise RuntimeError("streamlink stdout pipe was not created")

                        chzzk_auth_block_reason: Optional[str] = None

                        def _on_streamlink_stderr(line: str) -> None:
                            nonlocal chzzk_auth_block_reason
                            if platform_name != PLATFORM_CHZZK:
                                return
                            lowered = line.lower()
                            if "this stream is for adults only" in lowered:
                                chzzk_auth_block_reason = "adults_only"
                            elif (
                                "requires a naver plus membership" in lowered
                                or "can be recorded with a naver plus membership" in lowered
                            ):
                                chzzk_auth_block_reason = "member_only"

                        stream_stderr_task = active_attempt.create_task(
                            read_log_stream(
                                stream_process.stderr,
                                "streamlink",
                                progress_key,
                                continuity if platform_name == PLATFORM_CHZZK else None,
                                channel_name,
                                on_stderr_line=_on_streamlink_stderr,
                            )
                        )

                        prefetched = b""
                        probe = StreamProbeResult(
                            known=False, has_video=True, width=0, height=0
                        )
                        if auto_upscale:
                            probe_task = active_attempt.create_task(
                                prefetch_and_probe(
                                    stream_process.stdout,
                                    ffprobe_executable(ffmpeg_path),
                                ),
                                cancel_on_cleanup=True,
                            )
                            probe_shutdown_task = active_attempt.create_task(
                                shutdown_event.wait(), cancel_on_cleanup=True
                            )
                            probe_done, _ = await asyncio.wait(
                                [probe_task, probe_shutdown_task],
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if shutdown_event.is_set() or probe_task not in probe_done:
                                probe_task.cancel()
                                await asyncio.gather(probe_task, return_exceptions=True)
                                await active_attempt.stop_streamlink()
                                await drain_task(stream_stderr_task)
                                break
                            probe_shutdown_task.cancel()
                            prefetched, probe = probe_task.result()

                            if (
                                not prefetched
                                and platform_name == PLATFORM_TWITCASTING
                            ):
                                await active_attempt.stop_streamlink()
                                await drain_task(stream_stderr_task)
                                if channel_password and not attempt_with_password:
                                    force_password_retry = True
                                    logger.info(
                                        tr(
                                            "record.twitcasting_password_retry",
                                            channel_name=channel_name,
                                        )
                                    )
                                    continue
                                force_password_retry = False
                                rejected_auth_signature = auth_sig
                                logger.warning(
                                    tr(
                                        "record.twitcasting_auth_failed",
                                        channel_name=channel_name,
                                    )
                                )
                                break

                        force_password_retry = False
                        explicit_video_encoding = bool(
                            enable_av1
                            or enable_hevc
                            or enable_h264
                            or recording_format == "webm"
                        )
                        adaptation = (
                            decide_video_adaptation(
                                probe, recording_format, explicit_video_encoding
                            )
                            if auto_upscale
                            else decide_video_adaptation(
                                StreamProbeResult(known=False, has_video=True),
                                recording_format,
                                explicit_video_encoding,
                            )
                        )
                        if adaptation.mode == "upscale":
                            logger.info(
                                tr(
                                    "record.upscale_enabled",
                                    channel_name=channel_name,
                                    src=f"{probe.width}x{probe.height}",
                                    dst=f"{adaptation.target_width}x{adaptation.target_height}",
                                )
                            )
                        elif adaptation.mode == "audio_still_image":
                            logger.info(
                                tr(
                                    "record.audio_still_image_enabled",
                                    channel_name=channel_name,
                                )
                            )

                        stream_reader = (
                            PrefetchedStreamReader(prefetched, stream_process.stdout)
                            if prefetched
                            else stream_process.stdout
                        )

                        # Start ffmpeg process
                        base_input_args = []
                        encoding_args = []

                        # Handle VAAPI initialization before input
                        if (
                            (
                                enable_hevc
                                and recording_format != "webm"
                                and encoder == "hevc_vaapi"
                            )
                            or (enable_av1 and av1_encoder == "av1_vaapi")
                            or (enable_h264 and encoder == "h264_vaapi")
                        ) and adaptation.override_encoding_args is None:
                            # Attempt to use the default render device
                            base_input_args = [
                                str(ffmpeg_path),
                                "-init_hw_device",
                                "vaapi=vaapi0:/dev/dri/renderD128",
                                "-filter_hw_device",
                                "vaapi0",
                                "-fflags",
                                "+genpts+discardcorrupt",
                                "-i",
                                "pipe:0",
                                *adaptation.extra_input_args,
                                "-y",
                                *adaptation.map_args,
                            ]
                        else:
                            base_input_args = [
                                str(ffmpeg_path),
                                "-fflags",
                                "+genpts+discardcorrupt",
                                "-i",
                                "pipe:0",
                                *adaptation.extra_input_args,
                                "-y",
                                *adaptation.map_args,
                            ]

                        metadata_args = (
                            ["-map_metadata:s:a", "0:s:a"]
                            if (probe.known and not probe.has_video)
                            else [
                                "-map_metadata:s:a",
                                "0:s:a",
                                "-map_metadata:s:v",
                                "0:s:v",
                            ]
                        )

                        if adaptation.override_encoding_args is not None:
                            encoding_args = [
                                *adaptation.override_encoding_args,
                                *metadata_args,
                            ]
                        elif enable_av1:
                            encoding_args = build_av1_encoding_args(
                                active_av1_settings, recording_format
                            )
                            encoding_args.extend(metadata_args)
                        elif recording_format == "webm":
                            if enable_hevc:
                                logger.warning(
                                    tr("record.hevc_ignored_webm", channel_name=channel_name)
                                )
                            encoding_args = [
                                "-c:v",
                                "libvpx-vp9",
                                "-deadline",
                                "realtime",
                                "-cpu-used",
                                "5",
                                "-b:v",
                                "0",
                                "-crf",
                                "32",
                                "-c:a",
                                "libopus",
                                "-b:a",
                                "128k",
                            ]

                        elif enable_hevc:
                            bitrate = active_hevc_settings.get("bitrate", "2500k")
                            max_bitrate = active_hevc_settings.get(
                                "max_bitrate", "10000k"
                            )
                            preset = active_hevc_settings.get("preset", "ultrafast")

                            bufsize = calculate_bufsize(max_bitrate)

                            common_hevc_args = [*metadata_args]
                            if recording_format == "ts" and not is_split_active:
                                common_hevc_args.extend(
                                    [
                                        "-bsf:v",
                                        "hevc_mp4toannexb",
                                    ]
                                )

                            if encoder == "libx265":
                                x265_params = (
                                    "rc-lookahead=20:b-adapt=2:bframes=3:scenecut=40"
                                )
                                encoding_args = [
                                    "-c:v",
                                    "libx265",
                                    "-preset",
                                    preset,
                                    "-b:v",
                                    bitrate,
                                    "-maxrate",
                                    max_bitrate,
                                    "-bufsize",
                                    bufsize,
                                    "-tune",
                                    "zerolatency",
                                    "-tag:v",
                                    "hvc1",
                                    "-x265-params",
                                    x265_params,
                                    "-c:a",
                                    "copy",
                                ]

                            elif encoder == "hevc_nvenc":
                                encoding_args = [
                                    "-c:v",
                                    "hevc_nvenc",
                                    "-preset",
                                    nvenc_preset(preset),
                                    "-b:v",
                                    bitrate,
                                    "-maxrate",
                                    max_bitrate,
                                    "-bufsize",
                                    bufsize,
                                    "-rc",
                                    "vbr",
                                    "-spatial-aq",
                                    "1",
                                    "-tag:v",
                                    "hvc1",
                                    "-c:a",
                                    "copy",
                                ]

                            elif encoder == "hevc_qsv":
                                encoding_args = [
                                    "-c:v",
                                    "hevc_qsv",
                                    "-preset",
                                    preset,
                                    "-b:v",
                                    bitrate,
                                    "-maxrate",
                                    max_bitrate,
                                    "-bufsize",
                                    bufsize,
                                    "-tag:v",
                                    "hvc1",
                                    "-c:a",
                                    "copy",
                                ]

                            elif encoder == "hevc_amf":
                                encoding_args = [
                                    "-c:v",
                                    "hevc_amf",
                                    "-quality",
                                    preset,
                                    "-usage",
                                    "transcoding",
                                    "-rc",
                                    "vbr_peak",
                                    "-b:v",
                                    bitrate,
                                    "-maxrate",
                                    max_bitrate,
                                    "-bufsize",
                                    bufsize,
                                    "-tag:v",
                                    "hvc1",
                                    "-c:a",
                                    "copy",
                                ]
                            elif encoder == "hevc_vaapi":
                                encoding_args = [
                                    "-vf",
                                    "format=nv12,hwupload",
                                    "-c:v",
                                    "hevc_vaapi",
                                    "-b:v",
                                    bitrate,
                                    "-maxrate",
                                    max_bitrate,
                                    "-bufsize",
                                    bufsize,
                                    "-tag:v",
                                    "hvc1",
                                    "-c:a",
                                    "copy",
                                ]

                            elif encoder == "hevc_videotoolbox":
                                encoding_args = [
                                    "-c:v",
                                    "hevc_videotoolbox",
                                    "-allow_sw",
                                    "1",
                                    "-realtime",
                                    "true",
                                    "-b:v",
                                    bitrate,
                                    "-maxrate",
                                    max_bitrate,
                                    "-bufsize",
                                    bufsize,
                                    "-tag:v",
                                    "hvc1",
                                    "-c:a",
                                    "copy",
                                ]

                            else:
                                x265_params = (
                                    "rc-lookahead=20:b-adapt=2:bframes=3:scenecut=40"
                                )
                                encoding_args = [
                                    "-c:v",
                                    "libx265",
                                    "-preset",
                                    preset,
                                    "-b:v",
                                    bitrate,
                                    "-maxrate",
                                    max_bitrate,
                                    "-bufsize",
                                    bufsize,
                                    "-tune",
                                    "zerolatency",
                                    "-tag:v",
                                    "hvc1",
                                    "-x265-params",
                                    x265_params,
                                    "-c:a",
                                    "copy",
                                ]

                            encoding_args.extend(common_hevc_args)

                        elif enable_h264:
                            encoding_args = build_h264_encoding_args(active_h264_settings, recording_format)
                            encoding_args.extend(metadata_args)
                        else:
                            # MPEG-TS selects the Annex B filter for the copied codec.
                            encoding_args = ["-c", "copy", *metadata_args]

                        encoding_args = add_video_filters(
                            encoding_args, [*plan["filters"], *adaptation.filters]
                        )
                        if adaptation.mode == "upscale" and "-fps_mode:v" not in encoding_args:
                            encoding_args = ["-fps_mode:v", "vfr", *encoding_args]
                        if is_split_active:
                            output_args = build_stage1_matroska_output_args()
                        else:
                            if temp_output_path is None:
                                raise RuntimeError("recording output path was not created")
                            output_args = build_output_args(
                                recording_format, temp_output_path, 0
                            )

                        ffmpeg_cmd = base_input_args + encoding_args + output_args

                        ffmpeg_process = await active_attempt.start_ffmpeg(
                            ffmpeg_cmd,
                            stdout=(
                                asyncio.subprocess.PIPE
                                if is_split_active
                                else asyncio.subprocess.DEVNULL
                            ),
                        )
                        if (
                            ffmpeg_process.stdin is None
                            or ffmpeg_process.stderr is None
                            or (is_split_active and ffmpeg_process.stdout is None)
                        ):
                            raise RuntimeError("ffmpeg pipes were not created")

                        if not recording_started:
                            logger.info(
                                tr("record.recording_started", channel_name=channel_name, current_time=current_time)
                            )
                            recording_started = True
                            recording_start_time = current_time

                        # Initialize channel progress data
                        async with channel_progress_lock:
                            channel_progress[progress_key] = {
                                "channel_id": channel_id,
                                "channel_name": channel_name,
                                "bitrate": "N/A",
                                "download_speed": "N/A",
                                "total_size": "N/A",
                                "out_time": "N/A",
                                "recording_start_time": recording_start_time,
                                "output_path": str(temp_output_path or ""),
                                "output_dir": str(output_dir),
                                "segment_template": segment_output_template,
                                "split_seconds": split_seconds,
                                "title": original_live_title,
                            }

                        splitter_task: Optional[asyncio.Task] = None
                        if is_split_active and segment_output_template:
                            async def _on_seg_saved(seg_path: Path) -> None:
                                try:
                                    if title_was_shortened:
                                        await asyncio.to_thread(
                                            save_original_title,
                                            seg_path,
                                            original_live_title,
                                        )
                                except (OSError, UnicodeError) as error:
                                    logger.warning(
                                        tr("gui.title_save_failed", error=error)
                                    )
                                logger.info(tr("record.segment_saved", path=seg_path))
                                warn_if_low_disk_space(output_dir, channel_name)

                            async def _on_seg_incomplete(
                                seg_path: Path, code: int
                            ) -> None:
                                try:
                                    if title_was_shortened and seg_path.exists() and seg_path.stat().st_size:
                                        await asyncio.to_thread(
                                            save_original_title,
                                            seg_path,
                                            original_live_title,
                                        )
                                except (OSError, UnicodeError) as error:
                                    logger.warning(
                                        tr("gui.title_save_failed", error=error)
                                    )
                                if is_enospc_returncode(code):
                                    logger.error(
                                        tr(
                                            "record.disk_full_error",
                                            channel_name=channel_name,
                                            path=output_dir,
                                            returncode=code,
                                        )
                                    )
                                logger.warning(
                                    tr(
                                        "record.incomplete_file_left",
                                        path=seg_path,
                                        returncode=code,
                                    )
                                )

                            async def _on_seg_empty(seg_path: Path) -> None:
                                logger.warning(
                                    tr(
                                        "record.empty_segment_discarded",
                                        channel_name=channel_name,
                                        path=seg_path,
                                    )
                                )

                            splitter = MatroskaSegmentSplitter(
                                ffmpeg_path=ffmpeg_path,
                                recording_format=recording_format,
                                output_dir=output_dir,
                                segment_template=segment_output_template,
                                split_size_bytes=split_size_bytes,
                                split_seconds=split_seconds,
                                is_hevc=bool(
                                    enable_hevc
                                    and adaptation.override_encoding_args is None
                                ),
                                finalize_timeout=FFMPEG_FINALIZE_TIMEOUT_SECONDS,
                                on_segment_saved=_on_seg_saved,
                                on_segment_incomplete=_on_seg_incomplete,
                                on_segment_empty=_on_seg_empty,
                            )
                            active_attempt.splitter = splitter
                            async with channel_progress_lock:
                                if progress_key in channel_progress:
                                    channel_progress[progress_key]["size_reader"] = (
                                        splitter.current_total_disk_bytes
                                    )
                            assert ffmpeg_process.stdout is not None
                            splitter_task = active_attempt.create_task(
                                splitter.run(ffmpeg_process.stdout)
                            )

                        pipe_task = active_attempt.create_task(
                            pipe_stream_to_stdin(
                                stream_reader, ffmpeg_process.stdin, channel_name
                            )
                        )
                        ffmpeg_stderr_task = active_attempt.create_task(
                            read_stream(ffmpeg_process.stderr, progress_key, "stderr",
                                        active_attempt.record_output_error)
                        )
                        ffmpeg_wait_task = active_attempt.create_task(ffmpeg_process.wait())
                        stream_wait_task = active_attempt.create_task(stream_process.wait())
                        shutdown_wait_task = active_attempt.create_task(
                            shutdown_event.wait(), cancel_on_cleanup=True
                        )

                        task_cancelled = False
                        try:
                            done, _ = await asyncio.wait(
                                [
                                    ffmpeg_wait_task,
                                    stream_wait_task,
                                    shutdown_wait_task,
                                ],
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        except asyncio.CancelledError:
                            task_cancelled = True
                            done = set()
                            logger.info(
                                tr(
                                    "record.task_cancelled",
                                    channel_name=channel_name,
                                )
                            )

                        completed_by = None
                        stop_after_attempt = False
                        stream_was_running = not stream_wait_task.done()
                        if task_cancelled or shutdown_wait_task in done:
                            completed_by = (
                                "cancelled" if task_cancelled else "shutdown"
                            )
                            stop_after_attempt = True
                            await active_attempt.stop_streamlink()
                            await drain_task(pipe_task, timeout=PIPE_DRAIN_TIMEOUT_SECONDS)
                            if pipe_task.cancelled():
                                active_attempt.record_output_error('forced_stop')
                            if not await wait_for_task_completion(
                                ffmpeg_wait_task,
                                f"ffmpeg finalize for {channel_name}",
                                FFMPEG_FINALIZE_TIMEOUT_SECONDS,
                            ):
                                active_attempt.record_output_error('forced_stop')
                                await terminate_process(ffmpeg_process, "ffmpeg")

                        elif ffmpeg_wait_task in done:
                            completed_by = "ffmpeg"
                            await active_attempt.stop_streamlink()
                        elif stream_wait_task in done:
                            completed_by = "streamlink"
                            if not await wait_for_task_completion(
                                ffmpeg_wait_task,
                                f"ffmpeg after streamlink ended for {channel_name}",
                                FFMPEG_FINALIZE_TIMEOUT_SECONDS,
                            ):
                                active_attempt.record_output_error('forced_stop')
                                await terminate_process(ffmpeg_process, "ffmpeg")

                        if stream_wait_task and not stream_wait_task.done():
                            await active_attempt.stop_streamlink()
                            await drain_task(stream_wait_task)
                        if ffmpeg_wait_task and not ffmpeg_wait_task.done():
                            active_attempt.record_output_error('forced_stop')
                            await terminate_process(ffmpeg_process, "ffmpeg")
                            await drain_task(ffmpeg_wait_task)

                        await drain_task(pipe_task)
                        await drain_task(stream_stderr_task)
                        await drain_task(ffmpeg_stderr_task)
                        splitter_result = None
                        if splitter_task is not None:
                            await drain_task(
                                splitter_task,
                                timeout=FFMPEG_FINALIZE_TIMEOUT_SECONDS + 10,
                            )
                            if (
                                splitter_task.done()
                                and not splitter_task.cancelled()
                                and splitter_task.exception() is None
                            ):
                                splitter_result = splitter_task.result()
                            active_attempt.splitter = None
                        ffmpeg_diagnostics = ""
                        if (
                            ffmpeg_stderr_task.done()
                            and not ffmpeg_stderr_task.cancelled()
                        ):
                            ffmpeg_diagnostics = ffmpeg_stderr_task.result()

                        ffmpeg_returncode = ffmpeg_process.returncode
                        stream_returncode = stream_process.returncode
                        if (
                            completed_by == "streamlink"
                            and stream_returncode not in (0, None)
                            and not shutdown_event.is_set()
                        ):
                            attempt_duration = time.monotonic() - attempt_started_at
                            if attempt_duration >= STREAMLINK_STABLE_RECORDING_SECONDS:
                                consecutive_streamlink_failures = 0
                            consecutive_streamlink_failures += 1
                            streamlink_retry_delay = streamlink_reconnect_delay(
                                consecutive_streamlink_failures
                            )
                        elif completed_by != "shutdown":
                            consecutive_streamlink_failures = 0

                        retry_with_software = False
                        if (
                            ffmpeg_returncode not in (0, None)
                            and completed_by == "ffmpeg"
                            and stream_was_running
                        ):
                            runtime_failure = (
                                runtime_encoder_failure_diagnostic(
                                    ffmpeg_diagnostics,
                                    av1_encoder if enable_av1 else encoder,
                                )
                            )
                            if runtime_failure and enable_av1 and av1_encoder:
                                runtime_av1_failures[av1_encoder] = runtime_failure
                            elif runtime_failure and enable_hevc and encoder:
                                runtime_hevc_failures[encoder] = runtime_failure
                            elif runtime_failure and enable_h264 and encoder:
                                runtime_h264_failures[encoder] = runtime_failure

                            retry_with_software = (
                                runtime_failure is not None
                                and latest_progress_time(ffmpeg_diagnostics) <= 5
                            )

                        logger.info(
                            tr("record.ffmpeg_exited", channel_name=channel_name, returncode=ffmpeg_returncode)
                        )
                        logger.info(
                            tr("record.stream_process_exited", channel_name=channel_name, returncode=stream_returncode)
                        )
                        if ffmpeg_returncode not in (0, None):
                            stopped_before_input = (
                                completed_by in {"cancelled", "shutdown"}
                                and pipe_task.done()
                                and not pipe_task.cancelled()
                                and pipe_task.exception() is None
                                and pipe_task.result() == 0
                            )
                            if stopped_before_input:
                                logger.info(
                                    tr("gui.stopped_before_input", channel_name=channel_name)
                                )
                            else:
                                splitter_last_code = (
                                    splitter_result.last_returncode
                                    if splitter_result is not None
                                    else None
                                )
                                if (
                                    is_enospc_returncode(ffmpeg_returncode)
                                    or is_enospc_returncode(splitter_last_code)
                                    or "no space left on device" in ffmpeg_diagnostics.lower()
                                ):
                                    enospc_code = (
                                        ffmpeg_returncode
                                        if is_enospc_returncode(ffmpeg_returncode)
                                        else (
                                            splitter_last_code
                                            if is_enospc_returncode(splitter_last_code)
                                            else ffmpeg_returncode
                                        )
                                    )
                                    logger.error(
                                        tr(
                                            "record.disk_full_error",
                                            channel_name=channel_name,
                                            path=output_dir,
                                            returncode=enospc_code,
                                        )
                                    )
                                logger.warning(
                                    tr("record.ffmpeg_failed", channel_name=channel_name)
                                )
                        if (
                            stream_returncode not in (0, None)
                            and completed_by not in {"cancelled", "ffmpeg", "shutdown"}
                        ):
                            logger.warning(
                                tr("record.streamlink_failed", channel_name=channel_name)
                            )
                        if (
                            platform_name == PLATFORM_CHZZK
                            and chzzk_auth_block_reason is not None
                            and not recording_started
                            and not shutdown_event.is_set()
                        ):
                            chzzk_auth_cooldown = (
                                live_info.get("liveId"),
                                chzzk_cookie_signature(cookies),
                                time.monotonic() + CHZZK_AUTH_COOLDOWN_SECONDS,
                            )
                            streamlink_retry_delay = None
                            consecutive_streamlink_failures = 0
                            logger.warning(
                                tr(
                                    "record.chzzk_auth_cooldown",
                                    channel_name=channel_name,
                                    reason=chzzk_auth_block_reason,
                                    minutes=CHZZK_AUTH_COOLDOWN_SECONDS // 60,
                                )
                            )
                        if recording_started:
                            logger.info(tr("record.recording_stopped", channel_name=channel_name))
                            recording_started = False

                        if is_split_active and segment_output_template:
                            segment_paths = segment_output_files(
                                output_dir, segment_output_template
                            )
                            retained_segments = []
                            for segment_path in segment_paths:
                                try:
                                    size = segment_path.stat().st_size
                                except OSError:
                                    continue
                                if size == 0:
                                    segment_path.unlink(missing_ok=True)
                                else:
                                    retained_segments.append(segment_path)

                            if not retained_segments:
                                logger.warning(
                                    tr("record.no_segments", channel_name=channel_name)
                                )
                            elif ffmpeg_returncode != 0 or (
                                splitter_result is not None and splitter_result.had_error
                            ):
                                code = (
                                    splitter_result.last_returncode
                                    if (
                                        splitter_result is not None
                                        and splitter_result.last_returncode
                                    )
                                    else ffmpeg_returncode
                                )
                                logger.warning(
                                    tr(
                                        "record.split_left_incomplete",
                                        output_dir=output_dir,
                                        returncode=code,
                                    )
                                )

                        # Atomically rename the temporary file to final output
                        elif (
                            temp_output_path
                            and final_output_path
                            and temp_output_path.exists()
                        ):
                            if temp_output_path.stat().st_size == 0:
                                temp_output_path.unlink(missing_ok=True)
                                logger.warning(
                                    tr("record.empty_file_discarded", channel_name=channel_name)
                                )
                            elif ffmpeg_returncode != 0:
                                logger.warning(
                                    tr(
                                        "record.incomplete_file_left",
                                        path=temp_output_path,
                                        returncode=ffmpeg_returncode,
                                    )
                                )
                            else:
                                destination_path = unique_path(final_output_path)
                                temp_output_path.replace(destination_path)
                                final_output_path = destination_path
                                logger.info(tr("record.saved", path=final_output_path))
                            retained_path = final_output_path if final_output_path.exists() else temp_output_path
                            if title_was_shortened and retained_path.exists() and retained_path.stat().st_size:
                                try:
                                    await asyncio.to_thread(save_original_title, retained_path, original_live_title)
                                except (OSError, UnicodeError) as error:
                                    logger.warning(tr("gui.title_save_failed", error=error))

                        # Remove progress data
                        async with channel_progress_lock:
                            channel_progress.pop(progress_key, None)

                        if stop_after_attempt:
                            break
                        if retry_with_software:
                            continuity.resume = None
                            try:
                                await asyncio.wait_for(
                                    shutdown_event.wait(), timeout=1
                                )
                                break
                            except asyncio.TimeoutError:
                                continue

                    finally:
                        try:
                            if active_attempt is not None:
                                await active_attempt.cleanup()
                        finally:
                            active_attempt = None
                            if reserved_output_path is not None:
                                with contextlib.suppress(OSError):
                                    if reserved_output_path.stat().st_size == 0:
                                        reserved_output_path.unlink()

                    if continuity.boundary and not shutdown_event.is_set():
                        if not continuity.attempt_output:
                            try:
                                await asyncio.wait_for(shutdown_event.wait(), timeout=timeout)
                                break
                            except asyncio.TimeoutError:
                                pass
                        continue
                    if chzzk_auth_cooldown is not None and not shutdown_event.is_set():
                        continue
                    if streamlink_retry_delay is not None:
                        logger.info(
                            tr(
                                "record.streamlink_reconnect",
                                channel_name=channel_name,
                                delay=streamlink_retry_delay,
                                attempt=consecutive_streamlink_failures,
                            )
                        )
                        try:
                            await asyncio.wait_for(
                                shutdown_event.wait(),
                                timeout=streamlink_retry_delay,
                            )
                            break
                        except asyncio.TimeoutError:
                            continue

                except asyncio.CancelledError:
                    logger.info(tr("record.task_cancelled", channel_name=channel_name))
                    if recording_started:
                        logger.info(tr("record.recording_stopped", channel_name=channel_name))
                        recording_started = False
                    break
                except Exception as e:
                    logger.exception(
                        tr("record.recording_error", channel_name=channel_name, error=e)
                    )
                    if recording_started:
                        logger.info(tr("record.recording_stopped", channel_name=channel_name))
                        recording_started = False
                    if active_attempt is not None:
                        await active_attempt.cleanup()
                        active_attempt = None
            else:
                logger.error(tr("record.no_stream_url", channel_name=channel_name))
                if recording_started:
                    logger.info(tr("record.recording_stopped", channel_name=channel_name))
                    recording_started = False

            # Wait for shutdown event or timeout
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                continue

    finally:
        if active_attempt is not None:
            await active_attempt.cleanup()
        if media_buffer_directory is not None:
            try:
                await asyncio.to_thread(cleanup_buffer_directory, media_buffer_directory)
            except OSError:
                logger.warning(tr('record.buffer_cleanup_failed', channel_name=channel_name))
        if recording_started and temp_output_path and temp_output_path.exists():
            logger.warning(
                tr("record.unfinished_file_left", path=temp_output_path)
            )
        # Remove progress data
        async with channel_progress_lock:
            channel_progress.pop(progress_key, None)


async def manage_recording_tasks(resolver=None):
    active_tasks: Dict[str, asyncio.Task] = {}
    cookies = await get_session_cookies()
    headers = get_public_headers()
    ffmpeg_path = await setup_paths()

    if not ffmpeg_path or not ffmpeg_path.exists():
        logger.error(tr("record.ffmpeg_executable_missing"))
        return

    request_timeout = aiohttp.ClientTimeout(total=30)
    connector = (
        aiohttp.TCPConnector(resolver=resolver) if resolver is not None else None
    )
    async with contextlib.AsyncExitStack() as stack:
        session = await stack.enter_async_context(aiohttp.ClientSession(
            timeout=request_timeout, connector=connector
        ))
        native_live = None
        if resolver is None:
            candidate = await stack.enter_async_context(NativeLiveClient())
            if candidate.available:
                native_live = candidate
                logger.info(tr("record.native_active"))
        try:
            while not shutdown_event.is_set():
                raw_config = await load_config_async()
                new_split_size_mb = normalize_split_size_mb(
                    raw_config.get("recording_split_size_mb"),
                    DEFAULT_RECORDING_SPLIT_SIZE_MB,
                )
                (
                    new_timeout,
                    new_stream_segment_threads,
                    new_channels,
                    new_delays,
                    new_hevc_settings,
                    new_av1_settings,
                    new_output_format,
                    new_recording_split_minutes,
                    new_h264_settings,
                    new_quality_settings,
                    new_record_previous_hour,
                ) = await load_settings()
                if (
                    raw_config.get("recording_split_mode") is None
                    and new_recording_split_minutes > 0
                ):
                    new_split_mode = "time"
                else:
                    new_split_mode = normalize_split_mode(
                        raw_config.get("recording_split_mode"),
                        DEFAULT_RECORDING_SPLIT_MODE,
                    )
                active_channels = 0
                stopping_tasks: List[asyncio.Task] = []

                for task_key, task in list(active_tasks.items()):
                    if task.done():
                        active_tasks.pop(task_key)
                        await asyncio.gather(task, return_exceptions=True)

                current_channel_keys = {
                    channel_key(channel_platform(channel), str(channel.get("id")))
                    for channel in new_channels
                    if channel.get("id")
                }

                # Cancel tasks for removed or deactivated channels
                for task_key in list(active_tasks.keys()):
                    if task_key not in current_channel_keys:
                        task = active_tasks.pop(task_key)
                        task.cancel()
                        stopping_tasks.append(task)
                        logger.info(
                            tr("record.cancelled_deactivated_id", channel_id=task_key)
                        )
                        # Remove progress data
                        async with channel_progress_lock:
                            channel_progress.pop(task_key, None)

                for channel in new_channels:
                    channel_id = str(channel.get("id"))
                    if not channel_id:
                        logger.warning(tr("record.channel_id_missing"))
                        continue
                    platform_name = channel_platform(channel)
                    task_key = channel_key(platform_name, channel_id)
                    if task_key not in active_tasks:
                        if channel.get("active", "on") == "on":
                            task = asyncio.create_task(
                                record_stream(
                                    channel,
                                    headers,
                                    session,
                                    new_delays.get(channel.get("identifier"), 0),
                                    new_timeout,
                                    ffmpeg_path,
                                    new_stream_segment_threads,
                                    new_hevc_settings,
                                    new_av1_settings,
                                    new_output_format,
                                    new_recording_split_minutes,
                                    new_h264_settings,
                                    new_quality_settings,
                                    new_record_previous_hour,
                                    native_live,
                                    new_split_mode,
                                    new_split_size_mb,
                                )
                            )
                            active_tasks[task_key] = task
                            active_channels += 1
                            logger.info(
                                tr("record.started_new_active_channel", channel_name=channel.get("name", tr("common.unknown")))
                            )
                    else:
                        if channel.get("active", "on") == "off":
                            task = active_tasks.pop(task_key)
                            task.cancel()
                            stopping_tasks.append(task)
                            logger.info(
                                tr("record.cancelled_deactivated_name", channel_name=channel.get("name", tr("common.unknown")))
                            )
                            # Remove progress data
                            async with channel_progress_lock:
                                channel_progress.pop(task_key, None)
                        else:
                            active_channels += 1

                if stopping_tasks:
                    await asyncio.gather(
                        *stopping_tasks, return_exceptions=True
                    )

                if active_channels == 0:
                    logger.info(tr("record.all_inactive"))

                # Wait for shutdown event or 10 seconds
                try:
                    await asyncio.wait_for(shutdown_event.wait(), timeout=10)
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            logger.info(tr("record.management_cancelled"))
            shutdown_event.set()
        finally:
            active_recording_tasks = list(active_tasks.values())
            if active_recording_tasks:
                done, pending = await asyncio.wait(
                    active_recording_tasks,
                    timeout=RECORDING_SHUTDOWN_TIMEOUT_SECONDS,
                )
                if done:
                    await asyncio.gather(*done, return_exceptions=True)
                if pending:
                    logger.warning(
                        tr("record.shutdown_wait_timeout")
                    )
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)


def handle_shutdown():
    if shutdown_event.is_set():
        return
    logger.info(tr("record.shutdown_signal"))
    shutdown_event.set()


async def display_progress(stop_event: asyncio.Event):
    layout = Layout()

    # Split the layout into upper and lower sections
    layout.split(
        Layout(name="upper", ratio=1),
        Layout(name="lower", ratio=3),
    )

    log_messages = collections.deque(maxlen=UI_LOG_HISTORY_SIZE)

    last_snapshot = None
    with Live(
        layout, console=console, screen=True, auto_refresh=False,
        vertical_overflow="crop",
    ) as live:
        while not stop_event.is_set() or not log_queue.empty():
            # Update display for channel progress
            channel_panels = []
            language = get_language_sync()
            column_labels = [
                translate(language, f"record.table_{column}")
                for column in (
                    "channel", "bitrate", "download_speed", "total_size",
                    "out_time", "start_time",
                )
            ]

            async with channel_progress_lock:
                progress_snapshot = [
                    {k: v for k, v in value.items() if k != "size_reader"}
                    for value in channel_progress.values()
                ]
                if progress_snapshot:
                    for progress_data in progress_snapshot:
                        # Create a table for each channel
                        table = Table(show_header=True, header_style="bold magenta")
                        table.add_column(column_labels[0], style="cyan", no_wrap=True)
                        for label in column_labels[1:]:
                            table.add_column(label)

                        safe_name = sanitize_terminal_text(
                            progress_data.get("channel_name", ""),
                            fallback=progress_data.get("channel_id")
                            or translate(language, "common.unknown"),
                        )
                        channel_name = Text(safe_name, no_wrap=True, overflow="ellipsis")

                        table.add_row(
                            channel_name,
                            progress_data.get("bitrate", "N/A"),
                            progress_data.get("download_speed", "N/A"),
                            progress_data.get("total_size", "N/A"),
                            progress_data.get("out_time", "N/A"),
                            progress_data.get("recording_start_time", "N/A"),
                        )

                        # Wrap each channel's table in a panel
                        panel = Panel(
                            table,
                            title=Text(safe_name, no_wrap=True, overflow="ellipsis"),
                        )
                        channel_panels.append(panel)
                else:
                    # Show a message if no channels are recording
                    channel_panels.append(
                        Panel(
                            translate(language, "record.no_active_recordings"),
                            title=translate(language, "record.progress_title"),
                        )
                    )

            # Group all channel panels together
            progress_display = Group(*channel_panels)

            layout["lower"].update(progress_display)

            # Update log messages
            for _ in range(MAX_UI_LOG_MESSAGES):
                try:
                    log_messages.extend(log_queue.get_nowait().splitlines())
                    log_queue.task_done()
                except asyncio.QueueEmpty:
                    break

            # Update the log panel
            visible_log_lines = max(1, console.size.height // 4 - 2)
            safe_logs = [
                sanitize_terminal_text(line)
                for line in list(log_messages)[-visible_log_lines:]
            ]
            log_text = Text(
                "\n".join(safe_logs),
                overflow="ellipsis",
                no_wrap=True,
            )
            layout["upper"].update(
                Panel(log_text, title=translate(language, "record.logs_title"))
            )
            snapshot = (progress_snapshot, tuple(log_messages), language, console.size)
            if snapshot != last_snapshot:
                live.refresh()
                last_snapshot = snapshot
            if not stop_event.is_set():
                await asyncio.sleep(UI_REFRESH_INTERVAL_SECONDS)
    # Alternate-screen output disappears on exit; retain the final diagnostics.
    for message in log_messages:
        console.print(Text(message))


async def main(stdin_stop: bool = False, no_tui: bool = False) -> int:
    elevate_current_process_priority()
    setup_logger(no_tui=no_tui)
    legacy_dirs = {FIXED_OUTPUT_DIR}
    raw_channels = load_config_sync().get("channels", [])
    if isinstance(raw_channels, list):
        for ch in raw_channels:
            if isinstance(ch, dict) and ch.get("output_dir"):
                legacy_dirs.add(str(ch["output_dir"]))
    removed_buffers = await asyncio.to_thread(
        cleanup_stale_buffer_dirs, BASE_DIR, legacy_dirs
    )
    if removed_buffers > 0:
        logger.info(tr("record.stale_buffers_cleaned", count=removed_buffers))
    resolver = install_internal_dns_resolver()
    if not stdin_stop:
        print(tr("record.startup_banner"))
    # Register signal handlers for graceful shutdown
    loop = asyncio.get_running_loop()
    if platform.system() != "Windows":
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, handle_shutdown)
    else:
        # On Windows, signals are not supported in the event loop.
        # We'll handle KeyboardInterrupt exception instead.
        pass

    if stdin_stop:
        import threading

        def _watch_stdin_stop() -> None:
            try:
                while sys.stdin.readline():
                    pass
            except OSError:
                pass
            finally:
                loop.call_soon_threadsafe(handle_shutdown)

        threading.Thread(target=_watch_stdin_stop, daemon=True).start()

    display_stop_event = asyncio.Event()
    display_task = (
        None if no_tui else asyncio.create_task(display_progress(display_stop_event))
    )
    exit_code = 0

    try:
        await manage_recording_tasks(resolver)
    except KeyboardInterrupt:
        logger.info(tr("record.keyboard_interrupt"))
        handle_shutdown()
        # Wait a moment to allow tasks to clean up
        await asyncio.sleep(0.1)
    except asyncio.CancelledError:
        logger.info(tr("record.main_cancelled"))
        handle_shutdown()
    except Exception as e:
        exit_code = 1
        logger.exception(tr("record.unhandled_error", error=e))
    finally:
        # Wait for display_progress to process remaining logs
        shutdown_event.set()
        logger.info(tr("record.shutdown_complete"))
        display_stop_event.set()
        if display_task is not None:
            await display_task
    return exit_code


def run():
    import argparse

    from process_lock import FileLock

    global CONFIG_FILE_PATH, LOG_FILE_PATH, console, continuity_report
    parser = argparse.ArgumentParser()
    parser.add_argument("--stdin-stop", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--config", type=Path, default=CONFIG_FILE_PATH)
    parser.add_argument("--continuity-report", type=Path, help=tr("record.continuity_report_help"))
    parser.add_argument("--no-tui", action="store_true", help="Disable Rich TUI and output plain logs")
    args = parser.parse_args()
    CONFIG_FILE_PATH = args.config.resolve()
    LOG_FILE_PATH = CONFIG_FILE_PATH.parent / "log.log"
    if platform.system() != "Windows":
        import uvloop

        uvloop.install()
    lock = FileLock(BASE_DIR / ".recorder.lock")
    try:
        lock.__enter__()
    except OSError:
        print(tr("gui.recorder_busy"), file=sys.stderr)
        return 1
    result = 1
    try:
        if args.continuity_report is not None:
            from continuity_report import ContinuityReport

            try:
                report_path = args.continuity_report.resolve()
                if report_path in {CONFIG_FILE_PATH, LOG_FILE_PATH}:
                    raise OSError(tr("record.continuity_report_collision"))
                continuity_report = ContinuityReport(report_path)
            except OSError as error:
                print(tr("record.continuity_report_failed", error=error), file=sys.stderr)
                return 1
        use_no_tui = bool(args.no_tui or get_no_tui())
        if use_no_tui:
            console = Console(emoji=False)
            result = asyncio.run(main(args.stdin_stop, no_tui=True))
        else:
            with terminal_display_mode() as vt_enabled:
                console = Console(legacy_windows=False if vt_enabled else None, emoji=False)
                result = asyncio.run(main(args.stdin_stop, no_tui=False))
    finally:
        stop_file_log_listener()
        if continuity_report is not None:
            continuity_report.finish(result == 0)
            if continuity_report.failed:
                print(tr("record.continuity_report_write_failed"), file=sys.stderr)
                result = 1
            continuity_report = None
        lock.__exit__(None, None, None)
    return result


if __name__ == "__main__":
    raise SystemExit(run())
