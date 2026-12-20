"""A private, bounded Lavalink subprocess. No external node or Discord token."""
import asyncio
import hashlib
import logging
import os
from pathlib import Path
import secrets
import shutil
import tempfile

import aiohttp
import wavelink

LOG = logging.getLogger(__name__)
VERSION = "4.2.2"
JAR_URL = f"https://github.com/lavalink-devs/Lavalink/releases/download/{VERSION}/Lavalink.jar"
JAR_SHA256 = "8cb801e591072c3689fafd71ccf571a95a4ead3cc35dfc045e157d763d89119a"
PLUGIN_URL = "https://github.com/lavalink-devs/youtube-source/releases/download/1.18.2/youtube-plugin-1.18.2.jar"
PLUGIN_SHA256 = "dd4b3bce50dbc7582c80776bad47bad87bef1dc683c69d66ab4a084aa3006238"
NODE_URI = "http://127.0.0.1:2333"
CONFIG = Path(__file__).resolve().parents[1] / "music_backend" / "application.yml"


class MusicBackend:
    def __init__(self, bot):
        self.bot = bot
        self.task = None
        self.process = None
        self.node = None
        self.session = None
        self.directory = None
        self.state = "Not started"
        self.sources = []
        self.password = secrets.token_urlsafe(32)

    @property
    def ready(self):
        return (self.node is not None and self.node.status == wavelink.NodeStatus.CONNECTED
                and self.process is not None and self.process.returncode is None)

    def start(self):
        if self.task is None or self.task.done():
            if not self.ready:
                self.task = asyncio.create_task(self._start())

    async def _download(self, path, url, sha256):
        # Fixed, official release URL; no authenticated user data leaves the bot.
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120), trust_env=True) as session:
            async with session.get(url) as response:
                response.raise_for_status()
                count = 0
                digest = hashlib.sha256()
                with path.open("wb") as out:
                    async for chunk in response.content.iter_chunked(1024 * 1024):
                        count += len(chunk)
                        if count > 120 * 1024 * 1024:
                            raise RuntimeError("Unexpected audio engine size")
                        digest.update(chunk)
                        out.write(chunk)
        if digest.hexdigest() != sha256:
            raise RuntimeError("Audio release checksum mismatch")

    async def _start(self):
        await self.bot.wait_until_ready()
        self.state = "Starting"
        try:
            await self._cleanup()
            if not shutil.which("java"):
                raise RuntimeError("Java is not available")
            self.directory = tempfile.TemporaryDirectory(prefix="rockstar-audio-")
            root = Path(self.directory.name)
            shutil.copyfile(CONFIG, root / "application.yml")
            jar = root / "Lavalink.jar"
            await self._download(jar, JAR_URL, JAR_SHA256)
            plugins = root / "plugins"
            plugins.mkdir()
            try:
                await self._download(plugins / "youtube-plugin-1.18.2.jar", PLUGIN_URL, PLUGIN_SHA256)
            except Exception as exc:
                (plugins / "youtube-plugin-1.18.2.jar").unlink(missing_ok=True)
                LOG.warning("YouTube plugin unavailable; other sources remain enabled (%s)", type(exc).__name__)
            # Never inherit Discord/database credentials or old external node settings.
            env = {key: os.environ[key] for key in ("PATH", "HOME", "JAVA_HOME", "LANG") if key in os.environ}
            env["ROCKSTAR_PRIVATE_AUDIO_PASSWORD"] = self.password
            self.process = await asyncio.create_subprocess_exec(
                "java", "-Xms64m", "-Xmx256m", "-XX:ActiveProcessorCount=2",
                "-jar", str(jar), cwd=str(root), env=env,
            )
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25))
            for _ in range(90):
                if self.process.returncode is not None:
                    raise RuntimeError("Audio engine exited")
                try:
                    async with self.session.get(
                        f"{NODE_URI}/v4/info", headers={"Authorization": self.password},
                        timeout=aiohttp.ClientTimeout(total=2),
                    ) as response:
                        if response.status == 200:
                            info = await response.json()
                            self.sources = info.get("sourceManagers", [])
                            LOG.info("Rockstar local audio backend: %s; sources=%s",
                                     info.get("version", {}).get("semver"), self.sources)
                            break
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    pass
                await asyncio.sleep(1)
            else:
                raise RuntimeError("Audio engine did not start in time")
            self.node = wavelink.Node(uri=NODE_URI, password=self.password,
                                      client=self.bot, identifier="rockstar-local",
                                      session=self.session, retries=2,
                                      inactive_player_timeout=120)
            await asyncio.wait_for(wavelink.Pool.connect(nodes=[self.node], client=self.bot), 35)
            for _ in range(20):
                if self.ready:
                    break
                await asyncio.sleep(1)
            else:
                raise RuntimeError("Audio node websocket unavailable")
            self.state = "Ready"
            print("Rockstar music backend ready (private Lavalink " + VERSION + ")", flush=True)
        except asyncio.CancelledError:
            await self._cleanup()
            raise
        except Exception as exc:
            self.state = "Unavailable — check Railway logs"
            LOG.warning("Rockstar audio startup failed: %s: %s", type(exc).__name__, str(exc))
            await self._cleanup()

    async def _cleanup(self):
        if self.node is not None:
            try:
                await asyncio.wait_for(self.node.close(eject=True), 8)
            except Exception:
                LOG.warning("Audio node cleanup failed")
            self.node = None
        if self.session is not None:
            await self.session.close()
            self.session = None
        if self.process is not None:
            if self.process.returncode is None:
                self.process.terminate()
                try:
                    await asyncio.wait_for(self.process.wait(), 8)
                except asyncio.TimeoutError:
                    self.process.kill()
                    await self.process.wait()
            self.process = None
        if self.directory is not None:
            self.directory.cleanup()
            self.directory = None

    async def close(self):
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self._cleanup()
