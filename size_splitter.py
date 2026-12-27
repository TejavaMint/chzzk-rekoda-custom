"""2-stage Matroska EBML Cluster splitter with strict decimal Hard Cap and .part support."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, List, Optional, Tuple


async def create_isolated_subprocess_exec(*cmd: str, **kwargs) -> asyncio.subprocess.Process:
    """Create a subprocess isolated into its own session/process group."""
    if os.name == "nt":
        creationflags = (
            int(kwargs.pop("creationflags", 0))
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "ABOVE_NORMAL_PRIORITY_CLASS", 0x00008000)
        )
        return await asyncio.create_subprocess_exec(
            *cmd, creationflags=creationflags, **kwargs
        )
    kwargs.setdefault("start_new_session", True)
    return await asyncio.create_subprocess_exec(*cmd, **kwargs)


async def terminate_process(
    process: asyncio.subprocess.Process, label: str = "process", timeout: float = 10.0
) -> None:
    """Gracefully terminate a subprocess, falling back to kill on timeout."""
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        with contextlib.suppress(Exception):
            await process.wait()

EBML_HEADER_ID = b"\x1a\x45\xdf\xa3"
SEGMENT_ID = b"\x18\x53\x80\x67"
INFO_ID = b"\x15\x49\xa9\x66"
CLUSTER_ID = b"\x1f\x43\xb6\x75"
UNKNOWN_SEGMENT_HEADER = b"\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff"

CONTAINER_OVERHEAD_FACTOR = {
    "ts": 1.10,
    "mkv": 1.01,
    "webm": 1.01,
}


def safety_margin_bytes(split_size_bytes: int) -> int:
    """Return conservative trailer/muxer headroom for strict decimal Hard Cap."""
    if split_size_bytes <= 0:
        return 0
    if split_size_bytes >= 320_000_000:
        return 16_000_000
    return min(16_000_000, max(64_000, int(split_size_bytes * 0.08)))


def should_rotate_for_size(
    *,
    disk_bytes: int,
    sent_cluster_bytes: int,
    next_cluster_bytes: int,
    recording_format: str,
    split_size_bytes: int,
    clusters_written: int,
) -> bool:
    """Decide BEFORE writing next_cluster whether adding it could exceed split_size_bytes."""
    if split_size_bytes <= 0 or clusters_written < 1:
        return False
    factor = CONTAINER_OVERHEAD_FACTOR.get(recording_format, 1.05)
    margin = safety_margin_bytes(split_size_bytes)
    effective_written = max(disk_bytes, int(sent_cluster_bytes * factor))
    projected = effective_written + int(next_cluster_bytes * factor) + margin
    return projected > split_size_bytes


def _vint_length(first_byte: int, max_len: int) -> int:
    if first_byte == 0:
        raise ValueError("Invalid EBML VINT leading zero byte")
    length = 1
    mask = 0x80
    while not (first_byte & mask):
        mask >>= 1
        length += 1
        if length > max_len:
            raise ValueError("EBML VINT length out of range")
    return length


def parse_vint_id_from_bytes(buf: bytes, offset: int = 0) -> Tuple[bytes, int]:
    first = buf[offset]
    length = _vint_length(first, 4)
    return buf[offset : offset + length], offset + length


def parse_vint_size_from_bytes(
    buf: bytes, offset: int = 0
) -> Tuple[Optional[int], bytes, int]:
    first = buf[offset]
    length = _vint_length(first, 8)
    raw = buf[offset : offset + length]
    value = int.from_bytes(raw, "big") & ((1 << (7 * length)) - 1)
    unknown_marker = (1 << (7 * length)) - 1
    return (None if value == unknown_marker else value), raw, offset + length


async def _read_exact_or_eof(
    reader: asyncio.StreamReader, size: int
) -> Optional[bytes]:
    if size == 0:
        return b""
    try:
        return await reader.readexactly(size)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        return None


async def read_ebml_element_header(
    reader: asyncio.StreamReader,
) -> Optional[Tuple[bytes, Optional[int], bytes]]:
    """Read (element_id, payload_size_or_None, raw_header_bytes) or None on EOF."""
    first_id_bytes = await _read_exact_or_eof(reader, 1)
    if first_id_bytes is None:
        return None
    id_len = _vint_length(first_id_bytes[0], 4)
    rest_id = await _read_exact_or_eof(reader, id_len - 1)
    if rest_id is None:
        return None
    element_id = first_id_bytes + rest_id

    first_size_bytes = await _read_exact_or_eof(reader, 1)
    if first_size_bytes is None:
        return None
    size_len = _vint_length(first_size_bytes[0], 8)
    rest_size = await _read_exact_or_eof(reader, size_len - 1)
    if rest_size is None:
        return None
    raw_size = first_size_bytes + rest_size
    value = int.from_bytes(raw_size, "big") & ((1 << (7 * size_len)) - 1)
    unknown_marker = (1 << (7 * size_len)) - 1
    payload_size = None if value == unknown_marker else value
    return element_id, payload_size, element_id + raw_size


def extract_info_timecode_scale(info_payload: bytes) -> int:
    """Read Matroska Info TimecodeScale (ns per tick, default 1,000,000)."""
    pos = 0
    end = len(info_payload)
    while pos < end:
        try:
            elem_id, pos = parse_vint_id_from_bytes(info_payload, pos)
            size, _, pos = parse_vint_size_from_bytes(info_payload, pos)
        except (IndexError, ValueError):
            break
        if size is None or pos + size > end:
            break
        if elem_id == b"\x2a\xd7\xb1" and 1 <= size <= 8:
            return int.from_bytes(info_payload[pos : pos + size], "big") or 1_000_000
        pos += size
    return 1_000_000


def extract_cluster_timecode_ms(
    cluster_payload: bytes, timecode_scale_ns: int = 1_000_000
) -> Optional[int]:
    """Read Cluster Timestamp (0xE7) in milliseconds."""
    pos = 0
    end = min(len(cluster_payload), 256)
    while pos < end:
        try:
            elem_id, pos = parse_vint_id_from_bytes(cluster_payload, pos)
            size, _, pos = parse_vint_size_from_bytes(cluster_payload, pos)
        except (IndexError, ValueError):
            break
        if size is None or pos + size > len(cluster_payload):
            break
        if elem_id == b"\xe7" and 1 <= size <= 8:
            ticks = int.from_bytes(cluster_payload[pos : pos + size], "big")
            return (ticks * timecode_scale_ns) // 1_000_000
        pos += size
    return None


def build_remuxer_command(
    ffmpeg_path: Path,
    recording_format: str,
    part_output_path: Path,
    *,
    is_hevc: bool = False,
) -> List[str]:
    """Build lightweight -c copy FFmpeg #2 command for container muxing."""
    cmd = [
        str(ffmpeg_path),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-f",
        "matroska",
        "-i",
        "pipe:0",
        "-y",
        "-c",
        "copy",
    ]
    if recording_format in {"ts", "mkv"}:
        cmd.append("-copy_unknown")

    if recording_format == "ts":
        if is_hevc:
            cmd.extend(["-bsf:v", "hevc_mp4toannexb"])
        cmd.extend(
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
                str(part_output_path),
            ]
        )
    elif recording_format == "mkv":
        cmd.extend(["-avoid_negative_ts", "make_zero", "-f", "matroska", str(part_output_path)])
    elif recording_format == "webm":
        cmd.extend(["-avoid_negative_ts", "make_zero", "-f", "webm", str(part_output_path)])
    else:
        raise ValueError(f"Unsupported recording format: {recording_format}")
    return cmd


