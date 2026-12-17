"""Provider selection and recording resolution, independent of Discord commands."""
import logging
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import lavalink

from utils.audius_music import search_tracks, matches_query
from utils.music_links import resolve_listen_request
from utils.recording_match import choose_matches

log = logging.getLogger(__name__)


def source_query(query):
    """Accept a song search or an HTTPS link from a supported public source."""
    query = query.strip()
    if not query or len(query) > 500:
        raise ValueError("Enter a song name or supported link (up to 500 characters).")
    if any(ord(c) < 32 for c in query):
        raise ValueError("Enter a valid song name or link.")
    if "://" in query or query.lower().startswith(("http:", "https:", "file:", "scsearch:", "ytsearch:", "audsearch:")):
        try:
            url = urlsplit(query)
            host = (url.hostname or "").lower()
            allowed = (host in {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com", "audius.co", "www.audius.co"}
                       or host == "bandcamp.com" or host.endswith(".bandcamp.com"))
            if (url.scheme != "https" or not allowed or url.username or url.password
                    or url.port not in (None, 443) or not url.path.strip("/")):
                raise ValueError()
        except ValueError:
            raise ValueError("Use an Audius, SoundCloud or Bandcamp HTTPS link, or search by song name.") from None
        return query
    return "scsearch:" + query



@dataclass(frozen=True)
class PlayRequest:
    query: str
    source: str
    link: object | None = None
    recording: object | None = None


def prepare_request(query, source="auto"):
    link = resolve_listen_request(query, source)
    if link and link.kind == "search":
        link = None
    if link and link.kind not in {"track", "video"}:
        raise ValueError("Direct Spotify/YouTube playlist and album imports are unavailable. Use /music importplaylist with your song list CSV.")
    return PlayRequest(query if link else source_query(query), source, link)


async def identify_request(request, metadata):
    if not request.link:
        return request
    try:
        recording = await metadata.identify(request.link.spotify or request.link.youtube)
    except Exception as exc:
        log.warning("Recording metadata lookup failed: %s", type(exc).__name__)
        raise ValueError("Could not identify this link. Try /play title by artist.") from None
    if recording is None:
        raise ValueError("No independent recording metadata found for that link. Try /play title by artist.")
    return PlayRequest(source_query(recording.query), request.source, recording=recording)


def provider_failure(provider, result):
    """Classify only known errors; never expose upstream URLs or raw exceptions."""
    error = getattr(result, "error", None)
    message = str(getattr(error, "message", "") or "").lower()
    cause = str(getattr(error, "cause", "") or "").lower()
    stacktrace = str(getattr(error, "cause_stacktrace", "") or "")[:12000].lower()
    combined = message + " " + cause + " " + stacktrace
    if provider == "SoundCloud":
        if any(word in combined for word in ("supported format", "decoder", "unsupported format")):
            return "SoundCloud returned an unsupported audio format. Its old streaming formats are no longer supported. No audio was queued."
        if any(word in combined for word in ("403", "401", "forbidden", "unauthorized")):
            return "SoundCloud refused access to the audio. No audio was queued."
    return f"The {provider} music provider couldn't load that track. No audio was queued."


async def resolve_tracks(request, *, native_ready, node, queue_backend=None):
    """Resolve authorized sources only; do not connect to Discord or mutate queues."""
    query, source, recording = request.query, request.source, request.recording
    text_search = query.startswith("scsearch:")
    raw = query.removeprefix("scsearch:") if text_search else query
    audius_link = not text_search and urlsplit(query).hostname in {"audius.co", "www.audius.co"}
    if audius_link or (text_search and source != "soundcloud" and native_ready
                       and (source == "audius" or queue_backend in (None, "audius"))):
        if not native_ready:
            raise ValueError("Audius voice playback is unavailable right now.")
        try:
            tracks = await search_tracks(raw, recording)
        except ValueError:
            raise
        except Exception as exc:
            log.warning("Audius search failed: %s", type(exc).__name__)
            if audius_link or source == "audius":
                raise ValueError("Audius could not retrieve that track. Try again or choose another provider.") from None
            tracks = []
        if tracks:
            return tracks[:1], "audius"
        if audius_link or source == "audius":
            raise ValueError("No matching public Audius track found. Paid, private, and restricted tracks aren't played.")
        log.info("No matching public Audius recording; checking alternate provider")
    elif text_search and source == "audius":
        raise ValueError("Audius voice playback is unavailable right now.")
    if not node or not node.available:
        raise ValueError("No matching Audius track found and the other audio node is unavailable.")
    if queue_backend == "audius":
        raise ValueError("No matching Audius track found. Finish or stop this Audius queue to switch providers.")
    provider = "SoundCloud" if text_search or "soundcloud.com" in (urlsplit(query).hostname or "") else "Bandcamp"
    identifier = "scsearch:" + re.sub(r"\s+by\s+", " ", raw, count=1, flags=re.I) if text_search else query
    result = await node.get_tracks(identifier)
    if result.load_type == lavalink.LoadType.ERROR:
        log.warning("%s music source could not load a track", provider)
        raise ValueError(provider_failure(provider, result))
    tracks = [track for track in result.tracks if track.source_name in {"soundcloud", "bandcamp"}]
    if text_search:
        tracks = choose_matches([track for track in tracks if matches_query(track, raw)], recording)
    if not tracks:
        raise ValueError("No matching playable track was found. Try a direct Audius or Bandcamp track link.")
    return (tracks if result.load_type == lavalink.LoadType.PLAYLIST else tracks[:1]), "lavalink"
