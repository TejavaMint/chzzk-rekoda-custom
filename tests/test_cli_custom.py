"""Tests for customized CLI workflows: unified folder, link auto-detect, passwords, and configurable decimal size splits."""

import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import i18n
import settings
from config_store import (
    FIXED_OUTPUT_DIR,
    INVALID_FOLDER_CHARS,
    ConfigStore,
    default_config,
    format_split_size,
    format_windows_split_size,
    normalize_config,
    normalize_log_level,
    update_channel_name,
)
from process_utils import (
    above_normal_creationflags,
    elevate_current_process_priority,
    sanitize_terminal_text,
)
from recording_buffer import (
    _retry_fs_op,
    buffer_dir_prefix,
    cleanup_buffer_directory,
    cleanup_stale_buffer_dirs,
)


class CustomCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_path = Path(self.tmp.name) / "config.json"
        self.store = ConfigStore(self.config_path)
        settings._store = self.store
        settings.config = deepcopy(default_config)
        self.test_output_dir = str(Path(self.tmp.name) / "liverecord")
        self.dir_patch = patch.object(settings, "FIXED_OUTPUT_DIR", self.test_output_dir)
        self.dir_patch.start()
        self.addCleanup(self.dir_patch.stop)

    def test_fixed_output_dir_matches_platform(self):
        if sys.platform == "win32":
            self.assertEqual(FIXED_OUTPUT_DIR, r"C:\liverecord")
        else:
            self.assertTrue(FIXED_OUTPUT_DIR.endswith("liverecord"))

    def test_add_selected_channel_skips_path_and_confirm_prompts_and_handles_password(self):
        # TwitCasting: asks ONLY for optional password; Enter skips it, saves to FIXED_OUTPUT_DIR
        with patch("builtins.input", return_value=""), patch("builtins.print"):
            settings.add_selected_channel(
                {"platform": "twitcasting", "id": "c:mamucho", "name": "まむちょ"}
            )
        # CHZZK: asks NO prompts at all
        with patch("builtins.input", side_effect=AssertionError("unexpected prompt")), patch(
            "builtins.print"
        ):
            settings.add_selected_channel(
                {"platform": "chzzk", "id": "a" * 32, "name": "치직이"}
            )

        loaded = self.store.load()
        self.assertEqual(len(loaded["channels"]), 2)
        tc, chzzk = loaded["channels"]
        self.assertEqual(tc["platform"], "twitcasting")
        self.assertEqual(tc["output_dir"], self.test_output_dir)
        self.assertEqual(tc["password"], "")
        self.assertEqual(chzzk["platform"], "chzzk")
        self.assertEqual(chzzk["output_dir"], self.test_output_dir)
        self.assertTrue(Path(self.test_output_dir).is_dir())

    def test_add_twitcasting_with_password_and_edit_or_clear_password(self):
        with patch("builtins.input", return_value="secret123"), patch("builtins.print"):
            settings.add_selected_channel(
                {"platform": "twitcasting", "id": "c:priv", "name": "SecretUser"}
            )
        self.assertEqual(settings.config["channels"][0]["password"], "secret123")

        # Update password
        with patch("builtins.input", side_effect=["1", "newpass456"]), patch(
            "builtins.print"
        ):
            settings.edit_channel_password()
        self.assertEqual(self.store.load()["channels"][0]["password"], "newpass456")

        # Clear password by pressing Enter
        with patch("builtins.input", side_effect=["1", ""]), patch("builtins.print"):
            settings.edit_channel_password()
        self.assertEqual(self.store.load()["channels"][0]["password"], "")

    def test_configurable_decimal_size_split_gb_and_mb_and_mode_switching(self):
        # 1. Global recording menu: decimal GB input 4.5 -> 4500 MB
        with patch(
            "builtins.input", side_effect=["4", "1", "1", "4.5", "0"]
        ), patch("builtins.print"):
            settings.edit_recording()
        loaded = self.store.load()
        self.assertEqual(loaded["recording_split_mode"], "size")
        self.assertEqual(loaded["recording_split_size_mb"], 4500)

        # 2. Global recording menu: MB input 8500 -> 8500 MB
        with patch(
            "builtins.input", side_effect=["4", "1", "2", "8500", "0"]
        ), patch("builtins.print"):
            settings.edit_recording()
        loaded = self.store.load()
        self.assertEqual(loaded["recording_split_size_mb"], 8500)

        # 3. Out-of-range MB input (< 50) must be rejected without changing stored value
        with patch(
            "builtins.input", side_effect=["4", "1", "2", "10", "0"]
        ), patch("builtins.print"):
            settings.edit_recording()
        self.assertEqual(self.store.load()["recording_split_size_mb"], 8500)

        # 4. Switch global split to time (90 minutes) then off
        with patch(
            "builtins.input", side_effect=["4", "2", "2", "90", "0"]
        ), patch("builtins.print"):
            settings.edit_recording()
        loaded = self.store.load()
        self.assertEqual(loaded["recording_split_mode"], "time")
        self.assertEqual(loaded["recording_split_minutes"], 90)

        with patch("builtins.input", side_effect=["4", "3", "0"]), patch(
            "builtins.print"
        ):
            settings.edit_recording()
        self.assertEqual(self.store.load()["recording_split_mode"], "off")

    def test_per_channel_split_override_with_gb_input(self):
        with patch("builtins.input", return_value=""), patch("builtins.print"):
            settings.add_selected_channel(
                {"platform": "twitcasting", "id": "c:test", "name": "TestTC"}
            )
        # Channel 1, split=1 (size), unit=1 (GB), value=12 -> 12000 MB, quality=1 (inherit)
        # Notice TwitCasting skips previous_hour prompt automatically!
        with patch(
            "builtins.input", side_effect=["1", "1", "1", "12", "1"]
        ), patch("builtins.print"):
            settings.edit_channel_recording()
        ch = self.store.load()["channels"][0]
        self.assertEqual(ch["recording_split_mode"], "size")
        self.assertEqual(ch["recording_split_size_mb"], 12000)

    def test_dual_platform_auth_cookies_isolated(self):
        # 2 = TwitCasting auth, 2 = manual input, tc_id, tc_ss, 0 = back, 0 = exit auth
        with patch(
            "builtins.input",
            side_effect=["2", "2", "my_tc_id", "my_tc_ss", "0", "0"],
        ), patch("builtins.print"):
            settings.edit_auth()
        loaded = self.store.load()
        self.assertEqual(
            loaded["twitcasting_cookies"], {"tc_id": "my_tc_id", "tc_ss": "my_tc_ss"}
        )
        self.assertEqual(loaded["cookies"], {"NID_SES": "", "NID_AUT": ""})

    def test_v101_menu_order_login_label_and_windows_split_display(self):
        main_menu = i18n.translate("ko", "gui.cli_main_menu")
        self.assertIn("4. 로그인 설정", main_menu)
        self.assertNotIn("(치지직 · 트위캐스)", main_menu)

        add_menu = i18n.translate("ko", "gui.cli_add_menu").splitlines()
        self.assertTrue(add_menu[0].startswith("1. 치지직 채널 이름으로 검색"))
        self.assertTrue(add_menu[1].startswith("2. 링크/ID로 추가"))

        with patch.object(settings, "choose_channel_by_search", return_value=None) as by_name, patch.object(
            settings, "choose_channel_by_link_or_id", return_value=None
        ) as by_link, patch("builtins.input", side_effect=["1", "1", "1", "2", "0"]), patch("builtins.print"):
            settings.edit_channels()
        by_name.assert_called_once_with()
        by_link.assert_called_once_with()

        self.assertEqual(format_windows_split_size(10000), "9.31 GB")
        self.assertEqual(format_windows_split_size(500), "476.84 MB")
        self.assertEqual(format_split_size(10000, "ko"), "10 GB")

        printed = []
        with patch("builtins.input", side_effect=["4", "1", "1", "10", "0"]), patch(
            "builtins.print", side_effect=lambda *a, **kw: printed.append(" ".join(str(x) for x in a))
        ):
            settings.edit_recording()
        output = "\n".join(printed)
        self.assertIn("현재 분할 설정: 용량 기준 10 GB (10진수) / 9.31 GB (2진수)", output)
        self.assertNotIn("(10,000 MB, 십진수)", output)
        self.assertNotIn("(십진수 Hard Cap)", output)
        self.assertIn("용량 기준 분할이 10 GB로 변경되었습니다.", output)
        self.assertEqual(
            i18n.translate("ko", "settings.split_mode_size"),
            "1. 용량 기준 분할 (십진수 GB / MB, Hard Cap)",
        )
        self.assertEqual(
            i18n.translate("ko", "settings.unit_gb"),
            "1. GB 단위 입력 (십진수, 예: 10 또는 4.5)",
        )

    def test_sanitize_terminal_text_strips_ambiguous_and_emoji_widths(self):
        self.assertEqual(sanitize_terminal_text("◆김초나✿𐔌"), "김초나")
        self.assertEqual(sanitize_terminal_text("김루양🍒🍃"), "김루양")
        self.assertEqual(sanitize_terminal_text("· ͜· ♡(にこ)"), "(にこ)")
        self.assertEqual(sanitize_terminal_text("✦✿♡", fallback="c:user123"), "c:user123")
        self.assertEqual(sanitize_terminal_text("416x234 → 640×360"), "416x234 -> 640x360")
        self.assertEqual(sanitize_terminal_text("루아리 Ruari"), "루아리 Ruari")

    def test_v104_config_defaults_and_normalization(self):
        cfg = normalize_config({})
        self.assertEqual(cfg["log_level"], "INFO")
        self.assertFalse(cfg["prefer_standard_hls"])
        self.assertFalse(cfg["no_tui"])

        custom = normalize_config({
            "log_level": "debug",
            "prefer_standard_hls": True,
            "no_tui": True,
        })
        self.assertEqual(custom["log_level"], "DEBUG")
        self.assertTrue(custom["prefer_standard_hls"])
        self.assertTrue(custom["no_tui"])

        self.assertEqual(normalize_log_level("invalid"), "INFO")
        self.assertEqual(normalize_log_level("warning"), "WARNING")

    def test_v104_retry_fs_op_retries_permission_error(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("locked")
            return "ok"

        with patch("recording_buffer.time.sleep") as mock_sleep:
            self.assertEqual(_retry_fs_op(flaky, attempts=4, base_delay=0.01), "ok")
        self.assertEqual(len(calls), 3)
        self.assertEqual(mock_sleep.call_count, 2)

        def always_locked():
            raise PermissionError("still locked")

        with patch("recording_buffer.time.sleep"):
            with self.assertRaises(PermissionError):
                _retry_fs_op(always_locked, attempts=2, base_delay=0.01)

    def test_v104_source_path_sort_key_prefer_standard_hls(self):
        try:
            from hls_continuity import SourcePath
        except ModuleNotFoundError:
            self.skipTest("streamlink/pycryptodome not installed in this environment")

        paths = [
            SourcePath("https://livecloud.pstatic.net/llhls.m3u8", False, "llhls", "korean"),
            SourcePath("https://livecloud.pstatic.net/hls.m3u8", False, "hls", "korean"),
        ]
        self.assertEqual([p.mode for p in sorted(paths, key=lambda p: p.sort_key(False))], ["llhls", "hls"])
        self.assertEqual([p.mode for p in sorted(paths, key=lambda p: p.sort_key(True))], ["hls", "llhls"])
        self.assertEqual([p.mode for p in sorted(paths, key=lambda p: p.priority)], ["llhls", "hls"])

    def test_v105_update_channel_name_persists_both_platforms_safely(self):
        chzzk_id = "a" * 32
        cfg = normalize_config({
            "channels": [
                {"platform": "chzzk", "id": chzzk_id, "name": "구치직"},
                {"platform": "twitcasting", "id": "c:oldtc", "name": "구트위캐스", "password": "pw123"},
            ]
        })
        self.store.save(cfg)

        self.assertTrue(update_channel_name("chzzk", chzzk_id, "새치직\n\t ", self.config_path))
        self.assertTrue(update_channel_name("twitcasting", "c:oldtc", "새트위캐스", self.config_path))
        self.assertFalse(update_channel_name("chzzk", chzzk_id, "새치직", self.config_path))
        self.assertFalse(update_channel_name("chzzk", chzzk_id, "   \n", self.config_path))
        self.assertFalse(update_channel_name("chzzk", "b" * 32, "없는채널", self.config_path))
        missing = Path(self.tmp.name) / "nonexistent.json"
        self.assertFalse(update_channel_name("chzzk", chzzk_id, "안써짐", missing))
        self.assertFalse(missing.exists())

        reloaded = self.store.load()
        chzzk, tc = reloaded["channels"]
        self.assertEqual(chzzk["name"], "새치직")
        self.assertEqual(tc["name"], "새트위캐스")
        self.assertEqual(tc["password"], "pw123")

        for lang in i18n.SUPPORTED_LANGUAGES:
            for key in ("record.channel_name_updated", "record.channel_name_save_failed"):
                self.assertNotEqual(
                    i18n.translate(lang, key, old_name="a", new_name="b", channel_name="b", error="e"),
                    key,
                )

    def test_v105_sync_live_channel_name_updates_memory_and_config(self):
        import asyncio
        from unittest.mock import Mock

        try:
            import chzzk_record as recorder
        except ModuleNotFoundError:
            self.skipTest("recorder dependencies not installed in this environment")

        chzzk_id = "c" * 32
        cfg = normalize_config({
            "channels": [
                {"platform": "chzzk", "id": chzzk_id, "name": "기존치직"},
                {"platform": "twitcasting", "id": "c:user", "name": "기존트캐"},
            ]
        })
        self.store.save(cfg)

        chzzk_ch = {"platform": "chzzk", "id": chzzk_id, "name": "기존치직"}
        tc_ch = {"platform": "twitcasting", "id": "c:user", "name": "기존트캐"}
        mock_logger = Mock()

        with patch.object(recorder, "CONFIG_FILE_PATH", self.config_path), \
                patch.object(recorder, "logger", mock_logger):
            self.assertEqual(
                asyncio.run(recorder.sync_live_channel_name("chzzk", chzzk_ch, {"channel": {"channelName": "새치직"}})),
                "새치직",
            )
            self.assertEqual(chzzk_ch["name"], "새치직")
            self.assertEqual(
                asyncio.run(recorder.sync_live_channel_name("twitcasting", tc_ch, {"channelName": "새트위캐스"})),
                "새트위캐스",
            )
            self.assertEqual(tc_ch["name"], "새트위캐스")
            # Missing / empty name must keep existing name
            self.assertEqual(
                asyncio.run(recorder.sync_live_channel_name("chzzk", chzzk_ch, {"liveId": 99, "liveTitle": "no name"})),
                "새치직",
            )
            self.assertEqual(
                asyncio.run(recorder.sync_live_channel_name("twitcasting", tc_ch, {"channelName": "  "})),
                "새트위캐스",
            )

        reloaded = self.store.load()
        self.assertEqual(reloaded["channels"][0]["name"], "새치직")
        self.assertEqual(reloaded["channels"][1]["name"], "새트위캐스")

        # Persistence failure must not raise or block recording
        with patch.object(recorder, "CONFIG_FILE_PATH", self.config_path), \
                patch.object(recorder, "logger", mock_logger), \
                patch.object(recorder, "update_channel_name", side_effect=OSError("locked")):
            self.assertEqual(
                asyncio.run(recorder.sync_live_channel_name("chzzk", chzzk_ch, {"channel": {"channelName": "최종치직"}})),
                "최종치직",
            )
        self.assertEqual(chzzk_ch["name"], "최종치직")
        mock_logger.warning.assert_called_once()

    def test_v106_buffer_dir_prefix_and_stale_cleanup_safety(self):
        root = Path(self.tmp.name)
        dir_a = root / "install_a"
        dir_b = root / "install_b"
        fake_temp = root / "fake_temp"
        fake_legacy = root / "fake_legacy"
        for d in (dir_a, dir_b, fake_temp, fake_legacy):
            d.mkdir(parents=True, exist_ok=True)

        prefix_a = buffer_dir_prefix(dir_a)
        prefix_b = buffer_dir_prefix(dir_b)
        self.assertTrue(prefix_a.startswith(".chzzk-buffer-"))
        self.assertTrue(prefix_b.startswith(".chzzk-buffer-"))
        self.assertNotEqual(prefix_a, prefix_b)

        # Temp dir cases
        t_empty = fake_temp / f"{prefix_a}111"
        t_empty.mkdir()
        t_owned = fake_temp / f"{prefix_a}222"
        t_owned.mkdir()
        (t_owned / ("a" * 64 + ".bin")).write_bytes(b"media")
        (t_owned / ("a" * 64 + ".json")).write_text("{}", encoding="utf-8")
        (t_owned / ("b" * 32 + ".part")).write_bytes(b"part")
        t_foreign_file = fake_temp / f"{prefix_a}keep"
        t_foreign_file.mkdir()
        (t_foreign_file / "notes.txt").write_text("keep", encoding="utf-8")
        t_other_install = fake_temp / f"{prefix_b}333"
        t_other_install.mkdir()

        # Legacy output_dir cases
        l_owned = fake_legacy / ".chzzk-buffer-old123"
        l_owned.mkdir()
        (l_owned / ("c" * 32 + ".part")).write_bytes(b"part")
        l_foreign = fake_legacy / ".chzzk-buffer-foreign"
        l_foreign.mkdir()
        (l_foreign / "video.mkv").write_bytes(b"keep")
        l_normal = fake_legacy / "subdir"
        l_normal.mkdir()

        removed = cleanup_stale_buffer_dirs(
            dir_a, legacy_dirs=[fake_legacy], temp_dir=fake_temp
        )
        self.assertEqual(removed, 3)
        self.assertFalse(t_empty.exists())
        self.assertFalse(t_owned.exists())
        self.assertFalse(l_owned.exists())
        self.assertTrue(t_foreign_file.exists())
        self.assertTrue(t_other_install.exists())
        self.assertTrue(l_foreign.exists())
        self.assertTrue(l_normal.exists())

        # cleanup_buffer_directory retries transient PermissionError
        calls = []

        class FlakyTempDir:
            def cleanup(self):
                calls.append(1)
                if len(calls) < 3:
                    raise PermissionError("locked")

        with patch("recording_buffer.time.sleep") as mock_sleep:
            cleanup_buffer_directory(FlakyTempDir())
        self.assertEqual(len(calls), 3)
        self.assertEqual(mock_sleep.call_count, 2)

        for lang in i18n.SUPPORTED_LANGUAGES:
            self.assertNotEqual(
                i18n.translate(lang, "record.stale_buffers_cleaned", count=3),
                "record.stale_buffers_cleaned",
            )

    def test_v107_fullwidth_folder_chars_priority_and_i18n(self):
        fullwidth = "\uff3c\uff0f\uff1a\uff0a\uff1f\uff02\uff1c\uff1e\uff5c"
        self.assertEqual(INVALID_FOLDER_CHARS.sub("", f"a{fullwidth}b"), "ab")
        if sys.platform == "win32":
            self.assertEqual(above_normal_creationflags(0) & 0x8000, 0x8000)
        else:
            self.assertEqual(above_normal_creationflags(0x10), 0)
        self.assertIsInstance(elevate_current_process_priority(), bool)

        for lang in i18n.SUPPORTED_LANGUAGES:
            for key in ("record.low_disk_space", "record.disk_full_error"):
                self.assertNotEqual(
                    i18n.translate(
                        lang, key, channel_name="ch", path="C:\\liverecord", free="1 GB", returncode=-28
                    ),
                    key,
                )

    def test_v107_recorder_filename_titles_dir_enospc_and_log_throttling(self):
        import asyncio
        import json
        from unittest.mock import Mock

        try:
            import chzzk_record as recorder
            from recording_continuity import EVENT_PREFIX, RecordingContinuity
        except ModuleNotFoundError:
            self.skipTest("recorder dependencies not installed in this environment")

        # 1. Fullwidth reserved chars removed
        sanitized = recorder.sanitize_filename_component("제네르바 실팰 하다가 뛰어왔어 (ω＼)")
        self.assertNotIn("\uff3c", sanitized)
        self.assertNotIn("\\", sanitized)
        self.assertEqual(sanitized, "제네르바 실팰 하다가 뛰어왔어 (ω)")
        all_reserved = "\\/:*?\"<>|\uff3c\uff0f\uff1a\uff0a\uff1f\uff02\uff1c\uff1e\uff5c"
        self.assertEqual(recorder.sanitize_filename_component(f"ok{all_reserved}end"), "okend")

        # 2. Title-overflow .txt saved inside <output_dir>/titles/
        root = Path(self.tmp.name) / "liverecord"
        root.mkdir(parents=True, exist_ok=True)
        media = root / "clip.mkv"
        recorder.save_original_title(media, "원본 긴 제목")
        titles_dir = root / "titles"
        self.assertFalse((root / "clip.txt").exists())
        self.assertEqual((titles_dir / "clip.txt").read_text(encoding="utf-8"), "원본 긴 제목")
        # Identical title deduplicates
        recorder.save_original_title(media, "원본 긴 제목")
        self.assertFalse((titles_dir / "clip_title.txt").exists())
        # Different title preserves existing note
        recorder.save_original_title(media, "다른 긴 제목")
        self.assertEqual((titles_dir / "clip_title.txt").read_text(encoding="utf-8"), "다른 긴 제목")

        # 3. ENOSPC return code detection
        self.assertTrue(recorder.is_enospc_returncode(-28))
        self.assertTrue(recorder.is_enospc_returncode(4294967268))
        self.assertFalse(recorder.is_enospc_returncode(0))
        self.assertFalse(recorder.is_enospc_returncode(1))

        # 4. Repeated live-info error throttling
        mock_logger = Mock()
        recorder._live_info_error_state.clear()
        with patch.object(recorder, "logger", mock_logger):
            ch = {"id": "d" * 32, "name": "test"}
            for _ in range(13):
                recorder._log_live_info_error(ch, "native:500", "err")
            self.assertEqual(mock_logger.error.call_count, 2)  # 1st and 12th
            self.assertEqual(mock_logger.debug.call_count, 11)
            recorder._log_live_info_error(ch, "native:503", "err2")
            self.assertEqual(mock_logger.error.call_count, 3)  # new key resets count
            recorder._live_info_error_state.clear()

        # 5. Akamai duplicate source INFO suppression
        async def _check_source_dedup():
            reader = asyncio.StreamReader()
            ev1 = {"version": 1, "kind": "source", "live_id": 1, "rendition": "1080p",
                   "cdn": "akamai", "mode": "llhls", "state": "ready", "independent_cdn": True}
            ev2 = dict(ev1)
            ev3 = dict(ev1, state="unavailable")
            for ev in (ev1, ev2, ev3):
                reader.feed_data((EVENT_PREFIX + json.dumps(ev) + "\n").encode("utf-8"))
            reader.feed_eof()
            cont = RecordingContinuity()
            cont.begin(1)
            src_logger = Mock()
            with patch.object(recorder, "logger", src_logger):
                await recorder.read_log_stream(reader, "streamlink", "ch1", cont, "chan")
            self.assertEqual(src_logger.info.call_count, 2)
            self.assertEqual(src_logger.debug.call_count, 1)

        asyncio.run(_check_source_dedup())

    def test_v108_interval_defaults_normalization_and_cli_submenu(self):
        cfg = normalize_config({})
        self.assertEqual(cfg["timeout"], 10)
        self.assertEqual(cfg["error_timeout"], 60)
        self.assertEqual(cfg["output_format"], "mkv")

        existing = normalize_config({"timeout": 30})
        self.assertEqual(existing["timeout"], 30)
        self.assertEqual(existing["error_timeout"], 60)

        clamped_low = normalize_config({"error_timeout": 0})
        clamped_high = normalize_config({"error_timeout": 99999})
        self.assertEqual(clamped_low["error_timeout"], 1)
        self.assertEqual(clamped_high["error_timeout"], 3600)

        # Submenu: 2 (intervals) -> 1 (normal=15) -> 2 (error=120) -> 0 (back) -> 0 (exit)
        with patch("builtins.input", side_effect=["2", "1", "15", "2", "120", "0", "0"]), patch("builtins.print"):
            settings.edit_recording()
        reloaded = self.store.load()
        self.assertEqual(reloaded["timeout"], 15)
        self.assertEqual(reloaded["error_timeout"], 120)

        for lang in i18n.SUPPORTED_LANGUAGES:
            for key in (
                "settings.check_interval_menu",
                "settings.current_error_timeout",
                "settings.prompt_error_timeout",
                "settings.error_timeout_changed",
            ):
                self.assertNotEqual(
                    i18n.translate(lang, key, normal_seconds=10, error_seconds=60, seconds=60),
                    key,
                )

    def test_v108_upload_safe_filenames_and_reserve_part(self):
        import unicodedata

        try:
            import chzzk_record as recorder
        except ModuleNotFoundError:
            self.skipTest("recorder dependencies not installed in this environment")

        # 1. rclone hazard chars removed (including U+FF0E before fullwidth folding)
        self.assertEqual(
            recorder.sanitize_filename_component("a\u240ab\u2409c\u2420d\uff0ee"),
            "abcde",
        )
        # 2. Fullwidth 9 forbidden removed; general fullwidth folded to halfwidth
        self.assertEqual(
            recorder.sanitize_filename_component("Ａ１！＼／：＊？＂＜＞｜"),
            "A1!",
        )
        # 3. NFD Korean normalized to NFC
        nfd = unicodedata.normalize("NFD", "한글제목")
        self.assertEqual(recorder.sanitize_filename_component(nfd), "한글제목")
        # 4. Zero-width, BiDi, BOM, C1, non-ASCII spaces cleaned
        self.assertEqual(
            recorder.sanitize_filename_component("\ufeff테스트\u200b\u202e\u0085\u3000\u00a0제목"),
            "테스트 제목",
        )
        # 5. ASCII 250-char title respects both 250-char full path and 240B filename
        fake_dir = Path("C:\\liverecord")
        ascii_short = recorder.shorten_filename("a" * 250 + ".mkv", output_dir=fake_dir)
        self.assertLessEqual(len(ascii_short.encode("utf-8")), 240)
        self.assertLessEqual(len(str(fake_dir)) + 1 + len(ascii_short), 250)
        # 6. Korean 100-char title truncated <= 240B including .part, clean boundary
        ko_short = recorder.shorten_filename("가" * 100 + ".mkv.part", output_dir=fake_dir)
        self.assertLessEqual(len(ko_short.encode("utf-8")), 240)
        stem_part = ko_short.removesuffix(".mkv.part").rsplit("_", 1)[0]
        self.assertEqual(stem_part, stem_part.strip(" .-\u200d"))
        # 7. Compound emoji preserved & reserved names prefixed
        emoji = "👨\u200d👩\u200d👧\u200d👦"
        self.assertIn(emoji, recorder.sanitize_filename_component(f"가족 {emoji}"))
        self.assertEqual(recorder.sanitize_filename_component("CON"), "_CON")
        self.assertEqual(recorder.sanitize_filename_component("nul"), "_nul")
        # 8. URL/shell high-risk chars removed
        self.assertEqual(
            recorder.sanitize_filename_component("hi#tag 100% `cmd` $10;ok"),
            "hitag 100 cmd 10ok",
        )
        # 9. Leading '.' and '-' guarded
        self.assertFalse(recorder.shorten_filename(".hidden.mkv").startswith("."))
        self.assertFalse(recorder.shorten_filename("-flag.mkv").startswith("-"))
        self.assertFalse(recorder.shorten_segment_template(".-bad", "mkv").startswith((".", "-")))
        # 10. unique_segment_template defaults to reserve_part=True (no 0-byte .mkv)
        root = Path(self.tmp.name) / "seg_test"
        root.mkdir(parents=True, exist_ok=True)
        _, template = recorder.unique_segment_template(root, "clip", "mkv")
        first_name = recorder.segment_filename(template, 1)
        self.assertFalse((root / first_name).exists())
        self.assertTrue((root / f"{first_name}.part").exists())

    def test_v109_user_agent_config_and_i18n(self):
        self.assertEqual(normalize_config({})["user_agent"], "")
        custom = normalize_config({"user_agent": "  CustomUA/1.0\r\n "})
        self.assertEqual(custom["user_agent"], "CustomUA/1.0")
        for lang in i18n.SUPPORTED_LANGUAGES:
            for key in (
                "record.chzzk_auth_cooldown",
                "record.chzzk_auth_http_cooldown",
                "record.global_rate_limit_backoff",
            ):
                self.assertNotEqual(
                    i18n.translate(
                        lang,
                        key,
                        channel_name="ch",
                        reason="adults_only",
                        minutes=20,
                        status=401,
                        seconds=35,
                    ),
                    key,
                )

    def test_v109_cookie_less_polling_headers_429_and_auth_block(self):
        import asyncio
        from unittest.mock import AsyncMock, Mock

        try:
            import chzzk_record as recorder
            from native_backend import NativeRequestError
        except ModuleNotFoundError:
            self.skipTest("recorder dependencies not installed in this environment")

        # 1. Header hygiene
        pub = recorder.get_public_headers()
        self.assertNotIn("Cookie", pub)
        self.assertIn("Windows NT 10.0", pub["User-Agent"])
        self.assertEqual(pub["Referer"], "https://chzzk.naver.com/")
        self.assertNotIn("Cookie", recorder.get_auth_headers({"NID_AUT": "", "NID_SES": ""}))
        cookies = {"NID_AUT": "aut123", "NID_SES": "ses456"}
        self.assertIn("Cookie", recorder.get_auth_headers(cookies))
        no_auth_args = recorder.streamlink_http_header_args(cookies, include_auth=False)
        self.assertFalse(any(a.startswith("Cookie=") for a in no_auth_args))
        self.assertIn("Referer=https://chzzk.naver.com/", no_auth_args)
        auth_args = recorder.streamlink_http_header_args(cookies, include_auth=True)
        self.assertTrue(any(a.startswith("Cookie=") for a in auth_args))

        # 2. P0-1 conditional cookie refetch in get_live_info
        async def _run_cases():
            ch = {"id": "e" * 32, "name": "test"}
            session = Mock()
            with patch.object(recorder, "logger", Mock()):
                # Offline CLOSE -> single cookie-less request
                native = Mock(available=True, live=AsyncMock(return_value={"content": {"status": "CLOSE"}}))
                status, _ = await recorder.get_live_info(ch, pub, cookies, session, native=native)
                self.assertEqual(status, "CLOSE")
                self.assertEqual(native.live.await_count, 1)
                self.assertNotIn("Cookie", native.live.call_args.args[1])

                # Public OPEN -> single cookie-less request
                native = Mock(available=True, live=AsyncMock(return_value={
                    "content": {"status": "OPEN", "adult": False, "membershipBenefitType": "NONE", "livePlaybackJson": "{}"}
                }))
                status, _ = await recorder.get_live_info(ch, pub, cookies, session, native=native)
                self.assertEqual(status, "OPEN")
                self.assertEqual(native.live.await_count, 1)
                self.assertNotIn("Cookie", native.live.call_args.args[1])

                # Adult OPEN -> 1st without cookie, 2nd with cookie
                native = Mock(available=True, live=AsyncMock(side_effect=[
                    {"content": {"status": "OPEN", "adult": True, "livePlaybackJson": None}},
                    {"content": {"status": "OPEN", "adult": True, "livePlaybackJson": "{}"}},
                ]))
                status, content = await recorder.get_live_info(ch, pub, cookies, session, native=native)
                self.assertEqual(status, "OPEN")
                self.assertEqual(content["livePlaybackJson"], "{}")
                self.assertEqual(native.live.await_count, 2)
                self.assertNotIn("Cookie", native.live.call_args_list[0].args[1])
                self.assertIn("Cookie", native.live.call_args_list[1].args[1])

                # 3. HTTP 429 global rate-limit backoff + reset on success
                try:
                    recorder._global_rate_limit_until = 0.0
                    recorder._global_rate_limit_streak = 0
                    recorder._global_rate_limit_logged_until = 0.0
                    native_429 = Mock(available=True, live=AsyncMock(side_effect=NativeRequestError("http", 429)))
                    res = await recorder.get_live_info(ch, pub, cookies, session, native=native_429)
                    self.assertEqual(res, ("", {}))
                    first_rem = recorder.global_rate_limit_remaining()
                    self.assertGreater(first_rem, 25.0)
                    await recorder.get_live_info(ch, pub, cookies, session, native=native_429)
                    self.assertEqual(recorder._global_rate_limit_streak, 2)
                    self.assertGreater(recorder.global_rate_limit_remaining(), 55.0)
                    native_ok = Mock(available=True, live=AsyncMock(return_value={"content": {"status": "CLOSE"}}))
                    await recorder.get_live_info(ch, pub, cookies, session, native=native_ok)
                    self.assertEqual(recorder._global_rate_limit_streak, 0)
                finally:
                    recorder._global_rate_limit_until = 0.0
                    recorder._global_rate_limit_streak = 0
                    recorder._global_rate_limit_logged_until = 0.0

                # 4. read_log_stream on_stderr_line detects adults only
                seen = []
                reader = asyncio.StreamReader()
                reader.feed_data(b"[plugins.chzzk][error] This stream is for adults only\n")
                reader.feed_eof()
                await recorder.read_log_stream(
                    reader, "streamlink", "ch1", None, "chan", on_stderr_line=seen.append
                )
                self.assertEqual(seen, ["[plugins.chzzk][error] This stream is for adults only"])

        asyncio.run(_run_cases())


if __name__ == "__main__":
    unittest.main()
