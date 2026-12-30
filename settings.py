import math
import os
from copy import deepcopy

from channel_service import (
    channels_with_name,
    fetch_chzzk_channel,
    find_channel_by_id,
    safe_channel_folder_name,
    search_chzzk_channels,
)
from config_store import (
    ALLOWED_AV1_ENCODERS,
    ALLOWED_ENCODERS,
    AUTH_COOKIE_NAMES,
    BROWSER_LOGIN_OPTIONS,
    DEFAULT_DOH_URL,
    DEFAULT_ERROR_RESCAN_INTERVAL_SECONDS,
    DEFAULT_OUTPUT_FORMAT,
    DEFAULT_RECORDING_SPLIT_MINUTES,
    DEFAULT_RECORDING_SPLIT_MODE,
    DEFAULT_RECORDING_SPLIT_SIZE_MB,
    DEFAULT_RESCAN_INTERVAL_SECONDS,
    ENCODER_PRESETS,
    FIXED_OUTPUT_DIR,
    MAX_ERROR_RESCAN_INTERVAL_SECONDS,
    MAX_RECORDING_SPLIT_MINUTES,
    MAX_RECORDING_SPLIT_SIZE_MB,
    MAX_RESCAN_INTERVAL_SECONDS,
    MIN_ERROR_RESCAN_INTERVAL_SECONDS,
    MIN_RECORDING_SPLIT_SIZE_MB,
    MIN_RESCAN_INTERVAL_SECONDS,
    SAFE_CHANNEL_ID,
    TWITCASTING_COOKIE_NAMES,
    ConfigError,
    ConfigStore,
    clamp_int,
    default_config,
    format_split_interval,
    format_split_size,
    format_windows_split_size,
    normalize_bitrate,
    normalize_channel_identifier,
    normalize_doh_url,
    normalize_encoder_preset,
    normalize_output_format,
    sanitize_channel_password,
    sanitize_cookie,
    script_directory,
)
from i18n import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    enabled_word,
    language_display_name,
    language_options,
    normalize_language,
    on_off_label,
    state_label,
    translate,
)
from platforms import (
    PLATFORM_CHZZK,
    PLATFORM_TWITCASTING,
    channel_platform,
    fetch_twitcasting_channel,
    find_channel,
    parse_channel_input,
    platform_tag,
)
from recording_options import (
    DIRECT_QUALITIES,
    H264_ENCODERS,
    normalize_quality,
    normalize_split_mode,
    normalize_split_size_mb,
)


def print_preset_help(encoder, t):
    help_keys = {
        "libx265": "settings.preset_help_x265",
        "hevc_nvenc": "settings.preset_help_hevc_nvenc",
        "hevc_qsv": "settings.preset_help_qsv",
        "hevc_amf": "settings.preset_help_hevc_amf",
        "libsvtav1": "settings.preset_help_svtav1",
        "libaom-av1": "settings.preset_help_libaom",
        "av1_nvenc": "settings.preset_help_av1_nvenc",
        "av1_qsv": "settings.preset_help_qsv",
        "av1_amf": "settings.preset_help_av1_amf",
    }
    key = help_keys.get(encoder)
    if key is None:
        print(t("settings.preset_unsupported", encoder=encoder))
        return False
    print(t(key))
    return True


def create_output_directory(output_dir):
    expanded_path = os.path.expanduser(output_dir)
    if not os.path.isabs(expanded_path):
        expanded_path = os.path.join(script_directory, expanded_path)
    try:
        os.makedirs(expanded_path, exist_ok=True)
    except OSError as error:
        print(t("settings.output_dir_create_error", error=error))
        return False
    return True


# Initialized by main() only.
config = deepcopy(default_config)
_store = None


def save_config(value):
    try:
        _store.save(value)
    except (ConfigError, OSError) as error:
        print(t("settings.config_save_error", error=error))
        raise SystemExit(1) from error


def current_language():
    return normalize_language(config.get("language"))


def t(key, **kwargs):
    return translate(current_language(), key, **kwargs)


def try_again():
    print(t("settings.try_again"))


