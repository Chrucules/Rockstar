"""Offline checks of the isolated YouTube experiment and its audio decoder."""
import asyncio
import json
import shutil
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
import config
from cogs.music import Music
from utils.audius_music import AudioBuffer, ManagedPCM, open_youtube_test_stream
from utils.youtube_music import canonical_video, track_from_result, resolve_test_track, is_media_url

ID = "AbCdEf12345"
URL = "https://www.youtube.com/watch?v=" + ID
MEDIA = "https://example.googlevideo.com/videoplayback?sig=private"


def row(**changes):
    data = dict(id=ID, title="Original test tone", uploader="Original creator", duration=5,
                availability="public", age_limit=0, live_status="not_live", url=MEDIA,
                ext="webm", protocol="https", acodec="opus", vcodec="none",
                http_headers={"User-Agent": "Test", "Cookie": "must-not-use", "Authorization": "must-not-use"})
    data.update(changes)
    return data


class YoutubeTests(unittest.IsolatedAsyncioTestCase):
    def test_canonical_input_and_cdn(self):
        for link in (URL, "https://youtu.be/" + ID + "?si=unused"):
            self.assertEqual(canonical_video(link), (URL, ID))
        for link in ("http://www.youtube.com/watch?v="+ID, "https://youtube.com.evil.test/watch?v="+ID,
                     "https://anything@youtube.com/watch?v="+ID, "https://youtube.com/playlist?list=1",
                     "https://youtube.com:444/watch?v="+ID, URL+"&v="+ID, "some song"):
            with self.subTest(link=link), self.assertRaises(ValueError):
                canonical_video(link)
        self.assertTrue(is_media_url(MEDIA))
        for link in ("https://googlevideo.com.evil.test/videoplayback", "http://a.googlevideo.com/video",
                     "https://127.0.0.1/audio", "https://a.googlevideo.com:8080/video", None):
            self.assertFalse(is_media_url(link))

    def test_result_rejects_gated_unmatched_invalid_and_long(self):
        t = track_from_result(row(), URL, ID)
        self.assertEqual(t.duration, 5000)
        self.assertEqual(t.headers, {"user-agent":"Test"})
        self.assertNotIn("sig=private", repr(t))
        for changes in ({"id":"zzzzzzzzzzz"}, {"availability":"needs_auth"},
                        {"availability":"unlisted"}, {"age_limit":18}, {"is_live":True},
                        {"duration":601}, {"url":"https://evil.test/stream"},
                        {"ext":"m4a"}, {"protocol":"m3u8"}, {"vcodec":"vp9"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                track_from_result(row(**changes), URL, ID)

    async def test_lookup_uses_one_canonical_video_no_cookies(self):
        process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(json.dumps(row()).encode(),b"")))
        with patch("utils.youtube_music.ready", return_value=True), patch(
            "utils.youtube_music.asyncio.create_subprocess_exec", AsyncMock(return_value=process)) as spawn:
            track = await resolve_test_track("https://youtu.be/"+ID)
        args = spawn.await_args.args
        self.assertEqual(args[-1],URL)
        self.assertIn("--ignore-config",args)
        self.assertIn("--no-playlist",args)
        self.assertNotIn("--cookies",args)
        self.assertNotIn("DISCORD_TOKEN",spawn.await_args.kwargs["env"])
        self.assertEqual(track.identifier,ID)

    async def test_login_failure_no_retry(self):
        process = SimpleNamespace(returncode=1, communicate=AsyncMock(return_value=(b"",b"Sign in to confirm you're not a bot")))
        with patch("utils.youtube_music.ready", return_value=True), patch(
            "utils.youtube_music.asyncio.create_subprocess_exec", AsyncMock(return_value=process)) as spawn:
            with self.assertRaisesRegex(ValueError,"unauthenticated"):
                await resolve_test_track(URL)
        spawn.assert_awaited_once()

    async def test_media_redirect_rejects_other_hosts(self):
        response = SimpleNamespace(status=302, headers={"Location":"https://evil.test/file"},release=Mock())
        client = SimpleNamespace(get=AsyncMock(return_value=response),close=AsyncMock())
        with patch("utils.audius_music.session",return_value=client):
            with self.assertRaisesRegex(ValueError,"Invalid YouTube"):
                await open_youtube_test_stream(track_from_result(row(), URL, ID))
        client.get.assert_awaited_once()
        client.close.assert_awaited_once()

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg unavailable")
    async def test_webm_opus_to_real_pcm(self):
        data = await asyncio.to_thread(subprocess.check_output, ["ffmpeg","-v","error",
            "-f","lavfi","-i","sine=frequency=440:duration=0.4","-c:a","libopus","-f","webm","pipe:1"])
        buffer = AudioBuffer()
        await buffer.put(data)
        await buffer.put(None)
        source=ManagedPCM(discord.FFmpegPCMAudio(buffer,pipe=True,
            before_options="-nostdin -loglevel error -protocol_whitelist pipe,fd -f matroska",
            options="-vn"),buffer,.5)
        try:
            frame = await asyncio.wait_for(asyncio.to_thread(source.read),10)
            self.assertEqual(len(frame),3840)
            self.assertTrue(any(frame))
        finally:
            source.cleanup()

    async def test_command_owner_and_permission_gate_then_enqueue(self):
        cog=Music(None)
        cog.native_ready=True
        cog.reply=AsyncMock()
        cog.voice_channel=Mock()
        cog.enqueue=AsyncMock()
        i=SimpleNamespace(user=SimpleNamespace(id=config.OWNER_ID+1),guild_id=1,
            guild=SimpleNamespace(voice_client=None),response=SimpleNamespace(defer=AsyncMock()))
        resolver=AsyncMock(return_value=track_from_result(row(),URL,ID))
        with patch.dict(cog.run_youtube_test.__func__.__globals__,{"resolve_test_track":resolver,"youtube_test_ready":lambda:True}):
            await cog.youtubetest.callback(cog,i,URL,True)
            resolver.assert_not_awaited()
            i.user.id=config.OWNER_ID
            await cog.youtubetest.callback(cog,i,URL,False)
            resolver.assert_not_awaited()
            await cog.youtube_test_alias.callback(cog,i,URL,True)
            await cog.youtubetest.callback(cog,i,URL,True)
        resolver.assert_awaited_once_with(URL)
        cog.enqueue.assert_awaited_once()
        self.assertEqual(cog.enqueue.await_args.args[2],"audius")
        self.assertTrue(any(call.kwargs.get("embed") and call.kwargs["embed"].title == "YouTube test started"
                            for call in cog.reply.await_args_list))
        self.assertIn("Wait", cog.reply.await_args.args[1])
