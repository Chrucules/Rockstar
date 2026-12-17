import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import lavalink

from utils.music_resolver import prepare_request, resolve_tracks, provider_failure
from utils.voice_diagnostics import TestTone, play_test_tone


class ResolverTests(unittest.IsolatedAsyncioTestCase):
    async def test_unsupported_soundcloud_format_reported(self):
        response = SimpleNamespace(load_type=lavalink.LoadType.ERROR, tracks=[],
                                   error=SimpleNamespace(message="Load failed", cause="Did not detect any supported formats"))
        node = SimpleNamespace(available=True, get_tracks=AsyncMock(return_value=response))
        with patch("utils.music_resolver.search_tracks", AsyncMock(return_value=[])):
            with self.assertRaisesRegex(ValueError, "unsupported audio format"):
                await resolve_tracks(prepare_request("Example by Artist"), native_ready=True, node=node)
        node.get_tracks.assert_awaited_once_with("scsearch:Example Artist")

    def test_error_hides_raw_urls(self):
        response = SimpleNamespace(error=SimpleNamespace(message="403 https://example.com/secret", cause="Forbidden"))
        self.assertNotIn("https", provider_failure("SoundCloud", response))
        self.assertIn("refused", provider_failure("SoundCloud", response))

    async def test_explicit_audius_does_not_fallback(self):
        node = SimpleNamespace(available=True, get_tracks=AsyncMock())
        with patch("utils.music_resolver.search_tracks", AsyncMock(return_value=[])):
            with self.assertRaisesRegex(ValueError, "No matching public Audius"):
                await resolve_tracks(prepare_request("Example by Artist", "audius"), native_ready=True, node=node)
        node.get_tracks.assert_not_awaited()

    async def test_playback_queue_provider_remains_consistent(self):
        node = SimpleNamespace(available=True, get_tracks=AsyncMock())
        with patch("utils.music_resolver.search_tracks", AsyncMock(return_value=[])):
            with self.assertRaisesRegex(ValueError, "stop this Audius queue"):
                await resolve_tracks(prepare_request("Example by Artist"), native_ready=True, node=node, queue_backend="audius")
        node.get_tracks.assert_not_awaited()

    async def test_generated_voice_audio_frames(self):
        tone = TestTone()
        frames = [tone.read() for _ in range(100)]
        self.assertTrue(all(len(frame) == 3840 for frame in frames))
        self.assertTrue(any(frames[50]))
        self.assertEqual(tone.read(), b"")
        voice = Mock()
        voice.is_playing.return_value = False
        voice.is_paused.return_value = False
        def play(source, *, after):
            while source.read():
                pass
            after(None)
        voice.play.side_effect = play
        await play_test_tone(voice)
        voice.play.assert_called_once()
        voice.stop.assert_not_called()
