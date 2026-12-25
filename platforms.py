"""Platform abstraction for CHZZK and TwitCasting channels and metadata."""

import html
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlparse
from urllib.request import Request, urlopen

from config_store import (
    CONTROL_CHARS,
    TWITCASTING_COOKIE_NAMES,
    is_valid_channel_id,
    sanitize_cookie,
)
from i18n import translate

PLATFORM_CHZZK = "chzzk"
PLATFORM_TWITCASTING = "twitcasting"
PLATFORM_TAGS = {
    PLATFORM_CHZZK: "[Chzzk]",
    PLATFORM_TWITCASTING: "[Twitcast]",
}
TWITCASTING_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
TWITCASTING_TIMEOUT_SECONDS = 10
_CHZZK_HEX_ID = re.compile(r"^[0-9a-f]{32}$")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


def channel_platform(channel):
    """Return normalized platform identifier for a channel dictionary."""
    platform = str((channel or {}).get("platform") or PLATFORM_CHZZK).strip().lower()
    return platform if platform in PLATFORM_TAGS else PLATFORM_CHZZK


def platform_tag(platform):
    """Return filename tag for the given platform."""
    return PLATFORM_TAGS.get(platform, PLATFORM_TAGS[PLATFORM_CHZZK])


def channel_key(platform, channel_id):
    """Return cross-platform unique dictionary key."""
    return f"{platform}:{channel_id}"


def find_channel(channels, channel_id, platform=PLATFORM_CHZZK):
    """Find a registered channel matching both platform and ID."""
    return next(
        (
            channel
            for channel in channels
            if channel_platform(channel) == platform and channel.get("id") == channel_id
        ),
        None,
    )


def twitcasting_cookie_header(cookies):
    """Build Cookie header string using only TwitCasting session cookies."""
    if not isinstance(cookies, dict):
        return ""
    pairs = []
    for name in TWITCASTING_COOKIE_NAMES:
        value = sanitize_cookie(cookies.get(name, ""))
        if value:
            pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def parse_channel_input(raw_text):
    """Parse a CHZZK/TwitCasting URL or raw ID into (platform, channel_id)."""
    text = CONTROL_CHARS.sub("", str(raw_text or "")).strip()
    if not text:
        return None

    looks_like_url = (
        bool(_SCHEME_RE.match(text))
        or "chzzk.naver.com" in text.lower()
        or "twitcasting.tv" in text.lower()
    )
    if looks_like_url:
        url_text = text if _SCHEME_RE.match(text) else f"https://{text}"
        try:
            parsed = urlparse(url_text)
        except ValueError:
            return None
        if parsed.scheme not in {"http", "https"}:
            return None
        host = (parsed.hostname or "").lower()
        segments = [
            unquote(seg).strip() for seg in parsed.path.split("/") if seg.strip()
        ]
        if host in {"chzzk.naver.com", "m.chzzk.naver.com"}:
            if len(segments) >= 2 and segments[0].lower() == "live":
                candidate = segments[1]
            elif len(segments) >= 1:
                candidate = segments[0]
            else:
                return None
            if is_valid_channel_id(PLATFORM_CHZZK, candidate):
                return PLATFORM_CHZZK, candidate
            return None

        if host == "twitcasting.tv" or host.endswith(".twitcasting.tv"):
            if not segments:
                return None
            candidate = segments[0].lstrip("@")
            if is_valid_channel_id(PLATFORM_TWITCASTING, candidate):
                return PLATFORM_TWITCASTING, candidate
            return None
        return None

    candidate = text.lstrip("@")
    if _CHZZK_HEX_ID.fullmatch(candidate) and is_valid_channel_id(
        PLATFORM_CHZZK, candidate
    ):
        return PLATFORM_CHZZK, candidate
    if is_valid_channel_id(PLATFORM_TWITCASTING, candidate):
        return PLATFORM_TWITCASTING, candidate
    return None


