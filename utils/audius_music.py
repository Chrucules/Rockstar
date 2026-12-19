"""Official Audius public-stream integration and bounded, in-memory voice input."""
import asyncio
import ipaddress
import json
import logging
import queue
import random
import re
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import aiohttp
import discord

from utils.recording_match import choose_matches, normalize, requested_recording
from utils.youtube_music import YouTubeTestTrack, is_media_url

LOG = logging.getLogger(__name__)
API = "https://api.audius.co/v1"
TRACK_ID = re.compile(r"^[A-Za-z0-9]{1,32}$")
MAX_STREAM_SECONDS = 4 * 3600
STREAM_OPEN_TIMEOUT = 20
START_TIMEOUT = 10
STALL_TIMEOUT = 25


class PublicResolver(aiohttp.abc.AbstractResolver):
    """Pin connection addresses to public IPs, including after CDN redirects."""

    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        records = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=family, type=socket.SOCK_STREAM
        )
        output = []
        for af, _, proto, _, address in records:
            ip = address[0]
            if not ipaddress.ip_address(ip).is_global:
                raise OSError("Non-public audio destination")
            output.append(dict(hostname=host, host=ip, port=port, family=af, proto=proto, flags=socket.AI_NUMERICHOST))
        if not output:
            raise OSError("No public audio destination")
        return output

    async def close(self):
        pass


def public_https(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise ValueError("Audio destination must be public HTTPS.")
    try:
        ip = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        pass
    else:
        if not ip.is_global:
            raise ValueError("Non-public audio destination.")
    if parsed.hostname.lower().endswith((".internal", ".localhost", ".local")) or parsed.hostname.lower() == "localhost":
        raise ValueError("Non-public audio destination.")
    return url


def session(timeout):
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False),
        timeout=timeout,
        trust_env=False,
        headers={"User-Agent": "RockstarMusic/2.0"},
    )


@dataclass
class AudiusTrack:
    identifier: str
    title: str
    author: str
    duration: int
    uri: str
    requester: int = 0
    source_name: str = "audius"
    is_stream: bool = False
    isrc: str | None = None


def public_track(data):
    """Exclude unavailable, private, API-restricted and paid/gated recordings."""
    if not isinstance(data, dict):
        return None
    if any(data.get(key) for key in ("is_stream_gated", "stream_conditions", "allowed_api_keys", "is_delete", "is_unlisted", "is_scheduled_release")):
        return None
    if data.get("is_available") is False or data.get("is_streamable") is False:
        return None
    access = data.get("access")
    if isinstance(access, dict) and access.get("stream") is False:
        return None
    ident = data.get("id")
    user = data.get("user")
    if not isinstance(ident, str) or not TRACK_ID.fullmatch(ident) or not isinstance(user, dict):
        return None
    title, author = data.get("title"), user.get("name")
    seconds = data.get("duration")
    if not isinstance(title, str) or not isinstance(author, str) or type(seconds) not in (int, float) or not 0 < seconds <= MAX_STREAM_SECONDS:
        return None
    permalink = data.get("permalink")
    uri = "https://audius.co"
    if isinstance(permalink, str) and re.fullmatch(r"/[A-Za-z0-9_.~-]+/[A-Za-z0-9_.~-]+", permalink):
        uri += permalink
    return AudiusTrack(ident, title[:200], author[:120], int(seconds * 1000), uri, isrc=data.get("isrc") if isinstance(data.get("isrc"), str) else None)


def words(text):
    return set(normalize(text).split())


def matches_query(track, search):
    recording = requested_recording(search)
    if recording:
        return recording.matches(track)
    return bool(words(search)) and words(search) <= (words(track.title) | words(track.author))


async def fetch_tracks(path, params):
    async with session(aiohttp.ClientTimeout(total=15)) as client:
        async with client.get(API + path, params=params, allow_redirects=False) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Audius metadata HTTP {resp.status}")
            body = bytearray()
            async for chunk in resp.content.iter_chunked(16384):
                body.extend(chunk)
                if len(body) > 2_000_000:
                    raise RuntimeError("Music metadata too large")
            data = json.loads(body).get("data", [])
    if isinstance(data, dict):
        data = [data]
    return [track for row in data if (track := public_track(row))] if isinstance(data, list) else []


