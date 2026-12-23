"""Experimental music module using the same Lavaplayer engine as JMusicBot."""
import asyncio
import logging
import re
from urllib.parse import urlsplit

import discord
from discord import app_commands
from discord.ext import commands
import wavelink

from utils.embeds import branded_embed
from utils.music_backend import MusicBackend
from utils import native_youtube as native

LOG = logging.getLogger(__name__)
QUEUE_LIMIT = 75
HOSTS = {"youtube.com", "www.youtube.com", "music.youtube.com", "m.youtube.com",
         "youtu.be", "soundcloud.com", "www.soundcloud.com", "m.soundcloud.com", "on.soundcloud.com", "snd.sc"}


def queries(query):
    query = query.strip()
    if not query or len(query) > 300:
        raise ValueError("Enter a song name or a supported music URL (max 300 characters).")
    if "://" in query or query.startswith("//"):
        url = urlsplit(query)
        host = url.hostname or ""
        if (url.scheme != "https" or url.username or url.password or url.port not in (None, 443)
                or (host not in HOSTS and not host.endswith(".bandcamp.com"))):
            raise ValueError("Use an HTTPS YouTube, SoundCloud, or Bandcamp track/playlist URL.")
        return [query]
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", query):
        raise ValueError("Enter a plain song name or a supported HTTPS music URL.")
    return ["scsearch:" + query]


def label(track):
    return discord.utils.escape_markdown(str(track.title))[:160] + " — " + discord.utils.escape_markdown(str(track.author))[:100]


