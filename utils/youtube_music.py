"""Single-video, owner-authorized YouTube playback experiment.

No account credentials, cookies, alternate endpoints, proxies, or automated
searches. A rejected request is a failure, not a reason to evade restrictions.
"""
import asyncio
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from importlib.util import find_spec
from urllib.parse import parse_qs, urlsplit

VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
MAX_SECONDS = 600
FORMAT = "bestaudio[ext=webm][protocol=https][acodec=opus]"
LOOKUP_TIMEOUT = 35


def canonical_video(url):
    """Accept only an exact public video URL, never arbitrary site or search input."""
    try:
        p = urlsplit(url.strip())
        if p.scheme != "https" or p.username or p.password or p.port not in (None, 443):
            raise ValueError()
        if p.hostname == "youtu.be":
            ident = p.path.removeprefix("/")
        elif p.hostname in {"youtube.com", "www.youtube.com", "m.youtube.com"} and p.path == "/watch":
            values = parse_qs(p.query).get("v", [])
            ident = values[0] if len(values) == 1 else ""
        else:
            raise ValueError()
        if not VIDEO_ID.fullmatch(ident):
            raise ValueError()
        return f"https://www.youtube.com/watch?v={ident}", ident
    except (ValueError, AttributeError):
        raise ValueError("Enter a single HTTPS YouTube video link, not a playlist or search.") from None


def is_media_url(url):
    try:
        p = urlsplit(url)
        return (p.scheme == "https" and not p.username and not p.password
                and p.port in (None, 443) and bool(p.hostname)
                and p.hostname.endswith(".googlevideo.com"))
    except (ValueError, TypeError):
        return False


def ready():
    return bool(find_spec("yt_dlp") and shutil.which("node") and shutil.which("ffmpeg"))


@dataclass
class YouTubeTestTrack:
    identifier: str
    title: str
    author: str
    duration: int
    uri: str
    media_url: str = field(repr=False)
    headers: dict = field(default_factory=dict, repr=False)
    requester: int = 0
    source_name: str = "youtube (test)"
    is_stream: bool = False


def track_from_result(data, uri, ident):
    if not isinstance(data, dict) or data.get("id") != ident:
        raise ValueError("YouTube did not return the requested video.")
    seconds = data.get("duration")
    if (data.get("availability") != "public" or data.get("is_live")
            or data.get("live_status") in {"is_live", "is_upcoming", "post_live"}
            or data.get("age_limit", 0) != 0
            or type(seconds) not in (int, float) or not 0 < seconds <= MAX_SECONDS):
        raise ValueError("The test accepts only public, unrestricted videos up to 10 minutes.")
    url = data.get("url")
    if (not is_media_url(url) or data.get("ext") != "webm"
            or data.get("acodec") != "opus" or data.get("vcodec") != "none"
            or data.get("protocol") != "https"):
        raise ValueError("YouTube did not return a compatible direct audio stream.")
    headers = {}
    raw_headers = data.get("http_headers") or {}
    if not isinstance(raw_headers, dict):
        raw_headers = {}
    for key, value in raw_headers.items():
        if key.lower() in {"user-agent", "referer", "origin", "accept", "accept-language"}:
            if isinstance(value, str) and len(value) < 1024 and not any(ord(c) < 32 for c in value):
                headers[key.lower()] = value
    return YouTubeTestTrack(ident, str(data.get("title") or "YouTube video")[:200],
        str(data.get("uploader") or data.get("channel") or "YouTube")[:120],
        int(seconds * 1000), uri, url, headers)


async def resolve_test_track(url):
    uri, ident = canonical_video(url)
    if not ready():
        raise ValueError("The YouTube test runtime is unavailable.")
    # Do not pass Discord credentials, database tokens, or proxy settings to
    # the subprocess. No shell, local configuration, or downloaded plugins.
    safe_env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "HOME", "SYSTEMROOT", "TMPDIR",
                                            "SSL_CERT_FILE", "SSL_CERT_DIR") if k in os.environ}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs",
        "--no-remote-components", "--no-cache-dir", "--no-js-runtimes", "--js-runtimes", "node",
        "--no-playlist", "--skip-download", "--dump-single-json", "--format", FORMAT,
        "--socket-timeout", "8", "--retries", "0", "--extractor-retries", "0",
        "--", uri, env=safe_env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        raw, diagnostic = await asyncio.wait_for(proc.communicate(), LOOKUP_TIMEOUT)
    except asyncio.TimeoutError:
        raise ValueError("YouTube's response timed out. No audio was queued.") from None
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
    if proc.returncode:
        message = diagnostic.decode("utf-8", "replace").lower()
        if "sign in" in message or "not a bot" in message or "403" in message:
            raise ValueError("YouTube rejected the unauthenticated request. No audio was queued.")
        if "requested format" in message or "no video formats" in message:
            raise ValueError("No compatible YouTube audio format was available.")
        raise ValueError("The YouTube media lookup failed. No audio was queued.")
    if len(raw) > 4_000_000:
        raise ValueError("YouTube returned too much metadata.")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ValueError("YouTube returned invalid metadata.") from None
    return track_from_result(data, uri, ident)
