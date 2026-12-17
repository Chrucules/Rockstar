"""Official music-service links; no audio extraction, scraping, or cross-service mirroring."""
from dataclasses import dataclass
import re
from urllib.parse import parse_qs, quote, urlencode, urlsplit

SPOTIFY_ID = re.compile(r"^[0-9A-Za-z]{22}$")
VIDEO_ID = re.compile(r"^[0-9A-Za-z_-]{11}$")
PLAYLIST_ID = re.compile(r"^[0-9A-Za-z_-]{2,100}$")
SPOTIFY_HOSTS = {"open.spotify.com"}
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}


@dataclass(frozen=True)
class ListenRequest:
    title: str
    kind: str
    spotify: str | None = None
    youtube: str | None = None

    @property
    def youtube_invite(self):
        return self.youtube is not None


def spotify_link(kind, ident):
    if kind not in {"track", "playlist", "album"} or not SPOTIFY_ID.fullmatch(ident):
        raise ValueError("Use a valid Spotify track, album, or playlist link.")
    return ListenRequest(f"Spotify {kind.title()}", kind, spotify=f"https://open.spotify.com/{kind}/{ident}")


def youtube_link(url):
    query = parse_qs(url.query)
    path = url.path.rstrip("/")
    vid = query.get("v", [""])[0]
    playlist = query.get("list", [""])[0]
    if url.hostname == "youtu.be":
        vid = path.removeprefix("/")
    elif path.startswith(("/shorts/", "/live/")):
        vid = path.split("/")[-1]
    elif path not in {"/watch", "/playlist"}:
        raise ValueError("Use a YouTube video or playlist link.")
    if vid and not VIDEO_ID.fullmatch(vid):
        raise ValueError("Invalid YouTube video link.")
    if playlist and not PLAYLIST_ID.fullmatch(playlist):
        raise ValueError("Invalid YouTube playlist link.")
    if vid:
        params = {"v": vid}
        if playlist:
            params["list"] = playlist
        return ListenRequest("YouTube Video" if not playlist else "YouTube Playlist", "video" if not playlist else "playlist",
            youtube="https://www.youtube.com/watch?" + urlencode(params))
    if playlist:
        return ListenRequest("YouTube Playlist", "playlist", youtube="https://www.youtube.com/playlist?" + urlencode({"list": playlist}))
    raise ValueError("Use a YouTube video or playlist link.")


def resolve_listen_request(query, source="auto"):
    """Return a request for Spotify/YouTube, or None for separate voice sources."""
    query = query.strip()
    if not query or len(query) > 500 or any(ord(c) < 32 for c in query):
        raise ValueError("Enter a song name or supported music link (up to 500 characters).")
    if query.lower().startswith("spotify:"):
        parts = query.split(":")
        if len(parts) != 3 or source not in {"auto", "spotify"}:
            raise ValueError("Choose Spotify for a Spotify link.")
        return spotify_link(parts[1], parts[2])

    parsed = None
    if "://" in query or query.lower().startswith(("https:", "http:")):
        try:
            parsed = urlsplit(query)
            host = parsed.hostname or ""
            if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443):
                raise ValueError()
        except ValueError:
            raise ValueError("Use a valid HTTPS music link.") from None
        if host in SPOTIFY_HOSTS:
            if source not in {"auto", "spotify"}:
                raise ValueError("Choose Spotify for a Spotify link.")
            parts = parsed.path.strip("/").split("/")
            if parts and re.fullmatch(r"intl-[a-z]{2,5}", parts[0]):
                parts = parts[1:]
            if len(parts) != 2:
                raise ValueError("Use a valid Spotify track, album, or playlist link.")
            return spotify_link(*parts)
        if host in YOUTUBE_HOSTS:
            if source not in {"auto", "youtube"}:
                raise ValueError("Choose YouTube for a YouTube link.")
            return youtube_link(parsed)
        if source in {"spotify", "youtube"}:
            raise ValueError("Use a link from the selected music provider.")
        return None

    if source not in {"auto", "spotify", "youtube"}:
        return None
    if query.lower().startswith(("file:", "ytsearch:", "scsearch:", "audsearch:")):
        raise ValueError("Enter a song name or official Spotify/YouTube link.")
    terms = re.sub(r"\s+by\s+", " ", query, count=1, flags=re.I)
    spotify = f"https://open.spotify.com/search/{quote(terms, safe='')}" if source in {"auto", "spotify"} else None
    youtube = "https://www.youtube.com/results?" + urlencode({"search_query": query}) if source in {"auto", "youtube"} else None
    return ListenRequest(query, "search", spotify, youtube)