def print_codec_settings(codec, settings):
    print("\n" + t("settings.codec_title", codec=codec))
    print(
        t("settings.status", status=state_label(current_language(), settings["enable"]))
    )
    print(t("settings.encoder", encoder=settings.get("encoder", "libx265")))
    print(t("settings.target_bitrate", bitrate=settings["bitrate"]))
    print(t("settings.max_bitrate", bitrate=settings["max_bitrate"]))
    print(t("settings.preset", preset=settings["preset"]))
    print("-" * 30)


def print_language_menu():
    print("\n" + t("settings.language_title"))
    print(
        t(
            "settings.current_language",
            language=language_display_name(current_language()),
        )
    )
    for idx, (code, name) in enumerate(language_options(), start=1):
        print(f"{idx}. {name} ({code})")


def collect_cli_cookies(browser, language=None, confirm=None, platform="chzzk"):
    from browser_login import collect_browser_cookies

    prompt = translate(language or current_language(), "settings.browser_login_wait")
    return collect_browser_cookies(
        browser,
        lambda driver: (confirm or input)(prompt),
        platform=platform,
    )


def import_cookies_from_browser(browser, platform="chzzk"):
    required_names = (
        TWITCASTING_COOKIE_NAMES if platform == PLATFORM_TWITCASTING else AUTH_COOKIE_NAMES
    )
    config_key = (
        "twitcasting_cookies" if platform == PLATFORM_TWITCASTING else "cookies"
    )
    try:
        browser_cookies = collect_cli_cookies(browser, platform=platform)
        missing = [name for name in required_names if not browser_cookies.get(name)]
        if missing:
            print(t("settings.browser_cookies_missing", cookies=", ".join(missing)))
            return False
        config[config_key] = {name: browser_cookies[name] for name in required_names}
        save_config(config)
        print(t("settings.browser_cookies_saved"))
        return True
    except Exception as error:
        # Selenium exceptions may contain authenticated URLs; expose no values.
        print(t("settings.browser_login_error", error=type(error).__name__))
        return False


def select_language(value):
    text = value.strip()
    options = language_options()
    if text.isdigit():
        index = int(text) - 1
        if 0 <= index < len(options):
            return options[index][0]
        return None
    if text in SUPPORTED_LANGUAGES:
        return text
    normalized = normalize_language(text)
    if normalized != DEFAULT_LANGUAGE or text.lower() in {
        "ko",
        "kr",
        "kor",
        "korean",
        "한국어",
    }:
        return normalized
    return None


def print_duplicate_channel(channel):
    print(
        t(
            "settings.channel_already_registered",
            channel_id=channel["id"],
            name=channel["name"],
            output_dir=channel["output_dir"],
        )
    )


def choose_channel_by_search():
    keyword = str(input(t("settings.prompt_search_keyword"))).strip()
    if not keyword:
        print(t("settings.empty_search_keyword"))
        return None

    results, error = search_chzzk_channels(keyword, current_language())
    if error:
        print(t("settings.channel_search_failed", error=error))
        return None
    if not results:
        print(t("settings.no_search_results"))
        return None

    print(t("settings.channel_search_results"))
    for index, channel in enumerate(results, start=1):
        registered = find_channel(config["channels"], channel["id"], PLATFORM_CHZZK)
        status = t("settings.already_registered_marker") if registered else ""
        print(
            t(
                "settings.channel_search_result",
                index=index,
                name=channel["name"],
                channel_id=channel["id"],
                status=status,
            )
        )

    selection = str(input(t("settings.prompt_search_result"))).strip()
    if selection == "0":
        return None
    try:
        selected_index = int(selection)
    except ValueError:
        print(t("settings.invalid_channel_number"))
        return None
    if not 1 <= selected_index <= len(results):
        print(t("settings.invalid_channel_number"))
        return None
    selected = dict(results[selected_index - 1], platform=PLATFORM_CHZZK)

    duplicate = find_channel(config["channels"], selected["id"], PLATFORM_CHZZK)
    if duplicate:
        print_duplicate_channel(duplicate)
        return None
    return selected


