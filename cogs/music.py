"""Rockstar's optional voice music service; no economy or database changes."""
import asyncio
import logging
import os
import shutil
from urllib.parse import urlsplit

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
import lavalink

import config
from utils.embeds import branded_embed
from utils.audius_music import NativePlayer, search_tracks, discover_tracks, probe_audio
from utils.music_links import resolve_listen_request
from utils.recording_match import MusicBrainz, parse_playlist, MAX_CSV_BYTES
from utils.music_resolver import source_query, prepare_request, identify_request, resolve_tracks
from utils.voice_diagnostics import play_test_tone
from utils.youtube_music import resolve_test_track, ready as youtube_test_ready

log = logging.getLogger(__name__)
QUEUE_LIMIT = 100
NO_MUSIC = "Music is temporarily unavailable. Try again shortly."
WATCH_TOGETHER_ID = 880218394199220334


def music_embed(title, description):
    return branded_embed(title=title, description=description, section="Music")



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
    card.add_field(name="Source", value=str(getattr(track, "source_name", "unknown")).title())
    card.add_field(name="Queue", value=str(len(player.queue)))
    card.add_field(name="Volume", value=f"{player.volume}%")
    return card


class QueuedPlayer(lavalink.DefaultPlayer):
    @property
    def starting(self):
        # Lavalink.py stores the accepted track until TrackStartEvent.
        return self._next is not None

    async def play_track(self, *args, **kwargs):
        try:
            return await super().play_track(*args, **kwargs)
        except Exception:
            self._next = None
            raise

    async def stop(self):
        try:
            await super().stop()
        finally:
            self._next = None

    async def handle_event(self, event):
        if isinstance(event, (lavalink.TrackExceptionEvent, lavalink.TrackStuckEvent)):
            self.set_loop(0)
            self.store("failed_track", event.track)
        elif isinstance(event, lavalink.TrackEndEvent) and getattr(event.reason, "name", "") == "LOAD_FAILED":
            self.set_loop(0)
        await super().handle_event(event)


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


class NativeStartError(ValueError):
    """A public recording was located but could not be decoded/started."""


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


