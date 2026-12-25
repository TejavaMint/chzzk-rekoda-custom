"""Tests for platform parsing, TwitCasting metadata, filenames, and config defaults."""

import unittest

from config_store import (
    DEFAULT_RECORDING_SPLIT_MODE,
    DEFAULT_RECORDING_SPLIT_SIZE_MB,
    FIXED_OUTPUT_DIR,
    normalize_config,
)
from platforms import (
    PLATFORM_CHZZK,
    PLATFORM_TWITCASTING,
    build_base_output_name,
    parse_channel_input,
    parse_twitcasting_page_metadata,
)
from recording_options import effective_split_settings


def _sanitize_for_test(text, fallback="untitled"):
    import re

    cleaned = re.sub(r'[\\/:*?"<>|]', "", str(text or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or fallback


class PlatformAndConfigTests(unittest.TestCase):
    def test_parse_channel_input_auto_detects_chzzk_and_twitcasting(self):
        chzzk_id = "64a90ba95d1f9feb0a798a20bbf0f40c"
        self.assertEqual(
            parse_channel_input(f"https://chzzk.naver.com/live/{chzzk_id}"),
            (PLATFORM_CHZZK, chzzk_id),
        )
        self.assertEqual(
            parse_channel_input(f"https://chzzk.naver.com/{chzzk_id}"),
            (PLATFORM_CHZZK, chzzk_id),
        )
        self.assertEqual(parse_channel_input(chzzk_id), (PLATFORM_CHZZK, chzzk_id))

        self.assertEqual(
            parse_channel_input("https://twitcasting.tv/c:mamucho"),
            (PLATFORM_TWITCASTING, "c:mamucho"),
        )
        self.assertEqual(
            parse_channel_input("https://twitcasting.tv/c:mamucho/movie/844067783"),
            (PLATFORM_TWITCASTING, "c:mamucho"),
        )
        self.assertEqual(
            parse_channel_input("https://m.twitcasting.tv/c%3Amamucho?hl=ko"),
            (PLATFORM_TWITCASTING, "c:mamucho"),
        )
        self.assertEqual(
            parse_channel_input("https://twitcasting.tv/g:102566466610280415650/show/"),
            (PLATFORM_TWITCASTING, "g:102566466610280415650"),
        )
        self.assertEqual(
            parse_channel_input("@c:mamucho"),
            (PLATFORM_TWITCASTING, "c:mamucho"),
        )
        self.assertIsNone(parse_channel_input("https://example.com/user"))
        self.assertIsNone(parse_channel_input("https://twitcasting.tv/rankingindex.php"))

    def test_twitcasting_page_metadata_deduplicates_title_and_detects_secret_word(self):
        html_dup = """
        <html><head>
        <meta property="og:title" content="羽瑠 うるみ">
        </head><body>
        <span class="tw-user-nav2-name">羽瑠 うるみ</span>
        </body></html>
        """
        meta_dup = parse_twitcasting_page_metadata(html_dup, fallback_name="c:uru")
        self.assertEqual(meta_dup["display_name"], "羽瑠 うるみ")
        self.assertTrue(meta_dup["display_name_found"])
        self.assertEqual(meta_dup["title"], "")
        self.assertFalse(meta_dup["password_required"])

        html_secret = """
        <html><head>
        <meta property="og:title" content="深夜の秘密ラジオ &amp; 雑談">
        </head><body>
        <span class="tw-user-nav-name">テスト配信者</span>
        <form><input type="password" name="word"></form>
        </body></html>
        """
        meta_secret = parse_twitcasting_page_metadata(html_secret)
        self.assertEqual(meta_secret["display_name"], "テスト配信者")
        self.assertTrue(meta_secret["display_name_found"])
        self.assertEqual(meta_secret["title"], "深夜の秘密ラジオ & 雑談")
        self.assertTrue(meta_secret["password_required"])

        meta_fallback = parse_twitcasting_page_metadata("<html><body></body></html>", fallback_name="c:fallback")
        self.assertEqual(meta_fallback["display_name"], "c:fallback")
        self.assertFalse(meta_fallback["display_name_found"])

    def test_build_base_output_name_adds_platform_tags_and_sanitizes_colon(self):
        self.assertEqual(
            build_base_output_name(
                "2026-12-14 12:00:00",
                PLATFORM_CHZZK,
                "테스트",
                "방송:제목",
                _sanitize_for_test,
            ),
            "[2026-12-14 12_00_00] [Chzzk] 테스트 방송제목",
        )
        self.assertEqual(
            build_base_output_name(
                "2026-12-14 12:00:00",
                PLATFORM_TWITCASTING,
                "c:mamucho",
                "c:mamucho",
                _sanitize_for_test,
            ),
            "[2026-12-14 12_00_00] [Twitcast] cmamucho",
        )
        self.assertEqual(
            build_base_output_name(
                "2026-12-14 12:00:00",
                PLATFORM_TWITCASTING,
                "配信者",
                "雑談",
                _sanitize_for_test,
            ),
            "[2026-12-14 12_00_00] [Twitcast] 配信者 雑談",
        )

    def test_default_config_and_cross_platform_channel_normalization(self):
        cfg = normalize_config({})
        self.assertEqual(cfg["output_format"], "mkv")
        self.assertEqual(cfg["stream_segment_threads"], 4)
        self.assertEqual(cfg["recording_split_mode"], DEFAULT_RECORDING_SPLIT_MODE)
        self.assertEqual(cfg["recording_split_mode"], "size")
        self.assertEqual(cfg["recording_split_size_mb"], DEFAULT_RECORDING_SPLIT_SIZE_MB)
        self.assertEqual(cfg["recording_split_size_mb"], 10000)
        self.assertEqual(cfg["twitcasting_cookies"], {"tc_id": "", "tc_ss": ""})
        self.assertNotIn("gui_settings", cfg)

        # Cross-platform same raw ID must be kept as separate entries, relative output_dir normalized
        cfg2 = normalize_config(
            {
                "channels": [
                    {"id": "same_id", "name": "ChzzkOne", "output_dir": "ChzzkOne"},
                    {
                        "platform": "twitcasting",
                        "id": "same_id",
                        "name": "TcOne",
                        "password": "secret\n",
                        "output_dir": "TcOne",
                    },
                    {
                        "platform": "twitcasting",
                        "id": "c:colon_user",
                        "name": "c:colon_user",
                    },
                ]
            }
        )
        self.assertEqual(len(cfg2["channels"]), 3)
        self.assertEqual(cfg2["channels"][0]["platform"], "chzzk")
        self.assertEqual(cfg2["channels"][1]["platform"], "twitcasting")
        self.assertEqual(cfg2["channels"][1]["password"], "secret")
        self.assertEqual(cfg2["channels"][2]["id"], "c:colon_user")
        for ch in cfg2["channels"]:
            self.assertEqual(ch["output_dir"], FIXED_OUTPUT_DIR)

    def test_effective_split_settings_exclusive_modes_and_legacy_migration(self):
        # Fresh default -> decimal 10 GB (10,000,000,000 B)
        fresh = normalize_config({})
        self.assertEqual(
            effective_split_settings({}, fresh), ("size", 0, 10_000_000_000)
        )

        # Legacy config with recording_split_minutes > 0 migrates to time mode
        legacy = normalize_config({"recording_split_minutes": 60})
        self.assertEqual(legacy["recording_split_mode"], "time")
        self.assertEqual(effective_split_settings({}, legacy), ("time", 3600, 0))

        # Per-channel overrides
        self.assertEqual(
            effective_split_settings({"recording_split_mode": "off"}, fresh),
            ("off", 0, 0),
        )
        self.assertEqual(
            effective_split_settings(
                {"recording_split_mode": "size", "recording_split_size_mb": 4500},
                fresh,
            ),
            ("size", 0, 4_500_000_000),
        )


if __name__ == "__main__":
    unittest.main()
