"""Independent recording metadata and conservative matching for public audio sources."""
import asyncio
import csv
import io
import json
import re
import time
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp

MB_API = "https://musicbrainz.org/ws/2/"
MBID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)
ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}\d{7}")
MAX_PLAYLIST = 25
MAX_CSV_BYTES = 64_000


def normalize(text):
    text = unicodedata.normalize("NFKD", str(text).casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in text if not unicodedata.combining(c))))


def title_key(title):
    # Featured credits are sometimes stored in the title instead of artist credits.
    # Preserve all version labels (live, remix, acoustic, sped up, etc.).
    return normalize(re.sub(r"\s*[\[(]?\b(?:feat\.?|ft\.?|featuring)\s+.*$", "", title, flags=re.I))


@dataclass(frozen=True)
class Recording:
    title: str
    artist: str
    duration: int | None = None
    isrcs: tuple[str, ...] = ()

    @property
    def query(self):
        return f"{self.title} by {self.artist}"

    def matches(self, track):
        if title_key(track.title) != title_key(self.title):
            return False
        if normalize(track.author) != normalize(self.artist):
            return False
        actual_isrc = re.sub(r"[^A-Z0-9]", "", str(getattr(track, "isrc", "") or "").upper())
        if self.isrcs and actual_isrc and actual_isrc not in self.isrcs:
            return False
        if self.duration is not None:
            actual = getattr(track, "duration", 0)
            if not actual or abs(self.duration - actual) > max(4000, min(8000, self.duration * .025)):
                return False
        return not getattr(track, "is_stream", False)


def requested_recording(query):
    parts = re.split(r"\s+by\s+", query.strip(), maxsplit=1, flags=re.I)
    if len(parts) == 2 and all(normalize(part) for part in parts):
        return Recording(parts[0], parts[1])
    return None


def choose_matches(tracks, recording):
    if not recording:
        return tracks
    matches = [track for track in tracks if recording.matches(track)]
    if recording.duration is not None:
        matches.sort(key=lambda track: abs(track.duration - recording.duration))
    return matches


class MusicBrainz:
    """Bounded, rate-limited lookups of open MusicBrainz metadata, not media."""
    def __init__(self):
        self.lock = asyncio.Lock()
        self.last_call = 0.0
        self.cache = {}

    async def get(self, resource, params):
        async with self.lock:
            await asyncio.sleep(max(0, 1.1 - (time.monotonic() - self.last_call)))
            self.last_call = time.monotonic()
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12), trust_env=False,
                headers={"User-Agent": "RockstarMusic/2.0 (https://github.com/Chrucules/Rockstar)"}) as client:
                async with client.get(MB_API + resource, params={**params, "fmt": "json"}, allow_redirects=False) as resp:
                    if resp.status == 404:
                        return {}
                    if resp.status != 200:
                        raise RuntimeError(f"MusicBrainz HTTP {resp.status}")
                    body = bytearray()
                    async for chunk in resp.content.iter_chunked(16384):
                        body.extend(chunk)
                        if len(body) > 2_000_000:
                            raise RuntimeError("Metadata response too large")
                    return json.loads(body)

    async def identify(self, link):
        # Only already-canonicalized provider links are used as *query parameters*.
        # Never fetch the supplied media URL, and never pass it to the audio decoder.
        u = urlsplit(link)
        if not ((u.hostname == "open.spotify.com" and re.fullmatch(r"/track/[A-Za-z0-9]{22}", u.path))
                or (u.hostname == "www.youtube.com" and u.path == "/watch" and re.fullmatch(r"v=[A-Za-z0-9_-]{11}", u.query))):
            raise ValueError("Use a single Spotify track or YouTube video link.")
        if u.scheme != "https" or u.username or u.password or u.port not in (None, 443):
            raise ValueError("Use a valid music link.")
        cached = self.cache.get(link)
        if cached and time.monotonic() - cached[0] < 3600:
            return cached[1]
        data = await self.get("url", {"resource": link, "inc": "recording-rels"})
        ids = {rel["recording"]["id"] for rel in data.get("relations", []) if isinstance(rel.get("recording"), dict)
               and isinstance(rel["recording"].get("id"), str) and MBID.fullmatch(rel["recording"]["id"])}
        if len(ids) != 1:
            return None
        row = await self.get("recording/" + ids.pop(), {"inc": "artist-credits+isrcs"})
        credits = row.get("artist-credit", [])
        artist = credits[0].get("name") if credits and isinstance(credits[0], dict) else None
        title, length = row.get("title"), row.get("length")
        if not isinstance(title, str) or not isinstance(artist, str) or not title_key(title) or not normalize(artist):
            return None
        # Refuse a metadata match without a known length rather than guessing versions.
        if type(length) is not int or length <= 0:
            return None
        isrcs = tuple(code for code in row.get("isrcs", []) if isinstance(code, str) and ISRC.fullmatch(code))
        result = Recording(title, artist, length, isrcs)
        if len(self.cache) >= 500:
            self.cache.pop(next(iter(self.cache)))
        self.cache[link] = (time.monotonic(), result)
        return result


def parse_playlist(raw):
    """Read user-supplied song titles/artists, not a service API or media URLs."""
    if len(raw) > MAX_CSV_BYTES:
        raise ValueError("Playlist CSV is too large (64 KB maximum).")
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
        headers = set(reader.fieldnames or [])
        if not {"title", "artist"} <= headers:
            raise ValueError("CSV must contain title,artist columns (optional duration_ms,isrc).")
        recordings = []
        for row in reader:
            if len(recordings) == MAX_PLAYLIST:
                raise ValueError(f"Import up to {MAX_PLAYLIST} songs at a time.")
            title, artist = ((row.get(k) or "").strip() for k in ("title", "artist"))
            if not (title and artist and len(title) <= 200 and len(artist) <= 120) or any(
                "://" in col or any(ord(c) < 32 for c in col) for col in (title, artist)):
                raise ValueError("Each playlist row needs a valid title and artist.")
            length = (row.get("duration_ms") or "").strip()
            if length and (not length.isascii() or not length.isdecimal() or len(length) > 8 or not 0 < int(length) <= 14400000):
                raise ValueError("duration_ms must be a positive number of milliseconds.")
            isrc = (row.get("isrc") or "").strip().upper().replace("-", "")
            if isrc and not ISRC.fullmatch(isrc):
                raise ValueError("Invalid ISRC in playlist.")
            recordings.append(Recording(title, artist, int(length) if length else None, (isrc,) if isrc else ()))
        if not recordings:
            raise ValueError("The playlist is empty.")
        return recordings
    except (UnicodeError, csv.Error):
        raise ValueError("Upload a UTF-8 playlist CSV.") from None
