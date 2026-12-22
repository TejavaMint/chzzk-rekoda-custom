"""Pre-read stream probing, conditional low-res upscaling, and audio-only fallback."""

from __future__ import annotations

import asyncio
import json
import struct
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple


@dataclass(frozen=True)
class StreamProbeResult:
    known: bool
    has_video: bool
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class VideoAdaptation:
    mode: str  # "passthrough" | "upscale" | "audio_still_image"
    extra_input_args: List[str] = field(default_factory=list)
    map_args: List[str] = field(default_factory=list)
    filters: List[str] = field(default_factory=list)
    override_encoding_args: Optional[List[str]] = None
    target_width: int = 0
    target_height: int = 0


def _iter_boxes(buf: bytes, start: int = 0, end: Optional[int] = None):
    if end is None:
        end = len(buf)
    pos = start
    while pos + 8 <= end:
        size, btype = struct.unpack(">I4s", buf[pos : pos + 8])
        header_len = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack(">Q", buf[pos + 8 : pos + 16])[0]
            header_len = 16
        elif size == 0:
            size = end - pos
        if size < header_len or pos + size > end:
            break
        yield btype.decode("latin1", errors="replace"), pos + header_len, pos + size
        pos += size


def parse_fmp4_tracks(buf: bytes) -> List[dict]:
    """Parse track handler and video dimensions from a complete fMP4 moov box."""
    tracks = []
    for box_type, start, end in _iter_boxes(buf):
        if box_type != "moov":
            continue
        for t_type, ts, te in _iter_boxes(buf, start, end):
            if t_type != "trak":
                continue
            handler = None
            width = 0
            height = 0
            tkhd_w = 0
            tkhd_h = 0
            for c_type, cs, ce in _iter_boxes(buf, ts, te):
                if c_type == "tkhd" and cs < ce:
                    ver = buf[cs]
                    off = cs + (88 if ver == 1 else 76)
                    if off + 8 <= ce:
                        raw_w, raw_h = struct.unpack(">II", buf[off : off + 8])
                        tkhd_w = raw_w >> 16
                        tkhd_h = raw_h >> 16
                elif c_type == "mdia":
                    for m_type, ms, me in _iter_boxes(buf, cs, ce):
                        if m_type == "hdlr" and ms + 12 <= me:
                            handler = buf[ms + 8 : ms + 12].decode(
                                "latin1", errors="replace"
                            )
                        elif m_type == "minf":
                            for i_type, is_, ie in _iter_boxes(buf, ms, me):
                                if i_type != "stbl":
                                    continue
                                for s_type, ss, se in _iter_boxes(buf, is_, ie):
                                    if s_type == "stsd" and ss + 16 <= se:
                                        for _, es, ee in _iter_boxes(buf, ss + 8, se):
                                            if es + 28 <= ee:
                                                width, height = struct.unpack(
                                                    ">HH", buf[es + 24 : es + 28]
                                                )
                                            break
            if handler in {"vide", "soun"}:
                if handler == "vide" and (width == 0 or height == 0):
                    width, height = tkhd_w, tkhd_h
                tracks.append(
                    {
                        "handler": handler,
                        "width": width if handler == "vide" else 0,
                        "height": height if handler == "vide" else 0,
                    }
                )
        if tracks:
            return tracks
    return tracks


def _probe_result_from_fmp4(tracks: List[dict]) -> Optional[StreamProbeResult]:
    if not tracks:
        return None
    video_tracks = [track for track in tracks if track["handler"] == "vide"]
    if video_tracks:
        best = max(video_tracks, key=lambda t: (t["width"] * t["height"], t["width"]))
        return StreamProbeResult(
            known=True,
            has_video=True,
            width=int(best["width"]),
            height=int(best["height"]),
        )
    if any(track["handler"] == "soun" for track in tracks):
        return StreamProbeResult(known=True, has_video=False, width=0, height=0)
    return None


def probe_with_ffprobe(
    ffprobe_path: Optional[Path], sample: bytes
) -> Optional[StreamProbeResult]:
    """Probe an MPEG-TS or fMP4 initial byte sample with ffprobe."""
    if ffprobe_path is None or not sample:
        return None
    try:
        completed = subprocess.run(
            [
                str(ffprobe_path),
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,width,height",
                "-of",
                "json",
                "pipe:0",
            ],
            input=sample,
            capture_output=True,
            timeout=10,
            check=False,
        )
        if completed.returncode != 0 or not completed.stdout:
            return None
        payload = json.loads(completed.stdout.decode("utf-8", errors="replace"))
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
        return None

    streams = payload.get("streams")
    if not isinstance(streams, list) or not streams:
        return None

    video_streams = [
        item for item in streams if isinstance(item, dict) and item.get("codec_type") == "video"
    ]
    if video_streams:
        for stream in video_streams:
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
            if width > 0 and height > 0:
                return StreamProbeResult(
                    known=True, has_video=True, width=width, height=height
                )
        return StreamProbeResult(known=True, has_video=True, width=0, height=0)

    if any(
        isinstance(item, dict) and item.get("codec_type") == "audio"
        for item in streams
    ):
        return StreamProbeResult(known=True, has_video=False, width=0, height=0)
    return None