def choose_channel_by_link_or_id():
    raw_input = str(input(t("settings.prompt_link_or_id"))).strip()
    parsed = parse_channel_input(raw_input)
    if parsed is None:
        print(t("settings.invalid_link_or_id"))
        return None
    platform_name, channel_id = parsed

    duplicate = find_channel(config["channels"], channel_id, platform_name)
    if duplicate:
        print_duplicate_channel(duplicate)
        return None

    print(t("settings.channel_lookup_in_progress"))
    if platform_name == PLATFORM_TWITCASTING:
        channel, error = fetch_twitcasting_channel(
            channel_id, current_language(), config.get("twitcasting_cookies")
        )
    else:
        channel, error = fetch_chzzk_channel(channel_id, current_language())
        if channel is not None:
            channel = dict(channel, platform=PLATFORM_CHZZK)
    if error or channel is None:
        print(t("settings.channel_lookup_failed", error=error or "unknown"))
        return None
    print(
        t(
            "settings.channel_lookup_result",
            channel_id=channel["id"],
            name=channel["name"],
        )
    )
    return channel


def choose_channel_by_id():
    return choose_channel_by_link_or_id()


def add_selected_channel(channel):
    platform_name = channel_platform(channel)
    channel_id = channel["id"]
    name = channel["name"]
    duplicate = find_channel(config["channels"], channel_id, platform_name)
    if duplicate:
        print_duplicate_channel(duplicate)
        return

    password = ""
    if platform_name == PLATFORM_TWITCASTING:
        password = sanitize_channel_password(
            input(t("settings.prompt_twitcasting_password"))
        )

    output_dir = FIXED_OUTPUT_DIR
    if not create_output_directory(output_dir):
        return

    current_count = len(config["channels"])
    used_identifiers = {item.get("identifier") for item in config["channels"]}
    identifier = normalize_channel_identifier(
        f"ch{current_count + 1}",
        current_count + 1,
        used_identifiers,
    )
    config["channels"].append(
        {
            "platform": platform_name,
            "id": channel_id,
            "name": name,
            "output_dir": output_dir,
            "password": password,
            "identifier": identifier,
            "active": "on",
        }
    )
    config["delays"][identifier] = current_count
    save_config(config)
    print(
        t(
            "settings.channel_added_unified",
            tag=platform_tag(platform_name),
            name=name,
            output_dir=output_dir,
        )
    )


def edit_quality(value):
    result = normalize_quality(value)
    mode = input(t("gui.cli_quality_prompt")).strip()
    if not mode:
        return result
    if mode not in ("best", "custom", *DIRECT_QUALITIES):
        raise ValueError(t("gui.invalid_quality"))
    result["mode"] = mode
    if mode == "custom":
        for key in ("width", "height"):
            text = input(t("gui." + key) + f" [{result[key]}]: ").strip()
            if text:
                result[key] = int(text)
    text = input(t("gui.fps") + f" [{result['fps']}], 0: ").strip()
    if text:
        result["fps"] = float(text)
    if normalize_quality(result) != result:
        raise ValueError(t("gui.invalid_quality"))
    return result


def edit_codec(kind):
    encoders = {
        "h264": H264_ENCODERS,
        "hevc": ALLOWED_ENCODERS,
        "av1": ALLOWED_AV1_ENCODERS,
    }[kind]
    label = {"h264": "H.264", "hevc": "HEVC (H.265)", "av1": "AV1"}[kind]
    while True:
        codec = config[kind + "_settings"]
        print_codec_settings(label, codec)
        keys = ("enabled", "encoder", "bitrate", "max_bitrate", "preset")
        print("\n".join(f"{i}. {t('gui.' + key)}" for i, key in enumerate(keys, 1)))
        print("0. " + t("gui.back"))
        choice = input(t("settings.prompt_choice")).strip()
        if choice == "1":
            codec["enable"] = not codec["enable"]
            if codec["enable"]:
                for other in ("h264", "hevc", "av1"):
                    if other != kind:
                        config[other + "_settings"]["enable"] = False
        elif choice == "2":
            print(", ".join(sorted(encoders)))
            encoder = input(t("settings.prompt_encoder")).strip()
            if encoder not in encoders:
                print(t("settings.invalid_encoder"))
                continue
            codec["encoder"] = encoder
            codec["preset"] = normalize_encoder_preset(encoder, None)
        elif choice in ("3", "4"):
            key = "bitrate" if choice == "3" else "max_bitrate"
            codec[key] = normalize_bitrate(input(t("gui." + key) + ": "), codec[key])
        elif choice == "5":
            presets = ENCODER_PRESETS.get(codec["encoder"])
            if not presets:
                print(t("settings.preset_unsupported", encoder=codec["encoder"]))
                continue
            print(", ".join(sorted(presets)))
            preset = input(t("settings.prompt_preset")).strip()
            if preset not in presets:
                print(t("settings.invalid_preset"))
                continue
            codec["preset"] = preset
        elif choice == "0":
            return
        else:
            try_again()
            continue
        save_config(config)