async def search_tracks(query, recording=None):
    if query.startswith("https://"):
        parsed = urlsplit(query)
        if parsed.hostname not in {"audius.co", "www.audius.co"} or not re.fullmatch(r"/[A-Za-z0-9_.~-]+/[A-Za-z0-9_.~-]+/?", parsed.path):
            raise ValueError("Use a direct Audius track link (not an album or playlist).")
        return await fetch_tracks("/tracks", {"permalink": parsed.path.rstrip("/")})
    terms = re.sub(r"\s+by\s+", " ", query, count=1, flags=re.IGNORECASE)
    tracks = await fetch_tracks("/tracks/search", {"query": terms, "limit": "15"})
    matches = choose_matches([track for track in tracks if matches_query(track, query)], recording)
    # Artist/title queries may be indexed by title alone. Broaden the search,
    # not the match: never silently substitute a different recording.
    requested = recording or requested_recording(query)
    if not matches and requested and normalize(requested.title) != normalize(terms):
        tracks = await fetch_tracks("/tracks/search", {"query": requested.title, "limit": "30"})
        matches = choose_matches([track for track in tracks if matches_query(track, query)], requested)
    if requested is None:
        matches.sort(key=lambda t: normalize(t.title) != normalize(query))
    return matches


async def discover_tracks(query=None):
    """Return public recordings for the user to inspect and select explicitly."""
    if query is None:
        return await fetch_tracks("/tracks/trending", {"limit": "15"})
    query = query.strip()
    if not query or len(query) > 200 or "://" in query or any(ord(c) < 32 for c in query):
        raise ValueError("Enter a song title or artist name (up to 200 characters).")
    terms = re.sub(r"\s+by\s+", " ", query, count=1, flags=re.I)
    return await fetch_tracks("/tracks/search", {"query": terms, "limit": "25"})


async def open_stream(track, *, probe=False):
    """Use trusted provider endpoints; never feed arbitrary URLs to FFmpeg."""
    if isinstance(track, YouTubeTestTrack):
        return await open_youtube_test_stream(track)
    if not TRACK_ID.fullmatch(track.identifier):
        raise ValueError("Invalid Audius track ID.")
    client = session(aiohttp.ClientTimeout(total=None, connect=12, sock_read=20))
    url = f"{API}/tracks/{track.identifier}/stream"
    if probe:
        url += "?skip_play_count=true"
    try:
        for _ in range(5):
            public_https(url)
            resp = await client.get(url, allow_redirects=False)
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                resp.release()
                if not location:
                    raise RuntimeError("Missing audio redirect")
                url = urljoin(url, location)
                continue
            if resp.status not in (200, 206):
                resp.release()
                raise RuntimeError(f"Audius stream HTTP {resp.status}")
            if not (resp.content_type.startswith("audio/") or resp.content_type == "application/octet-stream"):
                resp.release()
                raise RuntimeError("Provider did not return audio")
            first = await resp.content.read(32768)
            if not first:
                resp.release()
                raise RuntimeError("Provider returned no audio")
            return client, resp, first
        raise RuntimeError("Too many audio redirects")
    except BaseException:
        await client.close()
        raise


async def open_youtube_test_stream(track):
    """Fetch only the short-lived, extractor-returned Google audio URL."""
    client = session(aiohttp.ClientTimeout(total=None, connect=10, sock_read=15))
    url = track.media_url
    try:
        for _ in range(3):
            if not is_media_url(url):
                raise ValueError("Invalid YouTube media location.")
            public_https(url)
            resp = await client.get(url, headers=track.headers, allow_redirects=False)
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                resp.release()
                if not location:
                    raise RuntimeError("Missing audio redirect")
                url = urljoin(url, location)
                continue
            if resp.status not in (200, 206):
                resp.release()
                raise RuntimeError("YouTube rejected the media request")
            if resp.content_type not in ("audio/webm", "video/webm", "application/octet-stream"):
                resp.release()
                raise RuntimeError("YouTube did not return WebM media")
            first = await resp.content.read(32768)
            if not first:
                resp.release()
                raise RuntimeError("YouTube returned no audio")
            return client, resp, first
        raise RuntimeError("Too many media redirects")
    except BaseException:
        await client.close()
        raise


