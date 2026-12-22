"""Tests for Matroska EBML Cluster splitting, decimal Hard Cap, and .part lifecycle."""

import asyncio
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import size_splitter


def _encode_vint_size(value: int) -> bytes:
    for width in range(1, 9):
        limit = (1 << (7 * width)) - 1
        if value < limit:
            encoded = value | (1 << (7 * width))
            return encoded.to_bytes(width, "big")
    raise ValueError("Size too large")


def _ebml_element(elem_id: bytes, payload: bytes) -> bytes:
    return elem_id + _encode_vint_size(len(payload)) + payload


def _make_cluster(timecode_ticks: int, data_size: int = 200) -> bytes:
    tc_bytes = timecode_ticks.to_bytes(max(1, (timecode_ticks.bit_length() + 7) // 8), "big")
    tc_elem = _ebml_element(b"\xe7", tc_bytes)
    block_elem = _ebml_element(b"\xa3", b"\x00" * data_size)
    return _ebml_element(size_splitter.CLUSTER_ID, tc_elem + block_elem)


class SizeSplitterUnitTests(unittest.TestCase):
    def test_should_rotate_for_size_enforces_strict_decimal_hard_cap(self):
        limit = 10_000_000_000  # Exact decimal 10 GB
        margin = size_splitter.safety_margin_bytes(limit)
        self.assertEqual(margin, 16_000_000)

        # Well under 10 GB -> do not rotate
        self.assertFalse(
            size_splitter.should_rotate_for_size(
                disk_bytes=5_000_000_000,
                sent_cluster_bytes=4_500_000_000,
                next_cluster_bytes=4_000_000,
                recording_format="ts",
                split_size_bytes=limit,
                clusters_written=10,
            )
        )
        # Adding next cluster + TS 1.10x + 16 MB margin would exceed 10 GB -> rotate BEFORE write
        self.assertTrue(
            size_splitter.should_rotate_for_size(
                disk_bytes=9_985_000_000,
                sent_cluster_bytes=9_000_000_000,
                next_cluster_bytes=3_000_000,
                recording_format="ts",
                split_size_bytes=limit,
                clusters_written=10,
            )
        )
        # First cluster must always be written (even if small cap) to avoid infinite empty segments
        self.assertFalse(
            size_splitter.should_rotate_for_size(
                disk_bytes=0,
                sent_cluster_bytes=0,
                next_cluster_bytes=limit + 1000,
                recording_format="mkv",
                split_size_bytes=limit,
                clusters_written=0,
            )
        )

    def test_extract_info_timecode_scale_and_cluster_timestamp(self):
        info = _ebml_element(b"\x2a\xd7\xb1", (500_000).to_bytes(3, "big"))
        scale = size_splitter.extract_info_timecode_scale(info)
        self.assertEqual(scale, 500_000)
        cluster_payload = _ebml_element(b"\xe7", (4000).to_bytes(2, "big")) + b"\x00" * 16
        ms = size_splitter.extract_cluster_timecode_ms(cluster_payload, scale)
        self.assertEqual(ms, 2000)

    def test_build_remuxer_command_separates_container_flags(self):
        ts_cmd = size_splitter.build_remuxer_command(
            Path("ffmpeg"), "ts", Path("out_001.ts.part"), is_hevc=True
        )
        self.assertIn("hevc_mp4toannexb", ts_cmd)
        self.assertIn("mpegts", ts_cmd)
        self.assertIn("resend_headers", ts_cmd)
        self.assertTrue(ts_cmd[-1].endswith("out_001.ts.part"))

        mkv_cmd = size_splitter.build_remuxer_command(
            Path("ffmpeg"), "mkv", Path("out_001.mkv.part"), is_hevc=True
        )
        self.assertNotIn("hevc_mp4toannexb", mkv_cmd)
        self.assertIn("matroska", mkv_cmd)


def _build_fake_spawn(returncode: int = 0, seen_names: list | None = None):
    async def _spawn(*cmd, **_kwargs):
        part_path = Path(cmd[-1])
        if seen_names is not None:
            seen_names.append(part_path.name)
        buf = bytearray()

        class FakeStdin:
            def __init__(self):
                self._closing = False

            def write(self, data):
                buf.extend(data)

            async def drain(self):
                part_path.write_bytes(bytes(buf))

            def is_closing(self):
                return self._closing

            def close(self):
                self._closing = True
                part_path.write_bytes(bytes(buf))

            async def wait_closed(self):
                pass

        stderr = asyncio.StreamReader()
        stderr.feed_eof()
        proc = Mock()
        proc.stdin = FakeStdin()
        proc.stderr = stderr
        proc.returncode = returncode
        proc.wait = AsyncMock(return_value=returncode)
        return proc

    return _spawn


class SizeSplitterAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_splitter_rotates_on_size_and_renames_part_files(self):
        ebml = _ebml_element(size_splitter.EBML_HEADER_ID, b"\x42\x86\x81\x01")
        info = _ebml_element(size_splitter.INFO_ID, _ebml_element(b"\x2a\xd7\xb1", (1_000_000).to_bytes(3, "big")))
        clusters = [_make_cluster(i * 2000, data_size=400_000) for i in range(4)]
        stream_bytes = ebml + size_splitter.UNKNOWN_SEGMENT_HEADER + info + b"".join(clusters)

        reader = asyncio.StreamReader()
        reader.feed_data(stream_bytes)
        reader.feed_eof()

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            template = "[2026-12-14 12_00_00] [Chzzk] Tester_%03d.ts"
            (out_dir / "[2026-12-14 12_00_00] [Chzzk] Tester_001.ts.part").write_bytes(b"")

            seen_part_names = []
            saved = []
            with patch.object(
                size_splitter,
                "create_isolated_subprocess_exec",
                side_effect=_build_fake_spawn(0, seen_part_names),
            ):
                splitter = size_splitter.MatroskaSegmentSplitter(
                    ffmpeg_path=Path("ffmpeg"),
                    recording_format="ts",
                    output_dir=out_dir,
                    segment_template=template,
                    split_size_bytes=700_000,
                    on_segment_saved=AsyncMock(side_effect=lambda p: saved.append(p)),
                )
                result = await splitter.run(reader)

            self.assertGreaterEqual(len(seen_part_names), 2)
            self.assertTrue(all(name.endswith(".ts.part") for name in seen_part_names))
            self.assertEqual(len(result.saved_segments), len(seen_part_names))
            self.assertFalse(result.had_error)
            for final_path in result.saved_segments:
                self.assertTrue(final_path.exists())
                self.assertFalse(final_path.name.endswith(".part"))
                self.assertFalse((out_dir / f"{final_path.name}.part").exists())
            total_bytes = sum(seg.stat().st_size for seg in result.saved_segments)
            self.assertGreater(total_bytes, 0)
            self.assertEqual(splitter.current_total_disk_bytes(), total_bytes)

    async def test_splitter_rotates_on_time_interval_with_part_files(self):
        ebml = _ebml_element(size_splitter.EBML_HEADER_ID, b"\x42\x86\x81\x01")
        info = _ebml_element(size_splitter.INFO_ID, _ebml_element(b"\x2a\xd7\xb1", (1_000_000).to_bytes(3, "big")))
        clusters = [_make_cluster(tick, data_size=2048) for tick in (0, 2000, 4000, 6000)]
        stream_bytes = ebml + size_splitter.UNKNOWN_SEGMENT_HEADER + info + b"".join(clusters)

        reader = asyncio.StreamReader()
        reader.feed_data(stream_bytes)
        reader.feed_eof()

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            template = "[2026-12-14 12_00_00] [Twitcast] Live_%03d.ts"
            seen_part_names = []
            with patch.object(
                size_splitter,
                "create_isolated_subprocess_exec",
                side_effect=_build_fake_spawn(0, seen_part_names),
            ):
                splitter = size_splitter.MatroskaSegmentSplitter(
                    ffmpeg_path=Path("ffmpeg"),
                    recording_format="ts",
                    output_dir=out_dir,
                    segment_template=template,
                    split_seconds=4,
                )
                result = await splitter.run(reader)

            self.assertGreaterEqual(len(seen_part_names), 2)
            self.assertTrue(all(name.endswith(".ts.part") for name in seen_part_names))
            self.assertEqual(len(result.saved_segments), len(seen_part_names))
            self.assertFalse(result.had_error)
            for final_path in result.saved_segments:
                self.assertTrue(final_path.exists())
                self.assertFalse(final_path.name.endswith(".part"))
                self.assertFalse((out_dir / f"{final_path.name}.part").exists())
            total_bytes = sum(seg.stat().st_size for seg in result.saved_segments)
            self.assertGreater(total_bytes, 0)
            self.assertEqual(splitter.current_total_disk_bytes(), total_bytes)

    async def test_splitter_keeps_part_extension_on_remuxer_error(self):
        ebml = _ebml_element(size_splitter.EBML_HEADER_ID, b"\x42\x86\x81\x01")
        cluster = _make_cluster(0, data_size=1024)
        reader = asyncio.StreamReader()
        reader.feed_data(ebml + size_splitter.UNKNOWN_SEGMENT_HEADER + cluster)
        reader.feed_eof()

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            template = "[2026-12-14 12_00_00] [Twitcast] Radio_%03d.mkv"

            async def failing_spawn(*cmd, **_kwargs):
                part_path = Path(cmd[-1])
                buf = bytearray()

                class FakeStdin:
                    def __init__(self):
                        self._closing = False

                    def write(self, data):
                        buf.extend(data)

                    async def drain(self):
                        part_path.write_bytes(bytes(buf))

                    def is_closing(self):
                        return self._closing

                    def close(self):
                        self._closing = True
                        part_path.write_bytes(bytes(buf))

                    async def wait_closed(self):
                        pass

                stderr = asyncio.StreamReader()
                stderr.feed_eof()
                proc = Mock()
                proc.stdin = FakeStdin()
                proc.stderr = stderr
                proc.returncode = 1
                proc.wait = AsyncMock(return_value=1)
                return proc

            with patch.object(size_splitter, "create_isolated_subprocess_exec", side_effect=failing_spawn):
                splitter = size_splitter.MatroskaSegmentSplitter(
                    ffmpeg_path=Path("ffmpeg"),
                    recording_format="mkv",
                    output_dir=out_dir,
                    segment_template=template,
                    split_size_bytes=10_000_000,
                )
                result = await splitter.run(reader)

            self.assertTrue(result.had_error)
            self.assertEqual(len(result.saved_segments), 0)
            self.assertEqual(len(result.incomplete_segments), 1)
            self.assertTrue(result.incomplete_segments[0].name.endswith(".mkv.part"))
            self.assertTrue(result.incomplete_segments[0].exists())

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required"
    )
    async def test_real_ffmpeg_2stage_split_enforces_hard_cap_and_playability(self):
        ffmpeg = Path(shutil.which("ffmpeg"))
        for fmt in ("ts", "mkv"):
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as tmp:
                out_dir = Path(tmp)
                source_mkv = out_dir / "stage1.mkv"
                subprocess.run(
                    [
                        str(ffmpeg),
                        "-v",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        "testsrc2=size=640x360:rate=30",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=sample_rate=48000",
                        "-t",
                        "6",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "ultrafast",
                        "-g",
                        "30",
                        "-c:a",
                        "aac",
                        "-f",
                        "matroska",
                        "-y",
                        str(source_mkv),
                    ],
                    check=True,
                    timeout=30,
                )
                raw = source_mkv.read_bytes()
                limit = max(250_000, len(raw) // 2)
                reader = asyncio.StreamReader()
                reader.feed_data(raw)
                reader.feed_eof()

                template = f"[2026-12-14 12_00_00] [Chzzk] Synth_%03d.{fmt}"
                splitter = size_splitter.MatroskaSegmentSplitter(
                    ffmpeg_path=ffmpeg,
                    recording_format=fmt,
                    output_dir=out_dir,
                    segment_template=template,
                    split_size_bytes=limit,
                )
                result = await splitter.run(reader)
                self.assertFalse(result.had_error)
                self.assertGreaterEqual(len(result.saved_segments), 2)
                for seg in result.saved_segments:
                    self.assertLessEqual(seg.stat().st_size, limit)
                    probe = json.loads(
                        subprocess.check_output(
                            [
                                "ffprobe",
                                "-v",
                                "error",
                                "-show_streams",
                                "-of",
                                "json",
                                str(seg),
                            ],
                            timeout=15,
                        ).decode("utf-8")
                    )
                    types = {s["codec_type"] for s in probe["streams"]}
                    self.assertEqual(types, {"video", "audio"})


if __name__ == "__main__":
    unittest.main()