def prompt_split_size_mb():
    print(t("settings.choose_size_unit"))
    print(t("settings.unit_gb"))
    print(t("settings.unit_mb"))
    unit_choice = input(t("settings.prompt_choice")).strip()
    if unit_choice == "1":
        raw = input(t("settings.prompt_split_gb")).strip()
        try:
            gb_val = float(raw)
        except ValueError:
            print(t("settings.invalid_split_size"))
            return None
        if not math.isfinite(gb_val) or gb_val <= 0:
            print(t("settings.invalid_split_size"))
            return None
        size_mb = round(gb_val * 1000)
    elif unit_choice == "2":
        raw = input(t("settings.prompt_split_mb")).strip()
        try:
            size_mb = int(raw)
        except ValueError:
            print(t("settings.invalid_split_size"))
            return None
    else:
        try_again()
        return None

    if not MIN_RECORDING_SPLIT_SIZE_MB <= size_mb <= MAX_RECORDING_SPLIT_SIZE_MB:
        print(t("settings.invalid_split_size"))
        return None
    return size_mb


def edit_channel_recording():
    for index, channel in enumerate(config["channels"], 1):
        print(f"{index}. {platform_tag(channel_platform(channel))} {channel['name']}")
    try:
        index = int(input(t("gui.select_channel") + ": ")) - 1
        if not 0 <= index < len(config["channels"]):
            raise ValueError(t("settings.invalid_channel_number"))
        channel = deepcopy(config["channels"][index])
        split_mode_choice = input(t("settings.channel_split_prompt")).strip()
        if split_mode_choice == "-1":
            channel["recording_split_mode"] = None
            channel["recording_split_minutes"] = None
            channel["recording_split_size_mb"] = None
        elif split_mode_choice == "0":
            channel["recording_split_mode"] = "off"
        elif split_mode_choice == "1":
            size_mb = prompt_split_size_mb()
            if size_mb is None:
                return
            channel["recording_split_mode"] = "size"
            channel["recording_split_size_mb"] = size_mb
        elif split_mode_choice == "2":
            minutes = int(input(t("settings.channel_split_minutes_prompt")).strip())
            if not 1 <= minutes <= MAX_RECORDING_SPLIT_MINUTES:
                raise ValueError(t("settings.invalid_number"))
            channel["recording_split_mode"] = "time"
            channel["recording_split_minutes"] = minutes
        else:
            raise ValueError(t("settings.invalid_number"))

        inherit = input(t("gui.cli_quality_inherit")).strip()
        if inherit == "1":
            channel["quality_settings"] = None
        elif inherit == "2":
            channel["quality_settings"] = edit_quality(
                channel.get("quality_settings") or config["quality_settings"]
            )
        else:
            raise ValueError(t("settings.invalid_number"))
        if channel_platform(channel) == PLATFORM_CHZZK:
            previous_hour = input(t("gui.cli_previous_hour_channel")).strip()
            if previous_hour not in {"1", "2", "3"}:
                raise ValueError(t("settings.invalid_number"))
            channel["record_previous_hour"] = {"1": None, "2": True, "3": False}[previous_hour]
        config["channels"][index] = channel
        save_config(config)
    except ValueError:
        print(t("gui.invalid_quality"))