class ListeningLinks(discord.ui.View):
    """Launch only official service players; no arbitrary download or audio relay."""
    def __init__(self, request):
        super().__init__(timeout=600)
        if request.spotify:
            self.add_item(discord.ui.Button(
                label="Search Spotify" if request.kind == "search" else "Open Spotify",
                url=request.spotify))
        if request.youtube:
            self.add_item(discord.ui.Button(
                label="Search YouTube" if request.kind == "search" else "Open YouTube",
                url=request.youtube))
            self.add_item(discord.ui.Button(label="Watch Together", style=discord.ButtonStyle.primary, custom_id="rockstar:music:watch"))
            self.children[-1].callback = self.watch

    async def watch(self, interaction):
        if not config.BOT_ENABLED and interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("Rockstar is currently disabled.", ephemeral=True)
            return
        # Never create a server invite just from a song search. Only a direct
        # button press by an entitled voice member creates a limited invitation.
        guild = interaction.guild
        voice = getattr(interaction.user, "voice", None)
        channel = getattr(voice, "channel", None)
        fallback = ("Join a voice channel, open the Activities menu, and select **Watch Together**. "
                    "Search for your song or paste the YouTube video link there.")
        if guild is None or not isinstance(channel, discord.VoiceChannel):
            await interaction.response.send_message(fallback, ephemeral=True)
            return
        perms = channel.permissions_for(interaction.user)
        bot_perms = channel.permissions_for(guild.me)
        if not perms.connect or not perms.use_embedded_activities or not perms.create_instant_invite or not bot_perms.create_instant_invite:
            await interaction.response.send_message(fallback, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            invite = await channel.create_invite(
                max_age=300, max_uses=1, unique=True, temporary=False,
                target_type=discord.InviteTarget.embedded_application,
                target_application_id=WATCH_TOGETHER_ID,
                reason="Rockstar Music: member requested Watch Together")
        except discord.HTTPException:
            await interaction.followup.send(fallback, ephemeral=True)
            return
        await interaction.followup.send(
            f"[Start Watch Together]({invite.url})\nThis private, single-use invite expires in five minutes. "
            "Once open, enter the song name or video link. Other voice-channel members can join the activity.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class Music(commands.Cog):
    music = app_commands.Group(name="music", description="Rockstar Music playback and queue controls", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        self.audio = None
        self.node = None
        self.locks = {}
        self.idle_tasks = {}
        self.native_players = {}
        self.native_ready = False
        self.native_checked = False
        self.probe_task = None
        self.audius_verified = False
        self.youtube_test_cooldown = commands.Cooldown(1, 60.0)
        self.recordings = MusicBrainz()

    def lock(self, guild_id):
        return self.locks.setdefault(guild_id, asyncio.Lock())

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.native_checked:
            self.native_checked = True
            try:
                import nacl
                import davey
                if not shutil.which("ffmpeg"):
                    raise RuntimeError("FFmpeg missing")
                if not discord.opus.is_loaded():
                    discord.opus.load_opus("libopus.so.0")
                self.native_ready = True
                print("Rockstar Music: native encrypted voice and FFmpeg ready", flush=True)
                print(f"Rockstar Music: YouTube test dependencies {'ready' if youtube_test_ready() else 'unavailable'}", flush=True)
                self.probe_task = asyncio.create_task(self.verify_audius())
            except Exception as exc:
                print(f"Rockstar Music: native voice unavailable ({type(exc).__name__})", flush=True)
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

    async def verify_audius(self):
        try:
            self.audius_verified = await asyncio.wait_for(probe_audio(), 45)
            print("Rockstar Music: Audius public audio retrieved and decoded successfully", flush=True)
        except Exception as exc:
            print(f"Rockstar Music: Audius source probe failed ({type(exc).__name__})", flush=True)

    async def cog_unload(self):
        if self.probe_task:
            self.probe_task.cancel()
        for task in list(self.idle_tasks.values()):
            task.cancel()
        for player in list(self.native_players.values()):
            await player.close()
        self.native_players.clear()
        if self.audio:
            await self.audio.close()

    @lavalink.listener(lavalink.NodeReadyEvent)
    async def node_ready(self, event):
        print("Rockstar Music: audio node authenticated and ready", flush=True)

    @lavalink.listener(lavalink.NodeDisconnectedEvent)
    async def node_disconnected(self, event):
        log.warning("Rockstar Music: audio node disconnected; waiting for reconnect")

    def player(self, guild_id):
        return self.native_players.get(guild_id) or (self.audio.player_manager.get(guild_id) if self.audio else None)

    def node_available(self):
        return self.node is not None and self.node.available

    def available(self):
        return self.native_ready or self.node_available()

    async def disconnect_player(self, guild):
        native = self.native_players.pop(guild.id, None)
        if native:
            await native.close()
        if guild.voice_client:
            await guild.voice_client.disconnect(force=True)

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
        # A source can immediately emit TrackException after TrackStart.
        await asyncio.sleep(1.5)
        if player.current is event.track and player.fetch("failed_track") is not event.track:
            await self.announce_started(player)

    async def announce_started(self, player):
        self.cancel_idle(player.guild_id)
        channel_id = player.fetch("text_channel")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is not None:
            try:
                await channel.send(embed=now_embed(player), view=MusicControls(self, player.guild_id, player),
                                   allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    @lavalink.listener(lavalink.TrackExceptionEvent, lavalink.TrackStuckEvent)
    async def track_error(self, event):
        event.player.store("failed_track", event.track)
        channel_id = event.player.fetch("text_channel")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel:
            try:
                await channel.send(embed=music_embed("Source playback failed", "The provider did not supply playable audio. Try an Audius track or a different supported link."),
                                   allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    async def native_error(self, player, track):
        channel_id = player.fetch("text_channel")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel:
            try:
                await channel.send(embed=music_embed("Source playback failed", f"{track_label(track)} could not be streamed. The queue will advance."),
                                   allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    @lavalink.listener(lavalink.QueueEndEvent)
    async def queue_ended(self, event):
        self.schedule_idle(event.player)

    def schedule_idle(self, player):
        self.cancel_idle(player.guild_id)
        async def disconnect_idle():
            try:
                await asyncio.sleep(120)
                async with self.lock(player.guild_id):
                    guild = self.bot.get_guild(player.guild_id)
                    if guild and guild.voice_client and self.player(player.guild_id) is player and not player.current and not player.queue and not player.starting:
                        await self.disconnect_player(guild)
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
        guild = member.guild
        if member.bot:
            if member.id == self.bot.user.id and after.channel is None:
                async with self.lock(guild.id):
                    native = self.native_players.get(guild.id)
                    if native and not native.voice.is_connected():
                        self.native_players.pop(guild.id, None)
                        await native.close()
            return
        if before.channel is None or before.channel == after.channel:
            return
        async with self.lock(guild.id):
            voice = guild.voice_client
            if voice and (isinstance(voice, AudioVoice) or guild.id in self.native_players) and voice.channel == before.channel:
                if not any(not m.bot for m in before.channel.members):
                    self.cancel_idle(guild.id)
                    try:
                        await self.disconnect_player(guild)
                    except Exception:
                        log.warning("Music empty-channel disconnect failed")

    @app_commands.command(name="play", description="Find and play a matching song in your voice channel")
    @app_commands.guild_only()
    @app_commands.describe(query="Song name and artist, or supported music link", source="Choose a search provider")
    @app_commands.choices(source=[app_commands.Choice(name="Automatic voice playback", value="auto"), app_commands.Choice(name="Spotify link matching", value="spotify"), app_commands.Choice(name="YouTube link matching", value="youtube"), app_commands.Choice(name="Audius voice playback", value="audius"), app_commands.Choice(name="SoundCloud voice playback", value="soundcloud")])
    async def play(self, interaction: discord.Interaction, query: str, source: str = "auto"):
        if source == "auto":
            await self.play_song(interaction, query)
        else:
            await self.play_song(interaction, query, source)

    @music.command(name="play", description="Find and play a matching song in your voice channel")
    @app_commands.describe(query="Song name and artist, or supported music link", source="Choose a search provider")
    @app_commands.choices(source=[app_commands.Choice(name="Automatic voice playback", value="auto"), app_commands.Choice(name="Spotify link matching", value="spotify"), app_commands.Choice(name="YouTube link matching", value="youtube"), app_commands.Choice(name="Audius voice playback", value="audius"), app_commands.Choice(name="SoundCloud voice playback", value="soundcloud")])
    async def group_play(self, interaction: discord.Interaction, query: str, source: str = "auto"):
        if source == "auto":
            await self.play_song(interaction, query)
        else:
            await self.play_song(interaction, query, source)

    async def listening_panel(self, interaction, request):
        details = []
        if request.spotify:
            details.append("**Spotify:** Open the song, playlist, or search results in Spotify. To listen together, connect Spotify to Discord and use Listen Along (Premium is required for listeners).")
        if request.youtube:
            details.append("**YouTube:** Open the video/playlist or use Watch Together in a voice channel. Search for your song or paste a video link inside the activity.")
        details.append("These use the official players. They do not send Spotify or YouTube audio through Rockstar or import tracks into its voice queue.")
        title = discord.utils.escape_markdown(request.title)[:180]
        await self.reply(interaction, embed=music_embed(title, "\n\n".join(details)),
                         view=ListeningLinks(request), ephemeral=False)

    @music.command(name="listenlinks", description="Open official Spotify or YouTube listening links")
    async def listenlinks(self, interaction: discord.Interaction, query: str):
        try:
            request = resolve_listen_request(query)
            if request is None:
                raise ValueError("Enter a song name or Spotify/YouTube link.")
            await self.listening_panel(interaction, request)
        except ValueError as exc:
            await self.reply(interaction, str(exc))

    async def play_song(self, interaction, query, source="auto"):
        try:
            request = prepare_request(query, source)
            if not self.available():
                await self.reply(interaction, NO_MUSIC)
                return
            self.voice_channel(interaction)
        except ValueError as exc:
            await self.reply(interaction, str(exc))
            return
        await interaction.response.defer(thinking=True)
        try:
            try:
                request = await identify_request(request, self.recordings)
                # Search outside the voice lock. Check the current backend again at enqueue.
                player = self.player(interaction.guild_id)
                backend_in_use = None
                if player and (player.current or player.queue or player.starting):
                    backend_in_use = "audius" if isinstance(player, NativePlayer) else "lavalink"
                tracks, backend = await resolve_tracks(request, native_ready=self.native_ready,
                                                       node=self.node, queue_backend=backend_in_use)
            except ValueError as exc:
                log.info("Music lookup unavailable: %s", type(exc).__name__)
                await self.playback_unavailable(interaction, query, source, str(exc))
                return
            try:
                async with self.lock(interaction.guild_id):
                    tracks = await self.enqueue(interaction, tracks, backend)
            except NativeStartError as exc:
                # Only an automatic text/metadata search may try a different
                # provider. Explicit Audius or direct-link requests stay exact.
                if (source not in {"auto", "spotify", "youtube"} or backend != "audius"
                        or not request.query.startswith("scsearch:") or not self.node_available()):
                    await self.playback_unavailable(interaction, query, source, str(exc))
                    return
                try:
                    tracks, backend = await resolve_tracks(request, native_ready=False, node=self.node)
                    async with self.lock(interaction.guild_id):
                        tracks = await self.enqueue(interaction, tracks, backend)
                except ValueError as alternate:
                    await self.playback_unavailable(interaction, query, source, str(alternate))
                    return
            await self.reply(interaction, embed=music_embed("Added to queue", track_label(tracks[0]) if len(tracks) == 1 else f"Added {len(tracks)} tracks."), ephemeral=False)
        except ValueError as exc:
            await self.reply(interaction, str(exc))
        except Exception as exc:
            log.warning("Music playback request failed: %s", type(exc).__name__)
            await self.reply(interaction, "Couldn't start playback. Check voice permissions and try another track.")

    async def playback_unavailable(self, interaction, query, source, message):
        # Keep official players available without pretending to have queued audio.
        request = resolve_listen_request(query, source)
        description = message + "\nTry /music search to choose an available public recording."
        if request:
            description += "\nYou can also open the official player using the buttons below."
            await self.reply(interaction, embed=music_embed("No audio queued", description),
                             view=ListeningLinks(request))
        else:
            await self.reply(interaction, description)

    @music.command(name="search", description="Find selectable public tracks on Audius, or discover trending tracks")
    @app_commands.describe(query="Song title or artist; leave blank to discover trending tracks")
    async def search(self, interaction: discord.Interaction, query: str | None = None):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            tracks = await discover_tracks(query)
            tracks = [t for t in tracks if t.uri != "https://audius.co"][:8]
            if not tracks:
                await self.reply(interaction, "No public recordings found. Try another title or artist.")
                return
            lines = [f"{i}. {track_label(t)} ({duration(t.duration)}) — [Audius link]({t.uri})"
                     for i, t in enumerate(tracks, 1)]
            await self.reply(interaction, embed=music_embed("Available public recordings",
                "\n".join(lines) + "\n\nCopy the Audius link into /play to queue that specific recording."))
        except ValueError as exc:
            await self.reply(interaction, str(exc))
        except Exception as exc:
            log.warning("Music catalog search failed: %s", type(exc).__name__)
            await self.reply(interaction, "The music catalog could not be reached. Try again shortly.")

    async def enqueue(self, interaction, tracks, backend):
        """Queue already-resolved audio; caller holds the guild playback lock."""
        player = self.player(interaction.guild_id)
        channel = self.voice_channel(interaction)
        if player and not interaction.guild.voice_client:
            # Discord dropped the previous connection. Never append to its stale
            # queue or reuse a player tied to a disconnected voice client.
            self.cancel_idle(interaction.guild_id)
            if isinstance(player, NativePlayer):
                self.native_players.pop(interaction.guild_id, None)
                await player.close()
            elif self.audio:
                await self.audio.player_manager.destroy(interaction.guild_id)
            player = None
        if player and (isinstance(player, NativePlayer) != (backend == "audius")):
            if player.current or player.queue or player.starting:
                raise ValueError("Finish your current queue or use /music stop before switching playback providers.")
            self.cancel_idle(interaction.guild_id)
            await self.disconnect_player(interaction.guild)
            player = None
        capacity = QUEUE_LIMIT - len(player.queue) if player else QUEUE_LIMIT
        if capacity <= 0:
            raise ValueError("The queue is full (100 waiting tracks).")
        tracks = tracks[:capacity]
        if not interaction.guild.voice_client:
            if backend == "lavalink" and not self.node_available():
                raise ValueError("The alternate audio node disconnected. Try again shortly.")
            perms = channel.permissions_for(interaction.guild.me)
            if not perms.connect or not perms.speak:
                raise ValueError("Rockstar needs Connect and Speak permissions in your voice channel.")
            if backend == "audius":
                voice = await channel.connect(self_deaf=True, timeout=20)
                player = NativePlayer(interaction.guild_id, voice, self)
                self.native_players[interaction.guild_id] = player
            else:
                await channel.connect(cls=AudioVoice, self_deaf=True, timeout=15)
                player = self.player(interaction.guild_id)
        if player is None:
            raise ValueError("The previous voice session is closing. Try again in a moment.")
        self.cancel_idle(interaction.guild_id)
        player.store("text_channel", interaction.channel_id)
        for track in tracks:
            player.add(track, requester=interaction.user.id)
        if not player.is_playing and not player.starting:
            await player.play(pause=False)
            if isinstance(player, NativePlayer) and not player.current and not player.queue:
                raise NativeStartError("The provider did not supply playable audio. No audio was queued.")
        return tracks

    @music.command(name="importplaylist", description="Queue matching public recordings from your own playlist CSV")
    @app_commands.checks.cooldown(1, 60.0, key=lambda i: i.guild_id)
    @app_commands.describe(file="UTF-8 CSV: title,artist, optional duration_ms,isrc (25 tracks max)")
    async def importplaylist(self, interaction: discord.Interaction, file: discord.Attachment):
        if not file.filename.lower().endswith(".csv") or file.size > MAX_CSV_BYTES:
            await self.reply(interaction, "Upload a playlist CSV (64 KB maximum).")
            return
        if not self.native_ready:
            await self.reply(interaction, "Public audio playback is unavailable right now.")
            return
        try:
            self.voice_channel(interaction)
        except ValueError as exc:
            await self.reply(interaction, str(exc))
            return
        await interaction.response.defer(thinking=True)
        try:
            recordings = parse_playlist(await file.read())
            tracks = []
            # Search before taking the playback lock so pause/skip/stop stay responsive.
            for recording in recordings:
                try:
                    candidates = await search_tracks(recording.query, recording)
                except Exception:
                    candidates = []
                if candidates:
                    tracks.append(candidates[0])
                await asyncio.sleep(.2)
            if not tracks:
                raise ValueError("No matching public recordings were found in your playlist.")
            async with self.lock(interaction.guild_id):
                self.voice_channel(interaction)
                added = await self.enqueue(interaction, tracks, "audius")
                await self.reply(interaction, embed=music_embed("Playlist imported",
                    f"Queued **{len(added)} of {len(recordings)}** requested songs. "
                    f"{len(recordings) - len(added)} were unavailable or exceeded queue capacity."), ephemeral=False)
        except ValueError as exc:
            await self.reply(interaction, str(exc))
        except Exception as exc:
            log.warning("Playlist import failed: %s", type(exc).__name__)
            await self.reply(interaction, "Couldn't import the playlist. Try a smaller CSV.")

    async def control(self, interaction, action, value=None, session=None):
        if not config.BOT_ENABLED and interaction.user.id != config.OWNER_ID:
            await self.reply(interaction, "Rockstar is currently disabled.")
            return
        # Queue inspection and stop must still work after a provider outage.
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
                    if isinstance(player, NativePlayer):
                        await self.disconnect_player(interaction.guild)
                    else:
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

    @app_commands.command(name="youtubetest", description="Owner experiment: play one authorized YouTube video")
    @app_commands.guild_only()
    @app_commands.describe(url="Single public video link (up to 10 minutes)",
                           authorized="You have the requisite permission to stream this audio")
    async def youtube_test_alias(self, interaction: discord.Interaction, url: str, authorized: bool):
        await self.run_youtube_test(interaction, url, authorized)

    @music.command(name="youtubetest", description="Owner experiment: play one authorized YouTube video")
    @app_commands.describe(url="Single public video link (up to 10 minutes)",
                           authorized="You have the requisite permission to stream this audio")
    async def youtubetest(self, interaction: discord.Interaction, url: str, authorized: bool):
        await self.run_youtube_test(interaction, url, authorized)

    async def run_youtube_test(self, interaction, url, authorized):
        if interaction.user.id != config.OWNER_ID:
            await self.reply(interaction, "Only the Rockstar owner can run this experiment.")
            return
        if not authorized:
            await self.reply(interaction, "Only test media you have authorization to stream in Discord.")
            return
        if not self.native_ready or not youtube_test_ready():
            await self.reply(interaction, "The experimental YouTube runtime is unavailable.")
            return
        try:
            self.voice_channel(interaction)
            if interaction.guild.voice_client:
                raise ValueError("Use /music stop first. The test must not interrupt an existing queue.")
        except ValueError as exc:
            await self.reply(interaction, str(exc))
            return
        retry = self.youtube_test_cooldown.update_rate_limit()
        if retry:
            await self.reply(interaction, f"Wait {retry:.0f} seconds before another YouTube test.")
            return
        await interaction.response.defer(thinking=True)
        try:
            track = await resolve_test_track(url)
            async with self.lock(interaction.guild_id):
                if interaction.guild.voice_client:
                    raise ValueError("Use /music stop first. A voice session started during lookup.")
                await self.enqueue(interaction, [track], "audius")
            await self.reply(interaction, embed=music_embed("YouTube test started", track_label(track) +
                "\nTell us whether you can hear the audio."), ephemeral=False)
        except ValueError as exc:
            await self.reply(interaction, str(exc))
        except Exception as exc:
            log.warning("YouTube test failed: %s", type(exc).__name__)
            await self.reply(interaction, "The experimental source could not start. No playable audio was confirmed.")

    @music.command(name="voicetest", description="Play a short original test tone to verify Discord voice")
    @app_commands.checks.cooldown(1, 30.0, key=lambda i: i.guild_id)
    async def voicetest(self, interaction: discord.Interaction):
        if not self.native_ready:
            await self.reply(interaction, "Native Discord voice is not ready.")
            return
        try:
            self.voice_channel(interaction)
        except ValueError as exc:
            await self.reply(interaction, str(exc))
            return
        await interaction.response.defer(thinking=True)
        try:
            async with self.lock(interaction.guild_id):
                channel = self.voice_channel(interaction)
                if interaction.guild.voice_client:
                    raise ValueError("Use /music stop first so the test does not interrupt playback.")
                perms = channel.permissions_for(interaction.guild.me)
                if not perms.connect or not perms.speak:
                    raise ValueError("Rockstar needs Connect and Speak permissions.")
                voice = await channel.connect(self_deaf=True, timeout=20)
                try:
                    await play_test_tone(voice)
                finally:
                    await voice.disconnect(force=True)
            await self.reply(interaction, "Voice test sent a two-second tone. If you heard it, Discord voice works; music-source availability is a separate issue.")
        except ValueError as exc:
            await self.reply(interaction, str(exc))
        except Exception as exc:
            log.warning("Discord voice test failed: %s", type(exc).__name__)
            await self.reply(interaction, "The voice test failed. Check the bot's voice permissions and try again.")

    @music.command(name="sources", description="Show music source availability and supported links")
    async def sources(self, interaction: discord.Interaction):
        audius = "Audio verified" if self.audius_verified else ("Ready; audio not verified" if self.native_ready else "Unavailable")
        node = "Connected" if self.node_available() else "Unavailable"
        await self.reply(interaction, embed=music_embed("Music sources",
            f"**Spotify / YouTube** — Regular /play links identify recordings via MusicBrainz when indexed. The owner-only /music youtubetest is separate and requires permission to stream the video. Rockstar otherwise plays matching public audio, not Spotify or YouTube streams. /music listenlinks opens official players; /music importplaylist imports a song list CSV.\n\n"
            f"**Audius** — {audius}\nAutomatic /play searches eligible public tracks first. /music search shows available recordings, and /music voicetest verifies the Discord connection.\n\n"
            f"**SoundCloud / Bandcamp** — {node}\nLinks and SoundCloud search may fail if the provider rejects playback. "
            "Playback availability depends on the original provider."))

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
