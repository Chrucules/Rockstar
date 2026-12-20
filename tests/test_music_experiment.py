import unittest
from cogs.music import queries, Music, QUEUE_LIMIT
from utils.music_backend import MusicBackend
from types import SimpleNamespace


class MusicTests(unittest.TestCase):
    def test_search_selection(self):
        self.assertEqual(queries("  Test song  ", "auto"), ["ytsearch:Test song", "scsearch:Test song"])
        self.assertEqual(queries("Test", "soundcloud"), ["scsearch:Test"])
        self.assertEqual(queries("Test", "youtube"), ["ytsearch:Test"])

    def test_allowlisted_links(self):
        for url in ("https://youtu.be/abc", "https://soundcloud.com/artist/track",
                    "https://artist.bandcamp.com/track/test"):
            self.assertEqual(queries(url, "auto"), [url])

    def test_reject_untrusted_requests(self):
        for query in ("https://127.0.0.1/", "https://youtube.com.evil.example/a",
                      "http://youtube.com/watch?v=a", "https://youtube.com:1234/",
                      "https://user:pass@youtube.com/", "file:///etc/passwd",
                      "//youtube.com/test", "ytsearch:abc", "", "x" * 301):
            with self.subTest(query=query), self.assertRaises(ValueError):
                queries(query, "auto")

    def test_backend_has_no_credentials_or_process_until_started(self):
        backend = MusicBackend(SimpleNamespace())
        self.assertFalse(backend.ready)
        self.assertIsNone(backend.process)
        self.assertIsNone(backend.task)
        self.assertGreater(len(backend.password), 30)

    def test_command_registration(self):
        cog = Music(SimpleNamespace())
        commands = {command.name: command for command in cog.get_app_commands()}
        self.assertEqual(set(commands), {"play", "music"})
        self.assertEqual({cmd.name for cmd in commands["music"].commands},
                         {"status", "queue", "nowplaying", "pause", "resume", "skip",
                          "stop", "volume", "shuffle", "loop"})
        self.assertEqual(QUEUE_LIMIT, 75)