def edit_channel_password():
    tc_channels = [
        (idx, ch)
        for idx, ch in enumerate(config["channels"])
        if channel_platform(ch) == PLATFORM_TWITCASTING
    ]
    if not tc_channels:
        print(t("settings.no_twitcasting_channels"))
        return

    for num, (_, channel) in enumerate(tc_channels, start=1):
        marker = (
            t("settings.password_set_marker")
            if channel.get("password")
            else t("settings.password_unset_marker")
        )
        print(f"{num}. {channel['name']} ({channel['id']}) {marker}")

    raw_choice = input(t("settings.prompt_select_password_channel")).strip()
    if raw_choice == "0":
        return
    try:
        sel = int(raw_choice)
    except ValueError:
        print(t("settings.invalid_channel_number"))
        return
    if not 1 <= sel <= len(tc_channels):
        print(t("settings.invalid_channel_number"))
        return

    orig_idx, target = tc_channels[sel - 1]
    new_pw = sanitize_channel_password(input(t("settings.prompt_new_channel_password")))
    config["channels"][orig_idx]["password"] = new_pw
    save_config(config)
    if new_pw:
        print(t("settings.channel_password_saved", name=target["name"]))
    else:
        print(t("settings.channel_password_cleared", name=target["name"]))


def edit_channels():
    while True:
        print(t("gui.cli_channel_menu"))
        choice1 = str(input(t("settings.prompt_choice"))).strip()
        if choice1 == "1":
            print(t("gui.cli_add_menu"))
            add_choice = str(input(t("settings.prompt_choice"))).strip()
            if add_choice == "1":
                selected_channel = choose_channel_by_search()
            elif add_choice == "2":
                selected_channel = choose_channel_by_link_or_id()
            elif add_choice == "0":
                continue
            else:
                try_again()
                continue

            if selected_channel is not None:
                add_selected_channel(selected_channel)

        elif choice1 == "2":
            if not config["channels"]:
                print(t("settings.no_channels_delete"))
                continue

            print(t("settings.current_channel_list"))
            for idx, channel in enumerate(config["channels"], start=1):
                print(
                    t(
                        "settings.channel_list_item",
                        idx=idx,
                        channel_id=channel["id"],
                        name=f"{platform_tag(channel_platform(channel))} {channel['name']}",
                    )
                )

            try:
                idx_to_del = int(input(t("settings.prompt_delete_channel"))) - 1
                if 0 <= idx_to_del < len(config["channels"]):
                    deleted_channel = config["channels"].pop(idx_to_del)
                    print(
                        t(
                            "settings.deleted_channel",
                            channel_id=deleted_channel["id"],
                            name=deleted_channel["name"],
                        )
                    )

                    config["delays"].pop(deleted_channel["identifier"], None)
                    save_config(config)
                    print(t("settings.channel_deleted"))
                else:
                    print(t("settings.invalid_channel_number"))
            except ValueError:
                print(t("settings.invalid_number"))

        elif choice1 == "3":
            if not config["channels"]:
                print(t("settings.no_channels_toggle"))
                continue

            print(t("settings.current_channel_list"))
            for idx, channel in enumerate(config["channels"], start=1):
                status = on_off_label(
                    current_language(), channel.get("active", "on") == "on"
                )
                print(
                    t(
                        "settings.channel_list_item_status",
                        idx=idx,
                        channel_id=channel["id"],
                        name=f"{platform_tag(channel_platform(channel))} {channel['name']}",
                        status=status,
                    )
                )

            try:
                idx_to_toggle = int(input(t("settings.prompt_toggle_channel"))) - 1
                if 0 <= idx_to_toggle < len(config["channels"]):
                    channel = config["channels"][idx_to_toggle]
                    current_state = channel.get("active", "on")
                    channel["active"] = "off" if current_state == "on" else "on"
                    status = on_off_label(current_language(), current_state != "on")
                    print(
                        t(
                            "settings.channel_status_changed",
                            name=channel["name"],
                            status=status,
                        )
                    )
                    save_config(config)
                else:
                    print(t("settings.invalid_channel_number"))
            except ValueError:
                print(t("settings.invalid_number"))

        elif choice1 == "0":
            break
        elif choice1 == "4":
            if not config["channels"]:
                print(t("settings.no_channels_toggle"))
                continue
            edit_channel_recording()
        elif choice1 == "5":
            edit_channel_password()
        else:
            try_again()


