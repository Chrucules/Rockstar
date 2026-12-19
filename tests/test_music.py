import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import discord
import lavalink
from cogs.music import Music, MusicControls, duration, source_query, music_embed, queue_embed


class MusicTests(unittest.IsolatedAsyncioTestCase):
    def test_source_search_and_url_allowlist(self):
        self.assertEqual(source_query("Rockstar by DaBaby"), "scsearch:Rockstar by DaBaby")
        for url in ("https://soundcloud.com/artist/track", "https://artist.bandcamp.com/track/song"):
            self.assertEqual(source_query(url), url)
        for query in ("https://127.0.0.1/test", "http://soundcloud.com/artist/track",
                      "https://soundcloud.com.evil.org/track", "https://soundcloud.com@evil.org/track",
                      "https://soundcloud.com:8080/track", "file:///etc/passwd",
                      "ytsearch:foo", "scsearch:foo", "https://youtube.com/watch?v=1", "", "x"*501):
            with self.subTest(query=query), self.assertRaises(ValueError):
                source_query(query)

    def test_duration_and_branding(self):
        self.assertEqual(duration(61000), "1:01")
        self.assertEqual(duration(3661000), "1:01:01")
        self.assertEqual(music_embed("Music", "Test").footer.text,
                         "⭐ Rockstar Music\nPowered by Paran LLC")
        self.assertEqual(music_embed("Music", "Test").colour.value, 0xFFD700)

    async def test_buttons_route_to_same_controls(self):
        cog = Music(None)
        cog.control = AsyncMock()
        session = object()
        view = MusicControls(cog, 1, session)
        self.addCleanup(view.stop)
        interaction = SimpleNamespace(guild_id=1)
        for button, expected in zip(view.children, ["toggle", "skip", "stop", "queue"]):
            await button.callback(interaction)
            cog.control.assert_awaited_with(interaction, expected, session=session)

    async def test_control_requires_same_voice_session(self):
        cog = Music(None)
        cog.available = Mock(return_value=True)
        cog.voice_channel = Mock(side_effect=ValueError("Join the voice channel"))
        cog.reply = AsyncMock()
        interaction = SimpleNamespace(guild_id=1, user=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock()))
        await cog.control(interaction, "skip")
        cog.reply.assert_awaited_once_with(interaction, "Join the voice channel")

    async def test_pause_skip_stop_and_old_panel(self):
        cog = Music(None)
        player = SimpleNamespace(paused=False, loop=1, starting=False, current=object(), queue=[object()],
                                 set_pause=AsyncMock(), skip=AsyncMock(), set_loop=Mock())
        vc = SimpleNamespace(disconnect=AsyncMock())
        i = SimpleNamespace(guild_id=1, guild=SimpleNamespace(voice_client=vc), user=SimpleNamespace(id=1),
                            response=SimpleNamespace(defer=AsyncMock()))
        cog.available = Mock(return_value=True)
        cog.voice_channel = Mock()
        cog.player = Mock(return_value=player)
        cog.reply = AsyncMock()
        await cog.control(i, "toggle", session=object())
        player.set_pause.assert_not_awaited()
        await cog.control(i, "toggle", session=player)
        player.set_pause.assert_awaited_once_with(True)
        await cog.control(i, "skip", session=player)
        player.set_loop.assert_called_with(0)
        player.skip.assert_awaited_once()
        await cog.control(i, "stop", session=player)
        self.assertEqual(player.queue, [])
        vc.disconnect.assert_awaited_once_with(force=True)

    async def test_disabled_node_does_not_attempt_voice(self):
        cog = Music(None)
        cog.reply = AsyncMock()
        cog.voice_channel = Mock()
        await cog.play.callback(cog, object(), "test", "audius")
        cog.voice_channel.assert_not_called()
        cog.reply.assert_awaited_once()

    async def test_play_alias_uses_same_playback_handler(self):
        cog = Music(None)
        cog.play_song = AsyncMock()
        interaction = object()
        await cog.play.callback(cog, interaction, "Good Looking")
        await cog.group_play.callback(cog, interaction, "Good Looking")
        self.assertEqual(cog.play_song.await_count, 2)
        cog.play_song.assert_awaited_with(interaction, "Good Looking")

    async def test_plain_response_omits_invalid_none_view(self):
        cog = Music(None)
        for deferred in (False, True):
            response = SimpleNamespace(is_done=Mock(return_value=deferred), send_message=AsyncMock())
            i = SimpleNamespace(response=response, followup=SimpleNamespace(send=AsyncMock()))
            await cog.reply(i, "test")
            call = i.followup.send if deferred else response.send_message
            call.assert_awaited_once()
            self.assertNotIn("view", call.await_args.kwargs)
            view = MusicControls(cog, 1, object())
            self.addCleanup(view.stop)
            await cog.reply(i, "test with buttons", view=view)
            self.assertIs(call.await_args.kwargs["view"], view)

    async def test_provider_error_sends_valid_followup_and_does_not_connect(self):
        cog = Music(None)
        cog.available = Mock(return_value=True)
        cog.voice_channel = Mock()
        cog.node = SimpleNamespace(available=True, get_tracks=AsyncMock(return_value=SimpleNamespace(
            load_type=lavalink.LoadType.ERROR, tracks=[])))
        response = SimpleNamespace(defer=AsyncMock(), is_done=Mock(return_value=True))
        i = SimpleNamespace(guild_id=1, response=response, followup=SimpleNamespace(send=AsyncMock()))
        await cog.play_song(i, "song", "soundcloud")
        call = i.followup.send.await_args.kwargs
        self.assertIn("music provider", call["embed"].description)
        self.assertNotIn("view", call)

    async def test_search_shows_public_recording_links(self):
        cog = Music(None)
        cog.reply = AsyncMock()
        i = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()))
        track = SimpleNamespace(title="Example", author="Artist", duration=123000, uri="https://audius.co/artist/example")
        # Startup integration tests unload/reload Discord extensions. Patch
        # the exact globals belonging to the callback being exercised.
        with patch.dict(cog.search.callback.__globals__, {"discover_tracks": AsyncMock(return_value=[track])}):
            await cog.search.callback(cog,i,"Example")
        card = cog.reply.await_args.kwargs["embed"]
        self.assertIn("https://audius.co/artist/example",card.description)
        self.assertIn("/play",card.description)

    async def test_auto_unavailable_offers_official_players(self):
        cog = Music(None)
        cog.reply = AsyncMock()
        await cog.playback_unavailable(object(),"Good Looking by Suki Waterhouse","auto","No matching recording.")
        kwargs = cog.reply.await_args.kwargs
        self.assertIn("No matching recording",kwargs["embed"].description)
        self.assertEqual([b.label for b in kwargs["view"].children],["Search Spotify","Search YouTube","Watch Together"])
        kwargs["view"].stop()

    async def test_automatic_native_start_failure_tries_other_provider(self):
        cog = Music(None)
        NativeStartError = cog.play_song.__func__.__globals__["NativeStartError"]
        cog.native_ready = True
        cog.node = SimpleNamespace(available=True)
        cog.voice_channel = Mock()
        cog.reply = AsyncMock()
        track = SimpleNamespace(title="Example",author="Artist")
        cog.enqueue = AsyncMock(side_effect=[NativeStartError("no frames"),[track]])
        i = SimpleNamespace(guild_id=1,response=SimpleNamespace(defer=AsyncMock()))
        resolve = AsyncMock(side_effect=[([track],"audius"),([track],"lavalink")])
        with patch.dict(cog.play_song.__func__.__globals__, {"resolve_tracks": resolve}):
            await cog.play_song(i,"Example by Artist")
        self.assertEqual(cog.enqueue.await_count,2)
        self.assertFalse(resolve.await_args.kwargs["native_ready"])
        self.assertIn("Added to queue",cog.reply.await_args.kwargs["embed"].title)