async def prefetch_and_probe(
    reader: asyncio.StreamReader,
    ffprobe_path: Optional[Path] = None,
    *,
    max_bytes: int = 512 * 1024,
    timeout: float = 8.0,
) -> Tuple[bytes, StreamProbeResult]:
    """Read initial stream bytes without loss and detect video resolution/presence."""
    buf = bytearray()
    deadline = time.monotonic() + timeout
    ts_probed_at = 0

    while len(buf) < max_bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            chunk = await asyncio.wait_for(
                reader.read(64 * 1024), timeout=min(remaining, 2.0)
            )
        except asyncio.TimeoutError:
            if buf:
                break
            continue
        if not chunk:
            break
        buf.extend(chunk)

        fmp4_result = _probe_result_from_fmp4(parse_fmp4_tracks(bytes(buf)))
        if fmp4_result is not None:
            return bytes(buf), fmp4_result

        if (
            ffprobe_path is not None
            and len(buf) >= 256 * 1024
            and len(buf) - ts_probed_at >= 192 * 1024
        ):
            ts_probed_at = len(buf)
            ffprobe_result = await asyncio.to_thread(
                probe_with_ffprobe, ffprobe_path, bytes(buf)
            )
            if ffprobe_result is not None and (
                not ffprobe_result.has_video
                or (ffprobe_result.width > 0 and ffprobe_result.height > 0)
            ):
                return bytes(buf), ffprobe_result

    raw = bytes(buf)
    if not raw:
        return raw, StreamProbeResult(known=False, has_video=True, width=0, height=0)

    fmp4_result = _probe_result_from_fmp4(parse_fmp4_tracks(raw))
    if fmp4_result is not None:
        return raw, fmp4_result

    if ffprobe_path is not None:
        ffprobe_result = await asyncio.to_thread(probe_with_ffprobe, ffprobe_path, raw)
        if ffprobe_result is not None:
            return raw, ffprobe_result

    return raw, StreamProbeResult(known=False, has_video=True, width=0, height=0)


def _even_ceil_scale(dim: int, factor: float, minimum: int) -> int:
    scaled = int(round(dim * factor / 2.0)) * 2
    return max(minimum, scaled)


def decide_video_adaptation(
    probe: StreamProbeResult,
    recording_format: str,
    explicit_video_encoding: bool,
) -> VideoAdaptation:
    """Choose passthrough, aspect-preserving 360p/360x640 upscale, or still-image fallback."""
    if not probe.known:
        return VideoAdaptation(mode="passthrough")

    if not probe.has_video:
        if recording_format == "webm":
            encoding = [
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
                "-pix_fmt",
                "yuv420p",
                "-g",
                "5",
                "-threads",
                "1",
                "-c:a",
                "libopus",
                "-b:a",
                "128k",
            ]
        else:
            encoding = [
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "stillimage",
                "-crf",
                "30",
                "-pix_fmt",
                "yuv420p",
                "-g",
                "5",
                "-threads",
                "1",
                "-c:a",
                "copy",
            ]
        return VideoAdaptation(
            mode="audio_still_image",
            extra_input_args=["-re", "-f", "lavfi", "-i", "color=c=black:s=640x360:r=1"],
            map_args=["-map", "1:v:0", "-map", "0:a:0", "-shortest"],
            override_encoding_args=encoding,
            target_width=640,
            target_height=360,
        )

    w, h = probe.width, probe.height
    if w <= 0 or h <= 0:
        return VideoAdaptation(mode="passthrough")

    if h > w:
        min_w, min_h = 360, 640
    else:
        min_w, min_h = 640, 360

    if w >= min_w and h >= min_h:
        return VideoAdaptation(mode="passthrough")

    factor = max(min_w / w, min_h / h)
    target_w = _even_ceil_scale(w, factor, min_w)
    target_h = _even_ceil_scale(h, factor, min_h)
    filters = [f"scale={target_w}:{target_h}:flags=bilinear", "setsar=1"]

    override_encoding = None
    if not explicit_video_encoding and recording_format != "webm":
        override_encoding = [
            "-fps_mode:v",
            "vfr",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "25",
            "-maxrate",
            "1500k",
            "-bufsize",
            "3000k",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "2",
            "-c:a",
            "copy",
        ]

    return VideoAdaptation(
        mode="upscale",
        filters=filters,
        override_encoding_args=override_encoding,
        target_width=target_w,
        target_height=target_h,
    )