def edit_check_intervals():
    while True:
        normal_seconds = config.get("timeout", DEFAULT_RESCAN_INTERVAL_SECONDS)
        error_seconds = config.get("error_timeout", DEFAULT_ERROR_RESCAN_INTERVAL_SECONDS)
        print(
            "\n"
            + t(
                "settings.check_interval_menu",
                normal_seconds=normal_seconds,
                error_seconds=error_seconds,
            )
        )
        sub_choice = str(input(t("settings.prompt_choice"))).strip()
        if sub_choice == "1":
            print(t("settings.current_timeout", seconds=normal_seconds))
            new_timeout = clamp_int(
                input(t("settings.prompt_timeout")),
                DEFAULT_RESCAN_INTERVAL_SECONDS,
                MIN_RESCAN_INTERVAL_SECONDS,
                MAX_RESCAN_INTERVAL_SECONDS,
            )
            config["timeout"] = new_timeout
            save_config(config)
            print(t("settings.timeout_changed"))
        elif sub_choice == "2":
            print(t("settings.current_error_timeout", seconds=error_seconds))
            new_error_timeout = clamp_int(
                input(t("settings.prompt_error_timeout")),
                DEFAULT_ERROR_RESCAN_INTERVAL_SECONDS,
                MIN_ERROR_RESCAN_INTERVAL_SECONDS,
                MAX_ERROR_RESCAN_INTERVAL_SECONDS,
            )
            config["error_timeout"] = new_error_timeout
            save_config(config)
            print(t("settings.error_timeout_changed", seconds=new_error_timeout))
        elif sub_choice == "0":
            break
        else:
            try_again()


