import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from cogs.music import Music
from utils.recording_match import Recording, MusicBrainz, choose_matches, parse_playlist
from utils.audius_music import public_track


def track(title="Great Song", artist="Artist Name", duration=120, **fields):
    return public_track(dict(id="ABCD123", title=title, duration=duration,
                             user={"name": artist}, **fields))


class RecordingMatchTests(unittest.IsolatedAsyncioTestCase):
    def test_strict_match_and_durations(self):
        recording = Recording("Great Song (feat. Guest)", "Artist Name", 120000, ("USABC2400001",))
        exact = track(isrc="USABC2400001")
        mismatch = [
            track(title="Great Song (Live)"), track(title="Great Song (Remix)"),
            track(artist="Artist Name Covers"), track(duration=170),
            track(isrc="USABC2400002"), track(title="Great Song - slowed"),
        ]
        self.assertEqual(choose_matches(mismatch + [exact], recording), [exact])

    async def test_link_resolution_fixed_metadata_endpoints_and_cache(self):
        mb = MusicBrainz()
        ident = "b05de787-bca5-4c00-a21b-26a682630052"
        mb.get = AsyncMock(side_effect=[
            {"relations":[{"recording":{"id":ident}}]},
            {"title":"Great Song", "length":120000,
             "artist-credit":[{"name":"Artist Name"}], "isrcs":["USABC2400001"]}
        ])
        link = "https://open.spotify.com/track/0123456789abcdefghijkl"
        rec = await mb.identify(link)
        self.assertEqual(rec.query, "Great Song by Artist Name")
        self.assertTrue(rec.matches(track()))
        self.assertEqual(await mb.identify(link), rec)
        self.assertEqual(mb.get.await_count, 2)
        self.assertEqual(mb.get.call_args_list[0].args, ("url", {"resource":link, "inc":"recording-rels"}))
        self.assertEqual(mb.get.call_args_list[1].args[0], "recording/" + ident)
        with self.assertRaises(ValueError):
            await mb.identify("https://127.0.0.1/track/0123456789abcdefghijkl")

    async def test_unindexed_url_is_not_guessed(self):
        mb = MusicBrainz()
        mb.get = AsyncMock(return_value={})
        self.assertIsNone(await mb.identify("https://www.youtube.com/watch?v=A9c2X3F0jf8"))

    def test_playlist_validation(self):
        self.assertEqual(parse_playlist(b'title,artist,duration_ms,isrc\nGreat Song,Artist Name,120000,USABC2400001\n'),
                         [Recording("Great Song", "Artist Name", 120000, ("USABC2400001",))])
        for bad in (b"title,artist\n", b"link\nhttps://example.com", b"title,artist\nhttps://evil.example,Artist\n",
                    b"title,artist,duration_ms\nSong,Artist,-1\n", b"title,artist\n" + b"Song,Artist\n"*26):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_playlist(bad)

    async def test_auto_play_search_uses_voice_queue(self):
        cog = Music(None)
        cog.native_ready = True
        cog.voice_channel = Mock()
        cog.reply = AsyncMock()
        cog.enqueue = AsyncMock(return_value=[track()])
        cog.listening_panel = AsyncMock()
        interaction = SimpleNamespace(guild_id=1, response=SimpleNamespace(defer=AsyncMock()))
        search = AsyncMock(return_value=[track()])
        with patch.dict(cog.play_song.__func__.__globals__, {"search_tracks": search}):
            await cog.play_song(interaction, "Great Song by Artist Name")
            search.assert_awaited_once_with("Great Song by Artist Name", None)
        cog.enqueue.assert_awaited_once()
        self.assertEqual(cog.enqueue.await_args.args[2], "audius")
        cog.listening_panel.assert_not_awaited()
        self.assertEqual(cog.reply.await_args.kwargs["embed"].title, "Added to queue")

    async def test_spotify_link_uses_identified_recording(self):
        cog = Music(None)
        cog.native_ready = True
        cog.voice_channel = Mock()
        cog.reply = AsyncMock()
        cog.enqueue = AsyncMock(return_value=[track()])
        recording = Recording("Great Song", "Artist Name", 120000)
        cog.recordings.identify = AsyncMock(return_value=recording)
        i = SimpleNamespace(guild_id=1, response=SimpleNamespace(defer=AsyncMock()))
        search = AsyncMock(return_value=[track()])
        with patch.dict(cog.play_song.__func__.__globals__, {"search_tracks": search}):
            await cog.play_song(i, "https://open.spotify.com/track/0123456789abcdefghijkl")
            search.assert_awaited_once_with(recording.query, recording)
        cog.enqueue.assert_awaited_once()

    async def test_native_queue_connects_and_starts(self):
        cog = Music(None)
        channel = Mock()
        channel.permissions_for.return_value = SimpleNamespace(connect=True, speak=True)
        channel.connect = AsyncMock(return_value=object())
        cog.voice_channel = Mock(return_value=channel)
        i = SimpleNamespace(guild_id=1, channel_id=123, guild=SimpleNamespace(voice_client=None, me=object()),
                            user=SimpleNamespace(id=12))
        with patch("cogs.music.NativePlayer.play", AsyncMock()) as play:
            # Keep start status realistic without connecting to a live Discord user.
            async def start(*args, **kwargs):
                player = cog.native_players[1]
                player.current = player.queue.pop(0)
            play.side_effect = start
            added = await cog.enqueue(i, [track()], "audius")
        channel.connect.assert_awaited_once_with(self_deaf=True, timeout=20)
        play.assert_awaited_once()
        self.assertEqual(cog.native_players[1].current, added[0])
        self.assertEqual(added[0].requester, 12)