def _extract_meta_content(html_text, prop):
    patterns = (
        rf'<meta[^>]+property=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']*)["\']',
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+property=["\']{re.escape(prop)}["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, html_text, re.IGNORECASE)
        if match:
            return html.unescape(CONTROL_CHARS.sub("", match.group(1))).strip()
    return ""


def parse_twitcasting_page_metadata(html_text, fallback_name=""):
    """Extract display name, deduplicated title, and secret-word status."""
    display_name = ""
    display_name_found = False
    for pattern in (
        r'class=["\'][^"\']*\btw-user-nav2?-name\b[^"\']*["\'][^>]*>([^<]+)',
        r"<title>\s*(.*?)\s*\(@[^)]+\)",
    ):
        match = re.search(pattern, html_text, re.IGNORECASE | re.DOTALL)
        if match:
            cleaned = html.unescape(CONTROL_CHARS.sub("", match.group(1))).strip()
            if cleaned:
                display_name = cleaned
                display_name_found = True
                break
    if not display_name:
        display_name = str(fallback_name or "").strip()

    title = _extract_meta_content(html_text, "og:title")
    lowered_title = title.casefold()
    if (
        not title
        or (display_name and lowered_title == display_name.casefold())
        or (fallback_name and lowered_title == str(fallback_name).strip().casefold())
    ):
        title = ""

    password_required = bool(
        re.search(
            r'name=["\']word["\']|tw-secret|secret_word|合言葉を入力|秘密の配信',
            html_text,
            re.IGNORECASE,
        )
    )
    return {
        "display_name": display_name,
        "display_name_found": display_name_found,
        "title": title,
        "password_required": password_required,
    }


def fetch_twitcasting_channel(channel_id, language, cookies=None):
    """Fetch TwitCasting channel existence and display name."""
    if not is_valid_channel_id(PLATFORM_TWITCASTING, channel_id):
        return None, translate(language, "settings.invalid_channel_id")

    encoded_id = quote(channel_id, safe=":")
    headers = {
        "User-Agent": TWITCASTING_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ja,ko;q=0.9,en;q=0.8",
    }
    cookie_header = twitcasting_cookie_header(cookies)
    if cookie_header:
        headers["Cookie"] = cookie_header

    request = Request(f"https://twitcasting.tv/{encoded_id}", headers=headers)
    try:
        with urlopen(request, timeout=TWITCASTING_TIMEOUT_SECONDS) as response:
            body = response.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
    except HTTPError as error:
        if error.code == 404:
            return None, translate(language, "settings.twitcasting_channel_not_found")
        return None, f"HTTP {error.code}"
    except (URLError, TimeoutError, OSError, UnicodeError) as error:
        message = str(error).strip().splitlines()[0] or type(error).__name__
        return None, message

    meta = parse_twitcasting_page_metadata(body, fallback_name=channel_id)
    return {
        "platform": PLATFORM_TWITCASTING,
        "id": channel_id,
        "name": meta["display_name"] or channel_id,
    }, None


def twitcasting_http_header_args(channel_id, cookies=None):
    """Return Streamlink --http-header arguments for TwitCasting only."""
    encoded_id = quote(str(channel_id), safe=":")
    headers = [
        f"User-Agent={TWITCASTING_USER_AGENT}",
        f"Referer=https://twitcasting.tv/{encoded_id}",
        "Origin=https://twitcasting.tv",
    ]
    cookie_header = twitcasting_cookie_header(cookies)
    if cookie_header:
        headers.append(f"Cookie={cookie_header}")
    args = []
    for header in headers:
        args.extend(["--http-header", header])
    return args


async def get_twitcasting_live_info(channel, tc_cookies, session):
    """Query TwitCasting streamserver.php and page metadata for live status."""
    channel_id = str(channel.get("id", "")).strip()
    if not is_valid_channel_id(PLATFORM_TWITCASTING, channel_id):
        return "", {}
    encoded_id = quote(channel_id, safe=":")
    headers = {
        "User-Agent": TWITCASTING_USER_AGENT,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": f"https://twitcasting.tv/{encoded_id}",
    }
    cookie_header = twitcasting_cookie_header(tc_cookies)
    if cookie_header:
        headers["Cookie"] = cookie_header

    url = (
        f"https://twitcasting.tv/streamserver.php"
        f"?target={quote(channel_id, safe='')}&mode=client&player=pc_web"
    )
    try:
        async with session.get(url, headers=headers) as response:
            response.raise_for_status()
            text = await response.text()
            data = json.loads(text)
    except Exception:
        return "", {}

    if not isinstance(data, dict):
        return "", {}
    movie = data.get("movie")
    if not isinstance(movie, dict) or movie.get("live") is not True or not movie.get("id"):
        return "CLOSE", {}

    live_id = str(movie["id"])
    has_streams = bool(
        (data.get("llfmp4") or {}).get("streams")
        or (data.get("tc-hls") or {}).get("streams")
    )

    title = ""
    channel_name = ""
    password_required = False
    try:
        page_headers = {
            "User-Agent": TWITCASTING_USER_AGENT,
            "Accept-Language": "ja,ko;q=0.9,en;q=0.8",
        }
        if cookie_header:
            page_headers["Cookie"] = cookie_header
        async with session.get(
            f"https://twitcasting.tv/{encoded_id}", headers=page_headers
        ) as page_resp:
            if page_resp.status == 200:
                html_text = await page_resp.text(errors="replace")
                meta = parse_twitcasting_page_metadata(
                    html_text, fallback_name=channel.get("name", channel_id)
                )
                title = meta["title"]
                password_required = meta["password_required"]
                if meta.get("display_name_found"):
                    channel_name = meta["display_name"]
    except Exception:
        pass

    return "OPEN", {
        "liveId": live_id,
        "liveTitle": title,
        "channelName": channel_name,
        "passwordRequired": password_required,
        "hasStreams": has_streams,
    }


def build_base_output_name(
    current_time_str, platform, channel_name, live_title, sanitize_fn
):
    """Build sanitized filename prefix with platform tag and deduplicated title."""
    safe_time = str(current_time_str).replace(":", "_")
    tag = platform_tag(platform)
    safe_channel = sanitize_fn(channel_name, fallback="channel")
    raw_title = str(live_title or "").strip()
    safe_title = sanitize_fn(raw_title, fallback="") if raw_title else ""

    if platform == PLATFORM_TWITCASTING:
        if not safe_title or safe_title.casefold() == safe_channel.casefold():
            return f"[{safe_time}] {tag} {safe_channel}"
        return f"[{safe_time}] {tag} {safe_channel} {safe_title}"

    if not safe_title:
        safe_title = "untitled"
    return f"[{safe_time}] {tag} {safe_channel} {safe_title}"