def edit_recording():
    while True:
        print(t("gui.cli_recording_menu"))
        choice2 = str(input(t("settings.prompt_choice"))).strip()

        if choice2 == "1":
            print(
                t(
                    "settings.current_threads",
                    count=config.get("stream_segment_threads", 4),
                )
            )
            print(t("settings.thread_recommendation"))
            new_threads = clamp_int(input(t("settings.prompt_threads")), 4, 1, 16)
            config["stream_segment_threads"] = new_threads
            save_config(config)
            print(t("settings.threads_changed"))

        elif choice2 == "2":
            edit_check_intervals()

        elif choice2 == "3":
            current_format = config.get("output_format", DEFAULT_OUTPUT_FORMAT)
            print(t("settings.current_output_format", format=current_format))
            print(t("settings.available_formats"))
            new_format = normalize_output_format(
                input(t("settings.prompt_output_format"))
            )
            config["output_format"] = new_format
            save_config(config)
            print(t("settings.output_format_changed", format=new_format))

        elif choice2 == "4":
            current_mode = normalize_split_mode(
                config.get("recording_split_mode"), DEFAULT_RECORDING_SPLIT_MODE
            )
            current_split = clamp_int(
                config.get("recording_split_minutes"),
                DEFAULT_RECORDING_SPLIT_MINUTES,
                0,
                MAX_RECORDING_SPLIT_MINUTES,
            )
            current_size_mb = normalize_split_size_mb(
                config.get("recording_split_size_mb"), DEFAULT_RECORDING_SPLIT_SIZE_MB
            )
            if current_mode == "size":
                print(
                    t(
                        "settings.current_split_size",
                        size=format_split_size(current_size_mb, current_language()),
                        binary_size=format_windows_split_size(current_size_mb),
                    )
                )
            elif current_mode == "time" and current_split > 0:
                print(
                    t(
                        "settings.current_split",
                        interval=format_split_interval(current_split, current_language()),
                    )
                )
            else:
                print(t("settings.current_split_off"))

            print(t("settings.choose_split_mode"))
            print(t("settings.split_mode_size"))
            print(t("settings.split_mode_time"))
            print(t("settings.split_mode_off"))
            mode_choice = input(t("settings.prompt_choice")).strip()

            if mode_choice == "1":
                size_mb = prompt_split_size_mb()
                if size_mb is None:
                    continue
                config["recording_split_mode"] = "size"
                config["recording_split_size_mb"] = size_mb
                save_config(config)
                print(
                    t(
                        "settings.split_size_changed",
                        size=format_split_size(size_mb, current_language()),
                    )
                )
            elif mode_choice == "2":
                print(t("settings.choose_split_unit"))
                print(t("settings.unit_hours"))
                print(t("settings.unit_minutes"))
                unit_choice = input(t("settings.prompt_choice")).strip()
                if unit_choice == "1":
                    split_hours = clamp_int(
                        input(t("settings.prompt_split_hours")),
                        0,
                        1,
                        MAX_RECORDING_SPLIT_MINUTES // 60,
                    )
                    new_split = split_hours * 60
                elif unit_choice == "2":
                    new_split = clamp_int(
                        input(t("settings.prompt_split_minutes")),
                        0,
                        1,
                        MAX_RECORDING_SPLIT_MINUTES,
                    )
                else:
                    try_again()
                    continue
                if new_split <= 0:
                    try_again()
                    continue
                config["recording_split_mode"] = "time"
                config["recording_split_minutes"] = new_split
                save_config(config)
                print(
                    t(
                        "settings.split_changed",
                        interval=format_split_interval(new_split, current_language()),
                    )
                )
            elif mode_choice == "3":
                config["recording_split_mode"] = "off"
                save_config(config)
                print(t("settings.split_disabled"))
            else:
                try_again()
                continue

        elif choice2 == "5":
            edit_global_quality()
        elif choice2 == "6":
            print(t("gui.previous_hour_help"))
            value = input(t("gui.cli_previous_hour_global")).strip()
            if value not in {"1", "2"}:
                try_again()
                continue
            config["record_previous_hour"] = value == "1"
            save_config(config)
        elif choice2 == "0":
            break
        else:
            try_again()


def _edit_platform_auth(platform_name):
    is_tc = platform_name == PLATFORM_TWITCASTING
    required_names = TWITCASTING_COOKIE_NAMES if is_tc else AUTH_COOKIE_NAMES
    config_key = "twitcasting_cookies" if is_tc else "cookies"
    title_key = (
        "settings.twitcasting_cookie_title" if is_tc else "settings.cookie_title"
    )
    while True:
        cookie_dict = config.setdefault(
            config_key, {name: "" for name in required_names}
        )
        has_cookies = all(cookie_dict.get(name) for name in required_names)
        print("\n" + t(title_key))
        print(
            t(
                "settings.cookie_status",
                status=state_label(current_language(), has_cookies),
            )
        )
        print(t("gui.cli_auth_menu"))
        cookie_choice = str(input(t("settings.prompt_choice"))).strip()

        if cookie_choice == "1":
            print(t("gui.cli_browser_menu"))
            browser_choice = str(input(t("settings.prompt_choice"))).strip()
            browser_option = BROWSER_LOGIN_OPTIONS.get(browser_choice)
            if browser_option is None:
                if browser_choice != "0":
                    try_again()
                continue

            browser, browser_name = browser_option
            print(
                t(
                    "settings.browser_login_notice",
                    browser=browser_name,
                )
            )
            import_cookies_from_browser(browser, platform=platform_name)

        elif cookie_choice == "2":
            if is_tc:
                tc_id = sanitize_cookie(input(t("settings.prompt_tc_id")))
                tc_ss = sanitize_cookie(input(t("settings.prompt_tc_ss")))
                config["twitcasting_cookies"] = {"tc_id": tc_id, "tc_ss": tc_ss}
                save_config(config)
                print(t("settings.tc_cookies_saved"))
            else:
                ses = sanitize_cookie(input(t("settings.prompt_ses")))
                aut = sanitize_cookie(input(t("settings.prompt_aut")))
                config["cookies"]["NID_SES"] = ses
                config["cookies"]["NID_AUT"] = aut
                save_config(config)
                print(t("settings.cookies_saved"))

        elif cookie_choice == "3":
            config[config_key] = {name: "" for name in required_names}
            save_config(config)
            print(
                t("settings.tc_cookies_deleted" if is_tc else "settings.cookies_deleted")
            )

        elif cookie_choice == "0":
            break
        else:
            try_again()


