"""Rockstar's optional voice music service; no economy or database changes."""
import asyncio
import logging
import os
from urllib.parse import urlsplit

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
import lavalink

import config
from utils.embeds import branded_embed

log = logging.getLogger(__name__)
QUEUE_LIMIT = 100
NO_MUSIC = "Music is temporarily unavailable. Try again shortly."


def music_embed(title, description):
    return branded_embed(title=title, description=description, section="Music")


def source_query(query):
    """Accept a song search or an HTTPS link from a supported public source."""
    query = query.strip()
    if not query or len(query) > 500:
        raise ValueError("Enter a song name or supported link (up to 500 characters).")
    if any(ord(c) < 32 for c in query):
        raise ValueError("Enter a valid song name or link.")
    if "://" in query or query.lower().startswith(("http:", "https:", "file:", "scsearch:", "ytsearch:")):
        try:
            url = urlsplit(query)
            host = (url.hostname or "").lower()
            allowed = (host in {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"}
                       or host == "bandcamp.com" or host.endswith(".bandcamp.com"))
            if (url.scheme != "https" or not allowed or url.username or url.password
                    or url.port not in (None, 443) or not url.path.strip("/")):
                raise ValueError()
        except ValueError:
            raise ValueError("Use a SoundCloud or Bandcamp HTTPS link, or search by song name.") from None
        return query
    return "scsearch:" + query


def duration(ms):
    seconds = max(0, int(ms) // 1000)
    h, remainder = divmod(seconds, 3600)
    m, s = divmod(remainder, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def track_label(track):
    name = discord.utils.escape_markdown(str(track.title))[:180]
    artist = discord.utils.escape_markdown(str(track.author))[:100]
    return f"**{name}** — {artist}"


def queue_embed(player):
    lines = [f"Now playing: {track_label(player.current)}" if player.current else "Nothing playing."]
    lines.extend(f"{i}. {track_label(t)}" for i, t in enumerate(player.queue[:10], 1))
    if len(player.queue) > 10:
        lines.append(f"…and {len(player.queue) - 10} more.")
    return music_embed(f"Queue • {len(player.queue)} waiting", "\n\n".join(lines))


def now_embed(player):
    if not player.current:
        return music_embed("Music", "Nothing is currently playing.")
    track = player.current
    state = "Paused" if player.paused else "Now playing"
    card = music_embed(state, track_label(track))
    card.add_field(name="Duration", value="Live" if track.is_stream else f"{duration(player.position)} / {duration(track.duration)}")
    card.add_field(name="Queue", value=str(len(player.queue)))
    card.add_field(name="Volume", value=f"{player.volume}%")
    return card


class QueuedPlayer(lavalink.DefaultPlayer):
    @property
    def starting(self):
        # Lavalink.py 5.10 stores the accepted track until TrackStartEvent.
        return self._next is not None

    async def play_track(self, *args, **kwargs):
        try:
            return await super().play_track(*args, **kwargs)
        except Exception:
            self._next = None
            raise


class AudioVoice(discord.VoiceProtocol):
    """Forward Discord voice credentials to the private Lavalink node."""
    def __init__(self, client, channel):
        super().__init__(client, channel)
        self.guild = channel.guild
        self.audio = client.get_cog("Music").audio
        self.ready = asyncio.Event()
        self.gateway_lock = asyncio.Lock()
        self.state_received = self.server_received = False
        self.destroyed = False

    async def _forward(self, event, data):
        async with self.gateway_lock:
            if self.destroyed:
                return
            await self.audio.voice_update_handler({"t": event, "d": data})
            if event == "VOICE_STATE_UPDATE":
                self.state_received = True
            else:
                self.server_received = bool(data.get("endpoint"))
            if self.state_received and self.server_received:
                self.ready.set()

    async def on_voice_server_update(self, data):
        await self._forward("VOICE_SERVER_UPDATE", data)

    async def on_voice_state_update(self, data):
        if not data.get("channel_id"):
            await self._destroy()
            return
        channel = self.guild.get_channel(int(data["channel_id"]))
        if channel is not None:
            self.channel = channel
        await self._forward("VOICE_STATE_UPDATE", data)

    async def connect(self, *, timeout, reconnect, self_deaf=False, self_mute=False):
        self.audio.player_manager.create(guild_id=self.guild.id)
        try:
            await self.guild.change_voice_state(channel=self.channel, self_deaf=True, self_mute=False)
            await asyncio.wait_for(self.ready.wait(), timeout=min(timeout, 15))
            if self.destroyed:
                raise RuntimeError("Voice connection closed.")
        except BaseException:
            try:
                await self.disconnect(force=True)
            except Exception:
                log.warning("Music voice connection cleanup failed")
            raise

    async def disconnect(self, *, force=False):
        try:
            await self.guild.change_voice_state(channel=None)
        finally:
            await self._destroy()

    async def _destroy(self):
        async with self.gateway_lock:
            if self.destroyed:
                return
            self.destroyed = True
            self.ready.set()
            self.cleanup()
            try:
                await self.audio.player_manager.destroy(self.guild.id)
            except Exception:
                log.warning("Music player cleanup failed")


class MusicControls(discord.ui.View):
    def __init__(self, cog, guild_id, session):
        super().__init__(timeout=900)
        self.cog, self.guild_id, self.session = cog, guild_id, session
        for label, action, style in (
            ("Pause / Resume", "toggle", discord.ButtonStyle.secondary),
            ("Skip", "skip", discord.ButtonStyle.primary),
            ("Stop", "stop", discord.ButtonStyle.danger),
            ("Queue", "queue", discord.ButtonStyle.secondary),
        ):
            button = discord.ui.Button(label=label, style=style)
            async def callback(interaction, action=action):
                await self.cog.control(interaction, action, session=self.session)
            button.callback = callback
            self.add_item(button)

    async def interaction_check(self, interaction):
        if interaction.guild_id != self.guild_id:
            await interaction.response.send_message("This music panel is no longer active.", ephemeral=True)
            return False
        return True


class Music(commands.Cog):
    music = app_commands.Group(name="music", description="Rockstar Music playback and queue controls", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        self.audio = None
        self.node = None
        self.locks = {}
        self.idle_tasks = {}

    def lock(self, guild_id):
        return self.locks.setdefault(guild_id, asyncio.Lock())

    @commands.Cog.listener()
    async def on_ready(self):
        if self.audio is not None:
            return
        uri = os.getenv("ROCKSTAR_MUSIC_NODE_URL")
        password = os.getenv("ROCKSTAR_MUSIC_NODE_PASSWORD") or os.getenv("LAVALINK_PASSWORD")
        if not uri or not password:
            log.info("Rockstar Music disabled: optional audio node not configured")
            return
        try:
            url = urlsplit(uri)
            if url.scheme not in {"https", "http"} or not url.hostname or url.path not in {"", "/"}:
                raise ValueError("Invalid audio node URL")
            self.audio = lavalink.Client(self.bot.user.id, player=QueuedPlayer, request_timeout=aiohttp.ClientTimeout(total=15))
            self.audio.add_event_hooks(self)
            self.node = self.audio.add_node(url.hostname, url.port or (443 if url.scheme == "https" else 80),
                                           password, "us", "rockstar-music", ssl=url.scheme == "https")
        except Exception as exc:
            log.error("Rockstar Music initialization failed: %s", type(exc).__name__)
            if self.audio:
                await self.audio.close()
            self.audio = self.node = None

    async def cog_unload(self):
        for task in self.idle_tasks.values():
            task.cancel()
        if self.audio:
            await self.audio.close()

    @lavalink.listener(lavalink.NodeReadyEvent)
    async def node_ready(self, event):
        print("Rockstar Music: audio node authenticated and ready", flush=True)

    @lavalink.listener(lavalink.NodeDisconnectedEvent)
    async def node_disconnected(self, event):
        log.warning("Rockstar Music: audio node disconnected; waiting for reconnect")

    def player(self, guild_id):
        return self.audio.player_manager.get(guild_id) if self.audio else None

    def available(self):
        return self.node is not None and self.node.available

    def voice_channel(self, interaction):
        voice = getattr(interaction.user, "voice", None)
        channel = getattr(voice, "channel", None)
        if not isinstance(channel, discord.VoiceChannel):
            raise ValueError("Join a regular voice channel first.")
        guild = interaction.guild
        if guild.voice_client and guild.voice_client.channel.id != channel.id:
            raise ValueError("Join the voice channel Rockstar is already playing in.")
        return channel

    async def reply(self, interaction, text=None, *, embed=None, view=None, ephemeral=True):
        card = embed or music_embed("Music", text)
        kwargs = dict(embed=card, ephemeral=ephemeral, allowed_mentions=discord.AllowedMentions.none())
        # Discord webhooks require a real View when the view keyword is present.
        if view is not None:
            kwargs["view"] = view
        if interaction.response.is_done():
            await interaction.followup.send(**kwargs)
        else:
            await interaction.response.send_message(**kwargs)

    def cancel_idle(self, guild_id):
        task = self.idle_tasks.pop(guild_id, None)
        if task and task is not asyncio.current_task():
            task.cancel()

    @lavalink.listener(lavalink.TrackStartEvent)
    async def started(self, event):
        player = event.player
        self.cancel_idle(player.guild_id)
        channel_id = player.fetch("text_channel")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is not None:
            try:
                await channel.send(embed=now_embed(player), view=MusicControls(self, player.guild_id, player),
                                   allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    @lavalink.listener(lavalink.TrackExceptionEvent)
    async def track_error(self, event):
        channel_id = event.player.fetch("text_channel")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel:
            try:
                await channel.send(embed=music_embed("Playback error", "This track could not be played. Try another song or link."),
                                   allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    @lavalink.listener(lavalink.QueueEndEvent)
    async def queue_ended(self, event):
        player = event.player
        self.cancel_idle(player.guild_id)
        async def disconnect_idle():
            try:
                await asyncio.sleep(120)
                async with self.lock(player.guild_id):
                    guild = self.bot.get_guild(player.guild_id)
                    if guild and guild.voice_client and self.player(player.guild_id) is player and not player.current and not player.queue:
                        await guild.voice_client.disconnect(force=True)
            except asyncio.CancelledError:
                pass
            except Exception:
                log.warning("Music idle disconnect failed")
            finally:
                if self.idle_tasks.get(player.guild_id) is asyncio.current_task():
                    self.idle_tasks.pop(player.guild_id, None)
        self.idle_tasks[player.guild_id] = asyncio.create_task(disconnect_idle())

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.bot or before.channel is None or before.channel == after.channel:
            return
        guild = member.guild
        async with self.lock(guild.id):
            voice = guild.voice_client
            if isinstance(voice, AudioVoice) and voice.channel == before.channel:
                if not any(not m.bot for m in before.channel.members):
                    self.cancel_idle(guild.id)
                    try:
                        await voice.disconnect(force=True)
                    except Exception:
                        log.warning("Music empty-channel disconnect failed")

    @app_commands.command(name="play", description="Play or queue a song from SoundCloud or Bandcamp")
    @app_commands.guild_only()
    @app_commands.describe(query="Song name and artist, or supported music link")
    async def play(self, interaction: discord.Interaction, query: str):
        await self.play_song(interaction, query)

    @music.command(name="play", description="Play or queue a song from SoundCloud or Bandcamp")
    @app_commands.describe(query="Song name and artist, or supported music link")
    async def group_play(self, interaction: discord.Interaction, query: str):
        await self.play_song(interaction, query)

    async def play_song(self, interaction, query):
        if not self.available():
            await self.reply(interaction, NO_MUSIC)
            return
        try:
            query = source_query(query)
            self.voice_channel(interaction)
        except ValueError as exc:
            await self.reply(interaction, str(exc))
            return
        await interaction.response.defer(thinking=True)
        try:
            async with self.lock(interaction.guild_id):
                channel = self.voice_channel(interaction)
                result = await self.node.get_tracks(query)
                if result.load_type == lavalink.LoadType.ERROR:
                    log.warning("Music source could not load a track")
                    await self.reply(interaction, "The music provider couldn't load that track. Try a different song, a direct SoundCloud link, or a Bandcamp track link.")
                    return
                tracks = [track for track in result.tracks if track.source_name in {"soundcloud", "bandcamp"}]
                if not tracks:
                    await self.reply(interaction, "No playable tracks found. Try a different search or a direct SoundCloud/Bandcamp track link.")
                    return
                if result.load_type != lavalink.LoadType.PLAYLIST:
                    tracks = tracks[:1]
                # Recheck voice membership after the remote search.
                channel = self.voice_channel(interaction)
                player = self.player(interaction.guild_id)
                available = QUEUE_LIMIT - len(player.queue) if player else QUEUE_LIMIT
                if available <= 0:
                    await self.reply(interaction, "The queue is full (100 waiting tracks).")
                    return
                tracks = tracks[:available]
                if not interaction.guild.voice_client:
                    perms = channel.permissions_for(interaction.guild.me)
                    if not perms.connect or not perms.speak:
                        raise ValueError("Rockstar needs Connect and Speak permissions in your voice channel.")
                    await channel.connect(cls=AudioVoice, self_deaf=True, timeout=15)
                player = self.player(interaction.guild_id)
                self.cancel_idle(interaction.guild_id)
                player.store("text_channel", interaction.channel_id)
                for track in tracks:
                    player.add(track, requester=interaction.user.id)
                if not player.is_playing and not player.starting:
                    await player.play(pause=False)
                await self.reply(interaction, embed=music_embed("Added to queue", track_label(tracks[0]) if len(tracks) == 1 else f"Added {len(tracks)} tracks."), ephemeral=False)
        except ValueError as exc:
            await self.reply(interaction, str(exc))
        except Exception as exc:
            log.warning("Music playback request failed: %s", type(exc).__name__)
            await self.reply(interaction, "Couldn't start playback. Check voice permissions and try another track.")

    async def control(self, interaction, action, value=None, session=None):
        if not config.BOT_ENABLED and interaction.user.id != config.OWNER_ID:
            await self.reply(interaction, "Rockstar is currently disabled.")
            return
        if not self.available():
            await self.reply(interaction, NO_MUSIC)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.lock(interaction.guild_id):
                self.voice_channel(interaction)
                player = self.player(interaction.guild_id)
                if not player or not interaction.guild.voice_client or (session is not None and session is not player):
                    raise ValueError("No active music session. Use /play to start one.")
                if action in {"pause", "resume", "toggle", "skip", "now"} and not player.current:
                    raise ValueError("Nothing is currently playing.")
                if action == "skip" and player.starting:
                    raise ValueError("Wait for the next track to start before skipping.")
                if action == "queue":
                    await self.reply(interaction, embed=queue_embed(player))
                    return
                if action == "now":
                    await self.reply(interaction, embed=now_embed(player), view=MusicControls(self, interaction.guild_id, player))
                    return
                if action in {"pause", "resume", "toggle"}:
                    paused = action == "pause" or (action == "toggle" and not player.paused)
                    await player.set_pause(paused)
                    message = "Paused." if paused else "Resumed."
                elif action == "skip":
                    # Skip must advance even when single-track repeat is active.
                    if player.loop == 1:
                        player.set_loop(0)
                    await player.skip()
                    message = "Skipped."
                elif action in {"stop", "leave"}:
                    self.cancel_idle(interaction.guild_id)
                    player.queue.clear()
                    player.set_loop(0)
                    await interaction.guild.voice_client.disconnect(force=True)
                    message = "Stopped playback, cleared the queue and left voice."
                elif action == "volume":
                    await player.set_volume(value)
                    message = f"Volume: {value}%."
                elif action == "loop":
                    player.set_loop(value)
                    message = f"Loop: {('off', 'track', 'queue')[value]}."
                elif action == "shuffle":
                    player.set_shuffle(not player.shuffle)
                    message = f"Shuffle {'enabled' if player.shuffle else 'disabled'}."
                elif action == "clear":
                    player.queue.clear()
                    message = "Cleared the waiting queue."
                else:
                    raise ValueError("Unknown music control.")
                await self.reply(interaction, message)
        except ValueError as exc:
            await self.reply(interaction, str(exc))
        except Exception as exc:
            log.warning("Music control failed: %s", type(exc).__name__)
            await self.reply(interaction, "Couldn't complete that music action. Try again.")

    @music.command(name="pause", description="Pause the current song")
    async def pause(self, interaction: discord.Interaction):
        await self.control(interaction, "pause")

    @music.command(name="resume", description="Resume the current song")
    async def resume(self, interaction: discord.Interaction):
        await self.control(interaction, "resume")

    @music.command(name="skip", description="Skip the current song")
    async def skip(self, interaction: discord.Interaction):
        await self.control(interaction, "skip")

    @music.command(name="stop", description="Stop music, clear the queue and disconnect")
    async def stop(self, interaction: discord.Interaction):
        await self.control(interaction, "stop")

    @music.command(name="queue", description="View the current song and upcoming tracks")
    async def queue(self, interaction: discord.Interaction):
        await self.control(interaction, "queue")

    @music.command(name="nowplaying", description="Show the current song and music controls")
    async def nowplaying(self, interaction: discord.Interaction):
        await self.control(interaction, "now")

    @music.command(name="volume", description="Change music volume from 0 to 100 percent")
    async def volume(self, interaction: discord.Interaction, percent: app_commands.Range[int, 0, 100]):
        await self.control(interaction, "volume", percent)

    @music.command(name="loop", description="Repeat the current song or the queue")
    @app_commands.choices(mode=[app_commands.Choice(name="Off", value=0), app_commands.Choice(name="Track", value=1), app_commands.Choice(name="Queue", value=2)])
    async def loop(self, interaction: discord.Interaction, mode: app_commands.Choice[int]):
        await self.control(interaction, "loop", mode.value)

    @music.command(name="shuffle", description="Toggle shuffled playback of queued tracks")
    async def shuffle(self, interaction: discord.Interaction):
        await self.control(interaction, "shuffle")

    @music.command(name="clear", description="Clear upcoming tracks without stopping the current song")
    async def clear(self, interaction: discord.Interaction):
        await self.control(interaction, "clear")


async def setup(bot):
    await bot.add_cog(Music(bot))
