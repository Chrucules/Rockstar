import asyncio
import shutil
import socket
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from utils.audius_music import (
    AudioBuffer, ManagedPCM, NativePlayer, PublicResolver, public_https, public_track,
    matches_query, search_tracks
)


def track_row(**changes):
    base = dict(id="AbC123", title="Great Song", duration=120, user={"name":"Artist Name"}, permalink="/artist/great-song", is_available=True)
    base.update(changes)
    return base


class AudiusMusicTests(unittest.IsolatedAsyncioTestCase):
    def test_public_track_restrictions_and_search_matching(self):
        track = public_track(track_row())
        self.assertEqual(track.duration, 120000)
        self.assertEqual(track.uri, "https://audius.co/artist/great-song")
        self.assertTrue(matches_query(track, "Great Song by Artist Name"))
        self.assertFalse(matches_query(track, "Great Song by Wrong Artist"))
        self.assertFalse(matches_query(track, "An Unrelated Song"))
        for changes in ({"is_stream_gated":True}, {"allowed_api_keys":["restricted"]},
                        {"stream_conditions":{"purchase":True}}, {"is_available":False},
                        {"is_unlisted":True}, {"access":{"stream":False}}, {"id":"../bad"},
                        {"duration":0}, {"duration":200000}):
            with self.subTest(changes=changes):
                self.assertIsNone(public_track(track_row(**changes)))

    def test_redirect_rules(self):
        self.assertEqual(public_https("https://api.audius.co/v1/tracks/ABC/stream"), "https://api.audius.co/v1/tracks/ABC/stream")
        for url in ("http://example.com", "https://localhost", "https://127.0.0.1/audio",
                    "https://[::1]/", "https://169.254.169.254/", "https://example.internal/a",
                    "https://foo:secret@host.example/a", "https://example.com:8080/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                public_https(url)

    async def test_resolver_rejects_private_ip(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", AsyncMock(return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.1", 443))])):
            with self.assertRaises(OSError):
                await PublicResolver().resolve("example.com", 443)

    async def test_search_uses_only_official_metadata_paths_and_filters_mismatch(self):
        correct = public_track(track_row())
        wrong = public_track(track_row(user={"name":"Someone"}))
        with patch("utils.audius_music.fetch_tracks", AsyncMock(return_value=[wrong, correct])) as fetch:
            self.assertEqual(await search_tracks("Great Song by Artist Name"), [correct])
            fetch.assert_awaited_once_with("/tracks/search", {"query":"Great Song Artist Name", "limit":"15"})
        with patch("utils.audius_music.fetch_tracks", AsyncMock(return_value=[correct])) as fetch:
            self.assertEqual(await search_tracks("https://audius.co/artist/great-song"), [correct])
            fetch.assert_awaited_once_with("/tracks", {"permalink":"/artist/great-song"})
        with self.assertRaises(ValueError):
            await search_tracks("https://evil.example/artist/song")

    async def test_buffer_eof_and_close(self):
        b = AudioBuffer()
        await b.put(b"hello")
        await b.put(None)
        self.assertEqual(await asyncio.to_thread(b.read, 2), b"he")
        self.assertEqual(await asyncio.to_thread(b.read, 20), b"llo")
        self.assertEqual(await asyncio.to_thread(b.read, 20), b"")
        b.close()
        self.assertEqual(b.read(20), b"")

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg unavailable")
    async def test_real_audio_pipeline_with_generated_tone(self):
        # Original synthetic test signal; no commercial recordings or external networks.
        audio = await asyncio.to_thread(subprocess.check_output, ["ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4", "-f", "mp3", "pipe:1"])
        buffer = AudioBuffer()
        await buffer.put(audio)
        await buffer.put(None)
        source = ManagedPCM(discord.FFmpegPCMAudio(buffer, pipe=True,
            before_options="-nostdin -loglevel error -protocol_whitelist pipe,fd -f mp3", options="-vn"), buffer, .5)
        try:
            frame = await asyncio.wait_for(asyncio.to_thread(source.read), 10)
            self.assertEqual(len(frame), 3840)
            self.assertEqual(source.frames, 1)
            self.assertTrue(any(frame))
            self.assertEqual(source.volume, .5)
        finally:
            source.cleanup()

    async def test_native_controls_and_dispose(self):
        voice = SimpleNamespace(stop=lambda:None, pause=lambda:None, resume=lambda:None)
        player = NativePlayer(1, voice, None)
        track = public_track(track_row())
        player.add(track, requester=123)
        self.assertEqual(player.queue[0].requester, 123)
        player.set_loop(2)
        player.set_shuffle(True)
        self.assertEqual(player.loop, 2)
        self.assertTrue(player.shuffle)
        await player.set_volume(33)
        self.assertEqual(player.volume, 33)
        await player.close()
        self.assertEqual(player.queue, [])
        self.assertTrue(player.closed)
