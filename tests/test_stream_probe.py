"""Tests for fMP4 moov parsing, conditional 360p/360x640 upscaling, and audio fallback."""

import struct
import unittest

from stream_probe import (
    StreamProbeResult,
    decide_video_adaptation,
    parse_fmp4_tracks,
)


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def _make_fmp4_init(tracks_spec) -> bytes:
    traks = []
    for handler, codec, width, height in tracks_spec:
        hdlr_payload = b"\x00" * 8 + handler + b"\x00" * 12
        hdlr = _box(b"hdlr", hdlr_payload)
        if handler == b"vide":
            entry_payload = b"\x00" * 24 + struct.pack(">HH", width, height) + b"\x00" * 40
        else:
            entry_payload = b"\x00" * 28
        sample_entry = _box(codec, entry_payload)
        stsd = _box(b"stsd", b"\x00\x00\x00\x00\x00\x00\x00\x01" + sample_entry)
        stbl = _box(b"stbl", stsd)
        minf = _box(b"minf", stbl)
        mdia = _box(b"mdia", hdlr + minf)
        tkhd = _box(
            b"tkhd",
            b"\x00" * 76 + struct.pack(">II", width << 16, height << 16),
        )
        traks.append(_box(b"trak", tkhd + mdia))
    moov = _box(b"moov", b"".join(traks))
    ftyp = _box(b"ftyp", b"isom\x00\x00\x00\x01")
    return ftyp + moov


class StreamProbeTests(unittest.TestCase):
    def test_parse_fmp4_tracks_detects_video_and_audio_only(self):
        av_init = _make_fmp4_init([(b"soun", b"mp4a", 0, 0), (b"vide", b"avc1", 416, 234)])
        tracks = parse_fmp4_tracks(av_init)
        self.assertEqual(
            tracks,
            [
                {"handler": "soun", "width": 0, "height": 0},
                {"handler": "vide", "width": 416, "height": 234},
            ],
        )

        audio_init = _make_fmp4_init([(b"soun", b"mp4a", 0, 0)])
        self.assertEqual(
            parse_fmp4_tracks(audio_init),
            [{"handler": "soun", "width": 0, "height": 0}],
        )

        # Truncated moov must not be misparsed prematurely
        self.assertEqual(parse_fmp4_tracks(av_init[:-10]), [])

    def test_decide_video_adaptation_landscape_and_portrait_upscaling(self):
        # 416x234 -> 640x360
        ad = decide_video_adaptation(
            StreamProbeResult(known=True, has_video=True, width=416, height=234),
            "ts",
            False,
        )
        self.assertEqual(ad.mode, "upscale")
        self.assertEqual((ad.target_width, ad.target_height), (640, 360))
        self.assertEqual(ad.filters, ["scale=640:360:flags=bilinear", "setsar=1"])
        self.assertIsNotNone(ad.override_encoding_args)
        for token in ("-fps_mode:v", "vfr", "ultrafast", "-threads", "2"):
            self.assertIn(token, ad.override_encoding_args)

        # 256x144 (CHZZK 144p) -> 640x360
        ad144 = decide_video_adaptation(
            StreamProbeResult(known=True, has_video=True, width=256, height=144),
            "ts",
            False,
        )
        self.assertEqual(ad144.mode, "upscale")
        self.assertEqual((ad144.target_width, ad144.target_height), (640, 360))

        # 234x416 (portrait low-res) -> 360x640
        ad_port = decide_video_adaptation(
            StreamProbeResult(known=True, has_video=True, width=234, height=416),
            "mkv",
            False,
        )
        self.assertEqual(ad_port.mode, "upscale")
        self.assertEqual((ad_port.target_width, ad_port.target_height), (360, 640))

        # 320x240 (4:3 low-res) -> 640x480 (aspect preserved, no padding)
        ad_43 = decide_video_adaptation(
            StreamProbeResult(known=True, has_video=True, width=320, height=240),
            "ts",
            False,
        )
        self.assertEqual(ad_43.mode, "upscale")
        self.assertEqual((ad_43.target_width, ad_43.target_height), (640, 480))

        # 704x396 and portrait 396x704 -> passthrough (no re-encoding)
        self.assertEqual(
            decide_video_adaptation(
                StreamProbeResult(known=True, has_video=True, width=704, height=396),
                "ts",
                False,
            ).mode,
            "passthrough",
        )
        self.assertEqual(
            decide_video_adaptation(
                StreamProbeResult(known=True, has_video=True, width=396, height=704),
                "ts",
                False,
            ).mode,
            "passthrough",
        )

    def test_decide_video_adaptation_pure_audio_adds_640x360_black_screen(self):
        ad = decide_video_adaptation(
            StreamProbeResult(known=True, has_video=False, width=0, height=0),
            "ts",
            False,
        )
        self.assertEqual(ad.mode, "audio_still_image")
        self.assertIn("color=c=black:s=640x360:r=1", ad.extra_input_args)
        self.assertEqual(ad.map_args, ["-map", "1:v:0", "-map", "0:a:0", "-shortest"])
        self.assertIn("libx264", ad.override_encoding_args)
        self.assertIn("-g", ad.override_encoding_args)
        self.assertIn("5", ad.override_encoding_args)
        self.assertIn("-threads", ad.override_encoding_args)
        self.assertIn("1", ad.override_encoding_args)


if __name__ == "__main__":
    unittest.main()