def edit_auth():
    while True:
        print("\n" + t("settings.cli_auth_platform_menu"))
        choice = str(input(t("settings.prompt_choice"))).strip()
        if choice == "1":
            _edit_platform_auth(PLATFORM_CHZZK)
        elif choice == "2":
            _edit_platform_auth(PLATFORM_TWITCASTING)
        elif choice == "0":
            break
        else:
            try_again()


def edit_network():
    while True:
        dns_settings = config["dns_settings"]
        print("\n" + t("settings.dns_title"))
        print(
            t(
                "settings.status",
                status=state_label(current_language(), dns_settings["enable"]),
            )
        )
        print(t("settings.doh_url", url=dns_settings["doh_url"]))
        print("-" * 30)
        print(t("gui.cli_network_menu"))

        choice6 = str(input(t("settings.prompt_choice"))).strip()

        if choice6 == "1":
            dns_settings["enable"] = not dns_settings["enable"]
            save_config(config)
            print(
                t(
                    "settings.dns_toggled",
                    state=enabled_word(current_language(), dns_settings["enable"]),
                )
            )

        elif choice6 == "2":
            new_url = normalize_doh_url(input(t("settings.prompt_doh_url")))
            dns_settings["doh_url"] = new_url
            save_config(config)
            print(t("settings.doh_url_changed", url=new_url))

        elif choice6 == "3":
            dns_settings["doh_url"] = DEFAULT_DOH_URL
            save_config(config)
            print(t("settings.doh_url_reset", url=DEFAULT_DOH_URL))

        elif choice6 == "0":
            break
        else:
            try_again()


def edit_global_quality():
    try:
        config["quality_settings"] = edit_quality(config["quality_settings"])
        save_config(config)
    except ValueError:
        print(t("gui.invalid_quality"))


def edit_encoding():
    while True:
        print(t("gui.cli_encoding_menu"))
        choice = input(t("settings.prompt_choice")).strip()
        if choice == "0":
            return
        codec = {"1": "h264", "2": "hevc", "3": "av1"}.get(choice)
        if codec:
            edit_codec(codec)
        else:
            try_again()


def edit_app():
    while True:
        print(t("gui.cli_app_menu"))
        choice = input(t("settings.prompt_choice")).strip()
        if choice == "0":
            return
        if choice == "1":
            print_language_menu()
            selected = select_language(input(t("settings.prompt_language")))
            if selected is None:
                print(t("settings.invalid_language"))
                continue
            config["language"] = selected
        elif choice == "2":
            config["log_enabled"] = not config["log_enabled"]
            print(
                t(
                    "settings.logging_toggled",
                    state=enabled_word(current_language(), config["log_enabled"]),
                )
            )
        else:
            try_again()
            continue
        save_config(config)


def main():
    global config, _store
    _store = ConfigStore(notify=print)
    try:
        config = _store.load()
    except (ConfigError, OSError) as error:
        print(translate(DEFAULT_LANGUAGE, "settings.config_read_error", error=error))
        return 1
    actions = {
        "1": edit_channels,
        "2": edit_recording,
        "3": edit_encoding,
        "4": edit_auth,
        "5": edit_network,
        "6": edit_app,
    }
    while True:
        print(t("settings.main_title"))
        print(t("gui.cli_main_menu"))
        try:
            choice = input(t("settings.prompt_choice")).strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        if choice == "0":
            print(t("settings.exiting"))
            return 0
        action = actions.get(choice)
        if action:
            try:
                action()
            except (EOFError, KeyboardInterrupt):
                return 0
        else:
            try_again()


if __name__ == "__main__":
    raise SystemExit(main())
