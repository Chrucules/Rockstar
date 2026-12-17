import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from cogs.music import ListeningLinks, Music, WATCH_TOGETHER_ID
from utils.music_links import resolve_listen_request

TRACK = "0123456789abcdefghijkl"
VIDEO = "A9c2X3F0jf8"
PLAYLIST = "PLabcdef1234567890"


class MusicLinkTests(unittest.IsolatedAsyncioTestCase):
    def test_spotify_links_and_uris(self):
        r = resolve_listen_request(f"https://open.spotify.com/intl-us/track/{TRACK}?si=tracking")
        self.assertEqual(r.spotify, f"https://open.spotify.com/track/{TRACK}")
        self.assertEqual(r.kind, "track")
        r = resolve_listen_request(f"spotify:playlist:{TRACK}")
        self.assertEqual(r.spotify, f"https://open.spotify.com/playlist/{TRACK}")
        self.assertEqual(r.kind, "playlist")

    def test_youtube_short_links_and_playlists(self):
        r = resolve_listen_request(f"https://youtu.be/{VIDEO}?si=tracking")
        self.assertEqual(r.youtube, f"https://www.youtube.com/watch?v={VIDEO}")
        self.assertTrue(r.youtube_invite)
        r = resolve_listen_request(f"https://music.youtube.com/playlist?list={PLAYLIST}")
        self.assertEqual(r.youtube, f"https://www.youtube.com/playlist?list={PLAYLIST}")
        self.assertEqual(r.kind, "playlist")
        r = resolve_listen_request(f"https://www.youtube.com/watch?v={VIDEO}&list={PLAYLIST}&index=4")
        self.assertEqual(r.youtube, f"https://www.youtube.com/watch?v={VIDEO}&list={PLAYLIST}")

    def test_search_and_source_specific_links(self):
        r = resolve_listen_request("Rockstar by DaBaby")
        self.assertEqual(r.spotify, "https://open.spotify.com/search/Rockstar%20DaBaby")
        self.assertEqual(r.youtube, "https://www.youtube.com/results?search_query=Rockstar+by+DaBaby")
        self.assertIsNone(resolve_listen_request("Rockstar by DaBaby", "spotify").youtube)
        self.assertIsNone(resolve_listen_request("Rockstar by DaBaby", "youtube").spotify)
        self.assertIsNone(resolve_listen_request("Rockstar", "audius"))
        self.assertIsNone(resolve_listen_request("https://artist.bandcamp.com/track/song"))

    def test_untrusted_and_mismatched_links(self):
        for query, source in [
            ("https://open.spotify.com.evil.org/playlist/example", "spotify"),
            ("https://youtube.com@evil.example/watch?v=abc", "auto"),
            ("https://www.youtube.com:8080/watch?v=123", "auto"),
            ("https://youtu.be/invalid", "auto"),
            ("spotify:track:invalid", "auto"),
            ("file:///etc/passwd", "auto"),
            ("ytsearch:foo", "auto"),
            (f"https://youtu.be/{VIDEO}", "spotify"),
            (f"https://open.spotify.com/track/{TRACK}", "youtube"),
        ]:
            with self.subTest(query=query, source=source), self.assertRaises(ValueError):
                resolve_listen_request(query, source)

    async def test_listenlinks_returns_official_buttons_without_audio_node(self):
        cog = Music(None)
        cog.reply = AsyncMock()
        cog.available = Mock(return_value=False)
        await cog.listenlinks.callback(cog, object(), "Rockstar by DaBaby")
        cog.available.assert_not_called()
        kwargs = cog.reply.await_args.kwargs
        self.assertIn("do not send Spotify or YouTube audio through Rockstar", kwargs["embed"].description)
        view = kwargs["view"]
        self.addCleanup(view.stop)
        self.assertEqual([button.label for button in view.children], ["Search Spotify", "Search YouTube", "Watch Together"])
        self.assertIsNotNone(view.children[0].url)
        self.assertIsNotNone(view.children[1].url)

    async def test_watch_invite_is_limited_and_permission_checked(self):
        view = ListeningLinks(resolve_listen_request("music", "youtube"))
        self.addCleanup(view.stop)
        channel = Mock(spec=discord.VoiceChannel)
        channel.create_invite = AsyncMock(return_value=SimpleNamespace(url="https://discord.gg/test"))
        user = SimpleNamespace(id=4, voice=SimpleNamespace(channel=channel))
        permissions = SimpleNamespace(connect=True, use_embedded_activities=True, create_instant_invite=True)
        channel.permissions_for.return_value = permissions
        interaction = SimpleNamespace(user=user, guild=SimpleNamespace(me=object()), response=SimpleNamespace(
            defer=AsyncMock(), send_message=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        await view.watch(interaction)
        kwargs = channel.create_invite.await_args.kwargs
        self.assertEqual(kwargs["target_application_id"], WATCH_TOGETHER_ID)
        self.assertEqual(kwargs["target_type"], discord.InviteTarget.embedded_application)
        self.assertEqual(kwargs["max_age"], 300)
        self.assertEqual(kwargs["max_uses"], 1)
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
        channel.create_invite.reset_mock()
        permissions.create_instant_invite = False
        await view.watch(interaction)
        channel.create_invite.assert_not_awaited()
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])