@dataclass
class SplitterResult:
    saved_segments: List[Path] = field(default_factory=list)
    incomplete_segments: List[Path] = field(default_factory=list)
    last_returncode: int = 0
    had_error: bool = False


def _segment_path_from_template(template_name: str, index: int) -> str:
    prefix, _, suffix = template_name.rpartition("%03d")
    return f"{prefix}{index:03d}{suffix}"


class MatroskaSegmentSplitter:
    """Split a live Matroska stream across Cluster boundaries into .part -> final files."""

    def __init__(
        self,
        *,
        ffmpeg_path: Path,
        recording_format: str,
        output_dir: Path,
        segment_template: str,
        split_size_bytes: int = 0,
        split_seconds: int = 0,
        is_hevc: bool = False,
        finalize_timeout: float = 60.0,
        on_segment_saved: Optional[Callable[[Path], Awaitable[None]]] = None,
        on_segment_incomplete: Optional[Callable[[Path, int], Awaitable[None]]] = None,
        on_segment_empty: Optional[Callable[[Path], Awaitable[None]]] = None,
    ) -> None:
        self.ffmpeg_path = ffmpeg_path
        self.recording_format = recording_format
        self.output_dir = output_dir
        self.segment_template = segment_template
        self.split_size_bytes = max(0, int(split_size_bytes))
        self.split_seconds = max(0, int(split_seconds))
        self.is_hevc = is_hevc
        self.finalize_timeout = finalize_timeout
        self.on_segment_saved = on_segment_saved
        self.on_segment_incomplete = on_segment_incomplete
        self.on_segment_empty = on_segment_empty

        self._init_header = bytearray()
        self._timecode_scale_ns = 1_000_000
        self._segment_index = 0
        self._current_proc: Optional[asyncio.subprocess.Process] = None
        self._current_stderr_task: Optional[asyncio.Task] = None
        self._current_part_path: Optional[Path] = None
        self._current_final_path: Optional[Path] = None
        self._clusters_written = 0
        self._sent_cluster_bytes = 0
        self._segment_start_ms: Optional[int] = None

        self._finalizer_tasks: List[asyncio.Task] = []
        self._completed_disk_bytes: int = 0
        self._closing_part_paths: set[Path] = set()
        self._result = SplitterResult()
        self._closed = False

    def _next_paths(self) -> Tuple[Path, Path]:
        while True:
            self._segment_index += 1
            final_name = _segment_path_from_template(
                self.segment_template, self._segment_index
            )
            final_path = self.output_dir / final_name
            part_path = self.output_dir / f"{final_name}.part"
            if final_path.exists():
                continue
            if self._segment_index > 1 and part_path.exists():
                continue
            return part_path, final_path

    async def _drain_stderr(
        self, stderr: Optional[asyncio.StreamReader], sink: collections.deque
    ) -> None:
        if stderr is None:
            return
        while True:
            line = await stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if text:
                sink.append(text[:500])

    async def _open_next_segment(self) -> None:
        part_path, final_path = self._next_paths()
        cmd = build_remuxer_command(
            self.ffmpeg_path,
            self.recording_format,
            part_path,
            is_hevc=self.is_hevc,
        )
        proc = await create_isolated_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        if proc.stdin is None:
            raise RuntimeError("remuxer ffmpeg stdin pipe was not created")

        stderr_lines: collections.deque = collections.deque(maxlen=40)
        stderr_task = asyncio.create_task(self._drain_stderr(proc.stderr, stderr_lines))

        proc.stdin.write(bytes(self._init_header))
        await proc.stdin.drain()

        self._current_proc = proc
        self._current_stderr_task = stderr_task
        self._current_part_path = part_path
        self._current_final_path = final_path
        self._clusters_written = 0
        self._sent_cluster_bytes = 0
        self._segment_start_ms = None

    async def _finalize_segment(
        self,
        proc: asyncio.subprocess.Process,
        stderr_task: Optional[asyncio.Task],
        part_path: Path,
        final_path: Path,
    ) -> None:
        try:
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
                with contextlib.suppress(Exception):
                    await proc.stdin.wait_closed()
            try:
                await asyncio.wait_for(proc.wait(), timeout=self.finalize_timeout)
            except asyncio.TimeoutError:
                await terminate_process(proc, f"remuxer [{part_path.name}]")
                with contextlib.suppress(Exception):
                    await proc.wait()
            if stderr_task is not None:
                with contextlib.suppress(Exception):
                    await stderr_task

            returncode = proc.returncode if proc.returncode is not None else 1
            if returncode != 0:
                self._result.last_returncode = returncode
                self._result.had_error = True

            if not part_path.exists():
                return

            size = part_path.stat().st_size
            if size == 0:
                part_path.unlink(missing_ok=True)
                if self.on_segment_empty is not None:
                    await self.on_segment_empty(part_path)
                return

            self._completed_disk_bytes += size
            if returncode == 0:
                destination = final_path
                if destination.exists():
                    for suffix_idx in range(1, 1000):
                        candidate = final_path.with_name(
                            f"{final_path.stem}_{suffix_idx}{final_path.suffix}"
                        )
                        if not candidate.exists():
                            destination = candidate
                            break
                part_path.replace(destination)
                self._result.saved_segments.append(destination)
                if self.on_segment_saved is not None:
                    await self.on_segment_saved(destination)
            else:
                self._result.incomplete_segments.append(part_path)
                if self.on_segment_incomplete is not None:
                    await self.on_segment_incomplete(part_path, returncode)
        except Exception:
            self._result.had_error = True
        finally:
            self._closing_part_paths.discard(part_path)

    def _close_current_segment_async(self) -> None:
        if self._current_proc is None:
            return
        proc = self._current_proc
        stderr_task = self._current_stderr_task
        part_path = self._current_part_path
        final_path = self._current_final_path
        self._current_proc = None
        self._current_stderr_task = None
        self._current_part_path = None
        self._current_final_path = None
        if proc.stdin is not None and not proc.stdin.is_closing():
            proc.stdin.close()
        if part_path is not None and final_path is not None:
            self._closing_part_paths.add(part_path)
            task = asyncio.create_task(
                self._finalize_segment(proc, stderr_task, part_path, final_path)
            )
            self._finalizer_tasks.append(task)

    def _current_disk_bytes(self) -> int:
        if self._current_part_path is None:
            return 0
        try:
            return self._current_part_path.stat().st_size
        except OSError:
            return 0

    def current_total_disk_bytes(self) -> int:
        total = self._completed_disk_bytes + self._current_disk_bytes()
        for path in list(self._closing_part_paths):
            with contextlib.suppress(OSError):
                total += path.stat().st_size
        return total

    def _should_rotate(
        self, next_cluster_bytes: int, next_cluster_ms: Optional[int]
    ) -> bool:
        if self._clusters_written < 1:
            return False
        if self.split_size_bytes > 0 and should_rotate_for_size(
            disk_bytes=self._current_disk_bytes(),
            sent_cluster_bytes=self._sent_cluster_bytes,
            next_cluster_bytes=next_cluster_bytes,
            recording_format=self.recording_format,
            split_size_bytes=self.split_size_bytes,
            clusters_written=self._clusters_written,
        ):
            return True
        if (
            self.split_seconds > 0
            and self._segment_start_ms is not None
            and next_cluster_ms is not None
            and (next_cluster_ms - self._segment_start_ms) >= self.split_seconds * 1000
        ):
            return True
        return False

    async def run(self, reader: asyncio.StreamReader) -> SplitterResult:
        """Consume Matroska EBML stream from FFmpeg #1 and manage segmented remuxers."""
        try:
            # 1. Read EBML Header
            ebml_hdr = await read_ebml_element_header(reader)
            if ebml_hdr is None:
                return self._result
            elem_id, payload_size, raw_hdr = ebml_hdr
            if elem_id != EBML_HEADER_ID or payload_size is None:
                raise ValueError("Expected Matroska EBML header from stage-1 muxer")
            ebml_payload = await _read_exact_or_eof(reader, payload_size)
            if ebml_payload is None:
                return self._result
            self._init_header.extend(raw_hdr)
            self._init_header.extend(ebml_payload)

            # 2. Read Segment Header
            seg_hdr = await read_ebml_element_header(reader)
            if seg_hdr is None:
                return self._result
            seg_id, _, _ = seg_hdr
            if seg_id != SEGMENT_ID:
                raise ValueError("Expected Matroska Segment element from stage-1 muxer")
            self._init_header.extend(UNKNOWN_SEGMENT_HEADER)

            # 3. Read pre-Cluster header children (SeekHead, Info, Tracks, etc.) + Clusters
            while True:
                elem_hdr = await read_ebml_element_header(reader)
                if elem_hdr is None:
                    break
                cid, csize, craw_hdr = elem_hdr

                if cid != CLUSTER_ID:
                    if csize is None:
                        break
                    cpayload = await _read_exact_or_eof(reader, csize)
                    if cpayload is None:
                        break
                    if self._current_proc is None and self._segment_index == 0:
                        if cid == INFO_ID:
                            self._timecode_scale_ns = extract_info_timecode_scale(
                                cpayload
                            )
                        self._init_header.extend(craw_hdr)
                        self._init_header.extend(cpayload)
                    # Trailing elements (e.g. Cues/Tags at EOF) are safely skipped
                    # because each remuxer generates its own trailer on stdin EOF.
                    continue

                # Cluster element
                if csize is None:
                    # Unexpected unknown-size cluster: stream directly until EOF.
                    if self._current_proc is None:
                        await self._open_next_segment()
                    assert self._current_proc is not None and self._current_proc.stdin is not None
                    self._current_proc.stdin.write(craw_hdr)
                    await self._current_proc.stdin.drain()
                    self._clusters_written += 1
                    while True:
                        chunk = await reader.read(64 * 1024)
                        if not chunk:
                            break
                        self._current_proc.stdin.write(chunk)
                        self._sent_cluster_bytes += len(chunk)
                        await self._current_proc.stdin.drain()
                    break

                cluster_payload = await _read_exact_or_eof(reader, csize)
                if cluster_payload is None:
                    break
                cluster_total_bytes = len(craw_hdr) + len(cluster_payload)
                cluster_ms = extract_cluster_timecode_ms(
                    cluster_payload, self._timecode_scale_ns
                )

                if self._current_proc is None:
                    await self._open_next_segment()
                elif self._should_rotate(cluster_total_bytes, cluster_ms):
                    self._close_current_segment_async()
                    await self._open_next_segment()

                if self._segment_start_ms is None and cluster_ms is not None:
                    self._segment_start_ms = cluster_ms

                assert self._current_proc is not None and self._current_proc.stdin is not None
                try:
                    self._current_proc.stdin.write(craw_hdr)
                    self._current_proc.stdin.write(cluster_payload)
                    await self._current_proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    self._result.had_error = True
                    break
                self._sent_cluster_bytes += cluster_total_bytes
                self._clusters_written += 1
        finally:
            await self.close_and_wait()
        return self._result

    async def close_and_wait(self) -> SplitterResult:
        if not self._closed:
            self._closed = True
            self._close_current_segment_async()
        if self._finalizer_tasks:
            await asyncio.gather(*self._finalizer_tasks, return_exceptions=True)
            self._finalizer_tasks.clear()
        return self._result

    async def terminate(self) -> None:
        if self._current_proc is not None and self._current_proc.returncode is None:
            await terminate_process(self._current_proc, "remuxer")
        await self.close_and_wait()