def duration(ms):
    minutes, seconds = divmod(max(0, ms // 1000), 60)
    return f"{minutes}:{seconds:02}"


class Music(commands.Cog):
    music = app_commands.Group(name="music", description="Music playback controls and diagnostics", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        self.backend = MusicBackend(bot)
        self.locks = {}
        self.channels = {}
        self.native_sessions = {}
        self.native_probe = None
        self.native_extract_guard = asyncio.Semaphore(2)

    async def cog_load(self):
        # Start asynchronously after Discord is ready; a music failure never blocks other cogs.
        self.backend.start()
        self.native_probe=asyncio.create_task(native.probe())

    async def cog_unload(self):
        if self.native_probe:
            self.native_probe.cancel()
        for session in list(self.native_sessions.values()):
            await session.disconnect()
        await self.backend.close()

    def lock(self, guild_id):
        return self.locks.setdefault(guild_id, asyncio.Lock())

    async def send(self, interaction, title, description, private=False):
        embed = branded_embed(title=title, description=description, section="Music")
        kwargs = dict(embed=embed, ephemeral=private, allowed_mentions=discord.AllowedMentions.none())
        if interaction.response.is_done():
            await interaction.followup.send(**kwargs)
        else:
            await interaction.response.send_message(**kwargs)

    def voice_channel(self, interaction):
        voice = getattr(interaction.user, "voice", None)
        return getattr(voice, "channel", None)

    async def player(self, interaction):
        player = interaction.guild.voice_client
        session=self.native_sessions.get(interaction.guild_id)
        if session and session.vc is player and session.connected:
            player=session
        if not isinstance(player, (wavelink.Player,native.NativeSession)) or not player.connected:
            await self.send(interaction, "Music", "Rockstar is not connected to voice.", True)
            return None
        if self.voice_channel(interaction) != player.channel:
            await self.send(interaction, "Music", "Join Rockstar's voice channel to control playback.", True)
            return None
        return player

    @app_commands.command(name="play", description="Play or queue music by name or supported URL")
    @app_commands.guild_only()
    @app_commands.checks.cooldown(2, 10.0, key=lambda i: (i.guild_id, i.user.id))
    @app_commands.describe(song="Song name or music link")
    async def play(self, interaction: discord.Interaction, song: str):
        query=song.strip()
        channel = self.voice_channel(interaction)
        if not isinstance(channel, discord.VoiceChannel):
            await self.send(interaction, "Music", "Join a regular voice channel first.", True)
            return
        try:
            identifiers = queries(query)
        except (ValueError, UnicodeError):
            await self.send(interaction, "Invalid request", "Enter a song title or HTTPS YouTube, SoundCloud, or Bandcamp URL (max 300 characters).", True)
            return
        permissions = channel.permissions_for(interaction.guild.me)
        if not permissions.connect or not permissions.speak:
            await self.send(interaction, "Music", "Rockstar needs Connect and Speak permissions in that channel.", True)
            return
        is_url="://" in query or query.startswith("//")
        is_youtube=is_url and urlsplit(query).hostname in native.YT_HOSTS
        is_soundcloud=is_url and urlsplit(query).hostname in native.SC_HOSTS
        existing=interaction.guild.voice_client
        active_native=self.native_sessions.get(interaction.guild_id)
        native_connected=bool(active_native and active_native.vc is existing and active_native.connected)
        fallback_notice=""
        # Native SoundCloud is first for names; YouTube is an alternative.
        # Keep an active session's engine consistent; explicit links never silently substitute another track.
        if is_youtube or is_soundcloud or (not is_url and (existing is None or native_connected)):
            fallback=not is_url and existing is None
            result=await self.play_native(interaction,channel,query,fallback=fallback)
            if result is not False:
                return
            fallback_notice="\nNative search unavailable — trying legacy audio engine."

        if not self.backend.ready:
            self.backend.start()
            await self.send(interaction, "Music backend", "The audio engine is starting or unavailable. Try /music status, then retry /play.", True)
            return
        if not interaction.response.is_done():
            await interaction.response.defer(thinking=True)
        async with self.lock(interaction.guild_id):
            if self.voice_channel(interaction) != channel:
                await self.send(interaction, "Music", "Your voice channel changed. Try again.", True)
                return
            player = interaction.guild.voice_client
            if player is not None and (not isinstance(player, wavelink.Player) or player.channel != channel):
                await self.send(interaction, "Music", "Join Rockstar's current voice channel first, and use /music stop before switching audio engines.", True)
                return
            results = []
            for identifier in identifiers:
                try:
                    results = await asyncio.wait_for(wavelink.Pool.fetch_tracks(identifier, node=self.backend.node), 20)
                    if results:
                        break
                except Exception as exc:
                    LOG.info("Music search failed (%s)", type(exc).__name__)
            if not results:
                await self.send(interaction, "No playable results", "Both native and legacy searches failed. Try a different track or paste an authorized SoundCloud or Bandcamp link.", True)
                return
            if self.voice_channel(interaction) != channel:
                await self.send(interaction, "Music", "Your voice channel changed. Try again.", True)
                return
            playlist = isinstance(results, wavelink.Playlist)
            tracks = list(results.tracks) if playlist else [results[0]]
            tracks = tracks[:QUEUE_LIMIT]
            if not tracks:
                await self.send(interaction, "Music", "No tracks were found.", True)
                return
            new_player = player is None
            try:
                if new_player:
                    player = await channel.connect(cls=wavelink.Player, timeout=20, self_deaf=True)
                    player.autoplay = wavelink.AutoPlayMode.partial
                available = QUEUE_LIMIT - len(player.queue)
                if available <= 0:
                    await self.send(interaction, "Music", "Queue is full (75 waiting tracks).", True)
                    return
                tracks = tracks[:available]
                self.channels[interaction.guild_id] = interaction.channel_id
                if player.current is None:
                    first, *waiting = tracks
                    player.queue.put(waiting)
                    await player.play(first, volume=50 if new_player else player.volume)
                    await self.send(interaction, "Playback requested", f"{label(first)}\nSource: {first.source} • {len(waiting)} more queued.{fallback_notice}")
                else:
                    player.queue.put(tracks)
                    await self.send(interaction, "Added to queue", f"{len(tracks)} track(s). Next added: {label(tracks[0])}")
            except Exception as exc:
                LOG.warning("Music playback request failed: %s", type(exc).__name__)
                if new_player and isinstance(player, wavelink.Player):
                    try:
                        await player.disconnect()
                    except Exception:
                        pass
                await self.send(interaction, "Playback failed", "The voice connection or audio source failed. Try a SoundCloud link or check /music status.", True)

    async def play_native(self,interaction,channel,query,fallback=False):
        await interaction.response.defer(thinking=True)
        async with self.lock(interaction.guild_id):
            if self.voice_channel(interaction)!=channel:
                await self.send(interaction,"Music","Your voice channel changed. Try again.",True)
                return
            existing=interaction.guild.voice_client
            session=self.native_sessions.get(interaction.guild_id)
            if existing and (not session or session.vc is not existing or session.channel!=channel):
                await self.send(interaction,"Music","Stop the current player with /music stop before switching audio engines; join its voice channel first.",True)
                return
            if session and len(session.queue)>=QUEUE_LIMIT:
                await self.send(interaction,"Music","Queue is full.",True)
                return
            is_url="://" in query or query.startswith("//")
            if is_url:
                providers=["soundcloud"] if urlsplit(query).hostname in native.SC_HOSTS else ["youtube"]
            else:
                providers=["soundcloud","youtube"]
            track=url=None
            failures=[]
            for provider in providers:
                try:
                    async with self.native_extract_guard:
                        track,url=await native.resolve(query,provider)
                    break
                except (native.AudioError,asyncio.TimeoutError) as exc:
                    failures.append(provider+": "+(str(exc) or "timed out"))
                except Exception as exc:
                    LOG.warning("Native %s extraction failed: %s",provider,type(exc).__name__)
                    failures.append(provider+": extraction failed")
            if track is None:
                if fallback:
                    LOG.warning("Native playback unavailable: %s","; ".join(failures))
                    return False
                await self.send(interaction,"No playable stream","\n".join(failures),True)
                return
            if self.voice_channel(interaction)!=channel:
                await self.send(interaction,"Music","Your voice channel changed. Try again.",True)
                return
            try:
                if not existing or not session or not session.connected:
                    voice=await channel.connect(timeout=20,self_deaf=True)
                    async def notify(message):
                        dest=self.bot.get_channel(self.channels.get(interaction.guild_id,0))
                        if dest:
                            try: await dest.send("⭐ "+message,allowed_mentions=discord.AllowedMentions.none())
                            except discord.HTTPException: pass
                    session=native.NativeSession(voice,notify)
                    self.native_sessions[interaction.guild_id]=session
                self.channels[interaction.guild_id]=interaction.channel_id
                queued=session.enqueue(track,url)
                await self.send(interaction,"Added to queue" if queued else "Playback requested",
                                label(track)+"\nSource: "+track.source.title())
            except Exception as exc:
                LOG.warning("Native voice connection failed: %s",type(exc).__name__)
                await self.send(interaction,"Playback failed","Discord voice connection failed. Try SoundCloud or /music status.",True)

    @music.command(name="status", description="Check whether the experimental audio engine is available")
    async def status(self, interaction: discord.Interaction):
        state = "Ready (voice playback still needs testing)" if self.backend.ready else ("Disconnected — retry /play" if self.backend.state == "Ready" else self.backend.state)
        if self.backend.ready:
            state += "\nSources: " + ", ".join(self.backend.sources)
        state += "\nNative YouTube: " + native.PROBE_STATE + "\nNative SoundCloud: " + native.SC_PROBE_STATE
        await self.send(interaction, "Music status", state, True)

    @music.command(name="queue", description="Show the current song and upcoming tracks")
    async def queue(self, interaction: discord.Interaction):
        player = await self.player(interaction)
        if player is None:
            return
        lines = ["Now: " + label(player.current) if player.current else "Nothing playing."]
        lines.extend(f"{n}. {label(track)}" for n, track in enumerate(list(player.queue)[:10], 1))
        if len(player.queue) > 10:
            lines.append(f"…and {len(player.queue) - 10} more.")
        await self.send(interaction, "Queue", "\n".join(lines))

    @music.command(name="nowplaying", description="Show the currently playing track")
    async def nowplaying(self, interaction: discord.Interaction):
        player = await self.player(interaction)
        if player is None:
            return
        track = player.current
        if not track:
            await self.send(interaction, "Music", "Nothing playing.", True)
            return
        time = "Live" if track.is_stream else f"{duration(player.position)} / {duration(track.length)}"
        await self.send(interaction, "Paused" if player.paused else "Now playing", f"{label(track)}\n{time} • Volume {player.volume}%")

    @music.command(name="pause", description="Pause the current track")
    async def pause(self, interaction: discord.Interaction):
        player = await self.player(interaction)
        if player and player.current:
            await player.pause(True)
            await self.send(interaction, "Paused", "Playback paused.")
        elif player:
            await self.send(interaction, "Music", "Nothing playing.", True)

    @music.command(name="resume", description="Resume the current track")
    async def resume(self, interaction: discord.Interaction):
        player = await self.player(interaction)
        if player and player.current:
            await player.pause(False)
            await self.send(interaction, "Resumed", "Playback resumed.")
        elif player:
            await self.send(interaction, "Music", "Nothing playing.", True)

    @music.command(name="skip", description="Skip to the next queued song")
    async def skip(self, interaction: discord.Interaction):
        player = await self.player(interaction)
        if player and player.current:
            await player.skip(force=True)
            await self.send(interaction, "Skipped", "Skipping the current track.")
        elif player:
            await self.send(interaction, "Music", "Nothing playing.", True)

    @music.command(name="stop", description="Clear the queue and disconnect Rockstar")
    async def stop(self, interaction: discord.Interaction):
        player = await self.player(interaction)
        if player:
            async with self.lock(interaction.guild_id):
                if isinstance(player,native.NativeSession):
                    self.native_sessions.pop(interaction.guild_id,None)
                else:
                    player.autoplay = wavelink.AutoPlayMode.disabled
                player.queue.reset()
                await player.disconnect()
                self.channels.pop(interaction.guild_id, None)
            await self.send(interaction, "Stopped", "Queue cleared and disconnected.")

    @music.command(name="volume", description="Set playback volume from 0 to 100")
    async def volume(self, interaction: discord.Interaction, percent: app_commands.Range[int, 0, 100]):
        player = await self.player(interaction)
        if player:
            await player.set_volume(percent)
            await self.send(interaction, "Volume", f"Set to {percent}%.")

    @music.command(name="shuffle", description="Shuffle the upcoming queue")
    async def shuffle(self, interaction: discord.Interaction):
        player = await self.player(interaction)
        if player:
            player.queue.shuffle()
            await self.send(interaction, "Queue shuffled", f"{len(player.queue)} tracks waiting.")

    @music.command(name="loop", description="Enable or disable looping the current track")
    async def loop(self, interaction: discord.Interaction, enabled: bool):
        player = await self.player(interaction)
        if player:
            if isinstance(player,native.NativeSession):
                player.loop_enabled=enabled
            else:
                player.queue.mode = wavelink.QueueMode.loop if enabled else wavelink.QueueMode.normal
            await self.send(interaction, "Loop", "Enabled." if enabled else "Disabled.")

    @commands.Cog.listener()
    async def on_wavelink_inactive_player(self, player):
        if player.guild and player.guild.voice_client is player:
            async with self.lock(player.guild.id):
                if player.guild.voice_client is player:
                    player.autoplay = wavelink.AutoPlayMode.disabled
                    player.queue.reset()
                    await player.disconnect()
                    self.channels.pop(player.guild.id, None)

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload):
        player = payload.player
        if not player or not player.guild:
            return
        player.queue.mode = wavelink.QueueMode.normal  # Never repeat a failed track.
        LOG.warning("Music track failed (source=%s)", payload.track.source)
        channel = self.bot.get_channel(self.channels.get(player.guild.id, 0))
        if channel:
            try:
                await channel.send("⭐ Rockstar couldn't stream that track. If YouTube requires login, paste a SoundCloud link into /play.",
                                   allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass


async def setup(bot):
    await bot.add_cog(Music(bot))