class AudioBuffer:
    """Bounded asynchronous producer / FFmpeg's blocking stdin consumer."""
    def __init__(self):
        self.chunks = queue.Queue(maxsize=24)
        self.closed = threading.Event()
        self.pending = bytearray()
        self.error = None
        self.eof = False

    async def put(self, chunk):
        while not self.closed.is_set():
            try:
                self.chunks.put_nowait(chunk)
                return
            except queue.Full:
                await asyncio.sleep(.04)

    def read(self, size):
        while not self.closed.is_set() and not self.eof and not self.pending:
            try:
                chunk = self.chunks.get(timeout=.2)
            except queue.Empty:
                continue
            if chunk is None:
                self.eof = True
                return b""
            self.pending.extend(chunk)
        if self.closed.is_set():
            return b""
        result = bytes(self.pending[:size])
        del self.pending[:size]
        return result

    def close(self):
        self.closed.set()

    async def feed(self, client, response, first):
        try:
            await self.put(first)
            async for data in response.content.iter_chunked(32768):
                if self.closed.is_set():
                    break
                await self.put(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = type(exc).__name__
        finally:
            response.release()
            await client.close()
            await self.put(None)


class ManagedPCM(discord.PCMVolumeTransformer):
    def __init__(self, original, buffer, volume):
        super().__init__(original, volume)
        self.buffer = buffer
        self.frames = 0

    def read(self):
        data = super().read()
        if data:
            self.frames += 1
        return data

    def cleanup(self):
        self.buffer.close()
        super().cleanup()


async def probe_audio():
    """Validate the actual provider and decode a small sample without recording a play."""
    tracks = await fetch_tracks("/tracks/trending", {"limit": "8"})
    if not tracks:
        raise RuntimeError("No public Audius tracks available")
    for track in tracks[:3]:
        try:
            client, response, first = await open_stream(track, probe=True)
            try:
                sample = first + await response.content.read(131072)
            finally:
                response.release()
                await client.close()
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe,fd", "-f", "mp3", "-i", "pipe:0",
                "-t", "0.3", "-vn", "-f", "s16le", "-ac", "2", "-ar", "48000", "pipe:1",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                pcm, _ = await asyncio.wait_for(proc.communicate(sample), 10)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            if pcm:
                return True
        except Exception:
            continue
    raise RuntimeError("Audius audio could not be decoded")


class NativePlayer:
    """Native Discord voice queue for official Audius public streams."""
    def __init__(self, guild_id, voice, cog):
        self.guild_id, self.voice, self.cog = guild_id, voice, cog
        self.queue, self.current, self.data = [], None, {}
        self.volume, self.loop, self.shuffle = 75, 0, False
        self.paused, self.starting = False, False
        self.source = self.feed_task = None
        self.monitor_task = self.retry_task = None
        self.serial = 0
        self.closed = False
        self.elapsed, self.last_start = 0.0, 0.0

    @property
    def position(self):
        if not self.current:
            return 0
        elapsed = self.elapsed if self.paused else self.elapsed + time.monotonic() - self.last_start
        return min(self.current.duration, int(max(0, elapsed) * 1000))

    @property
    def is_playing(self):
        return self.current is not None

    def store(self, key, value):
        self.data[key] = value

    def fetch(self, key, default=None):
        return self.data.get(key, default)

    def add(self, track, requester=0):
        track.requester = requester
        self.queue.append(track)

    def set_loop(self, loop):
        self.loop = loop

    def set_shuffle(self, shuffle):
        self.shuffle = shuffle

    async def set_volume(self, volume):
        self.volume = volume
        if self.source:
            self.source.volume = volume / 100

    async def set_pause(self, pause):
        if self.paused == pause:
            return
        if pause:
            self.elapsed += time.monotonic() - self.last_start
            self.voice.pause()
        else:
            self.last_start = time.monotonic()
            self.voice.resume()
        self.paused = pause

    async def _dispose(self):
        self.serial += 1
        monitor, self.monitor_task = self.monitor_task, None
        if monitor and monitor is not asyncio.current_task():
            monitor.cancel()
        if self.source:
            self.source.buffer.close()
        self.voice.stop()
        if self.feed_task:
            self.feed_task.cancel()
            await asyncio.gather(self.feed_task, return_exceptions=True)
        self.source = self.feed_task = None
        self.current = None
        self.paused = False
        self.starting = False

    async def close(self):
        self.closed = True
        self.queue.clear()
        retry, self.retry_task = self.retry_task, None
        if retry and retry is not asyncio.current_task():
            retry.cancel()
        await self._dispose()

    async def skip(self):
        if self.current and self.loop == 2:
            self.queue.append(self.current)
        await self._dispose()
        await self.play()

    def retry_remaining(self):
        """Yield the guild lock between bounded batches instead of dropping songs."""
        if self.retry_task and not self.retry_task.done():
            return
        async def retry():
            try:
                await asyncio.sleep(.1)
                async with self.cog.lock(self.guild_id):
                    self.retry_task = None
                    if not self.closed:
                        await self.play()
            except asyncio.CancelledError:
                pass
            except Exception:
                LOG.exception("Music queue recovery failed")
        self.retry_task = asyncio.create_task(retry())

    async def play(self, pause=False):
        if self.closed or self.current or self.starting:
            return
        if not self.queue:
            self.cog.schedule_idle(self)
            return
        self.starting = True
        # Limit the number of failures per lock acquisition. Preserve everything
        # after the failed entries and continue in a fresh acquisition.
        for _ in range(min(3, len(self.queue))):
            index = random.randrange(len(self.queue)) if self.shuffle else 0
            track = self.queue.pop(index)
            client = response = source = None
            handed_to_voice = False
            finished = asyncio.Event()
            try:
                client, response, first = await asyncio.wait_for(open_stream(track), STREAM_OPEN_TIMEOUT)
                buffer = AudioBuffer()
                media_format = "matroska" if isinstance(track, YouTubeTestTrack) else "mp3"
                source = ManagedPCM(discord.FFmpegPCMAudio(buffer, pipe=True, before_options=f"-nostdin -loglevel error -protocol_whitelist pipe,fd -f {media_format}",
                    options="-vn", stderr=subprocess.DEVNULL), buffer, self.volume / 100)
                self.feed_task = asyncio.create_task(buffer.feed(client, response, first))
                self.source = source
                self.serial += 1
                serial = self.serial
                loop = asyncio.get_running_loop()
                def after(error, serial=serial, source=source, finished=finished):
                    def complete():
                        finished.set()
                        asyncio.create_task(self.finished(serial, error, source))
                    if not loop.is_closed():
                        loop.call_soon_threadsafe(complete)
                self.current = track
                self.elapsed, self.last_start, self.paused = 0.0, time.monotonic(), False
                self.voice.play(source, after=after)
                handed_to_voice = True
                # Wait for actual PCM frames, not just an accepted HTTP response.
                deadline = time.monotonic() + START_TIMEOUT
                while source.frames < 5:
                    if finished.is_set() or buffer.error or time.monotonic() >= deadline:
                        raise RuntimeError("Audio did not start")
                    await asyncio.sleep(.1)
                self.starting = False
                self.monitor_task = asyncio.create_task(self.monitor_progress(serial, source))
                asyncio.create_task(self.announce_if_current(serial))
                return
            except (Exception, asyncio.CancelledError) as exc:
                LOG.warning("Native playback failed (%s): %s", getattr(track, "source_name", "unknown"), type(exc).__name__)
                if source and not handed_to_voice:
                    source.cleanup()
                if client and self.feed_task is None:
                    await client.close()
                await self._dispose()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                self.starting = True
                await self.cog.native_error(self, track)
        self.starting = False
        if self.queue:
            self.retry_remaining()
        else:
            self.cog.schedule_idle(self)

    async def announce_if_current(self, serial):
        if not self.closed and serial == self.serial and self.current:
            await self.cog.announce_started(self)

    async def monitor_progress(self, serial, source):
        last_frames = source.frames
        last_progress = time.monotonic()
        try:
            while not self.closed and self.serial == serial:
                await asyncio.sleep(1)
                if self.paused or source.frames != last_frames:
                    last_frames = source.frames
                    last_progress = time.monotonic()
                elif time.monotonic() - last_progress >= STALL_TIMEOUT:
                    LOG.warning("Music playback stalled; advancing queue")
                    await self.finished(serial, RuntimeError("Audio stalled"), source)
                    return
        except asyncio.CancelledError:
            pass

    async def finished(self, serial, error, source):
        async with self.cog.lock(self.guild_id):
            if self.closed or serial != self.serial:
                return
            track = self.current
            # Detect a prematurely truncated response even when the decoder
            # reports a clean EOF; short tracks receive a generous tolerance.
            early = bool(track and track.duration > 15000 and source.frames * 20 < track.duration - 8000)
            failed = error is not None or source.buffer.error or not source.frames or early
            await self._dispose()
            if track:
                if failed:
                    self.loop = 0
                    await self.cog.native_error(self, track)
                elif self.loop == 1:
                    self.queue.insert(0, track)
                elif self.loop == 2:
                    self.queue.append(track)
            await self.play()
