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
from utils.audius_music import NativePlayer, search_tracks, probe_audio, matches_query
from utils.music_links import resolve_listen_request
from utils.recording_match import MusicBrainz, choose_matches, requested_recording, parse_playlist, MAX_CSV_BYTES

log = logging.getLogger(__name__)
QUEUE_LIMIT = 100
NO_MUSIC = "Music is temporarily unavailable. Try again shortly."
WATCH_TOGETHER_ID = 880218394199220334


def music_embed(title, description):
    return branded_embed(title=title, description=description, section="Music")


def source_query(query):
    """Accept a song search or an HTTPS link from a supported public source."""
    query = query.strip()
    if not query or len(query) > 500:
        raise ValueError("Enter a song name or supported link (up to 500 characters).")
    if any(ord(c) < 32 for c in query):
        raise ValueError("Enter a valid song name or link.")
    if "://" in query or query.lower().startswith(("http:", "https:", "file:", "scsearch:", "ytsearch:", "audsearch:")):
        try:
            url = urlsplit(query)
            host = (url.hostname or "").lower()
            allowed = (host in {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com", "audius.co", "www.audius.co"}
                       or host == "bandcamp.com" or host.endswith(".bandcamp.com"))
            if (url.scheme != "https" or not allowed or url.username or url.password
                    or url.port not in (None, 443) or not url.path.strip("/")):
                raise ValueError()
        except ValueError:
            raise ValueError("Use an Audius, SoundCloud or Bandcamp HTTPS link, or search by song name.") from None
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
    card.add_field(name="Source", value=str(getattr(track, "source_name", "unknown")).title())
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

    @lavalink.listener(lavalink.TrackExceptionEvent)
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
                    if guild and guild.voice_client and self.player(player.guild_id) is player and not player.current and not player.queue:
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
            request = resolve_listen_request(query, source)
            # Search text is always bot voice playback; official link panels have
            # their own command. Link metadata comes from MusicBrainz, not Spotify.
            if request and request.kind == "search":
                request = None
            if request and request.kind not in {"track", "video"}:
                raise ValueError("Direct Spotify/YouTube playlist and album imports are unavailable. Use /music importplaylist with your song list CSV.")
        except ValueError as exc:
            await self.reply(interaction, str(exc))
            return
        if not self.available():
            await self.reply(interaction, NO_MUSIC)
            return
        try:
            if not request:
                query = source_query(query)
            self.voice_channel(interaction)
        except ValueError as exc:
            await self.reply(interaction, str(exc))
            return
        await interaction.response.defer(thinking=True)
        try:
            recording = None
            if request:
                try:
                    recording = await self.recordings.identify(request.spotify or request.youtube)
                except Exception as exc:
                    log.warning("Recording metadata lookup failed: %s", type(exc).__name__)
                    raise ValueError("Could not identify this link. Try /play title by artist.") from None
                if recording is None:
                    raise ValueError("No independent recording metadata found for that link. Try /play title by artist.")
                query = source_query(recording.query)
            async with self.lock(interaction.guild_id):
                self.voice_channel(interaction)
                player = self.player(interaction.guild_id)
                text_search = query.startswith("scsearch:")
                raw_query = query[len("scsearch:"):] if text_search else query
                audius_link = not text_search and urlsplit(query).hostname in {"audius.co", "www.audius.co"}
                tracks = []
                backend = "lavalink"
                # Explicit links never change providers. Searches prefer official Audius streams.
                if audius_link or (text_search and source != "soundcloud" and self.native_ready and
                                    (source == "audius" or player is None or isinstance(player, NativePlayer) or not player.current)):
                    if not self.native_ready:
                        raise ValueError("Audius voice playback is unavailable right now.")
                    try:
                        tracks = await search_tracks(raw_query, recording)
                    except ValueError:
                        raise
                    except Exception as exc:
                        log.warning("Audius search failed: %s", type(exc).__name__)
                        if audius_link or source == "audius":
                            raise ValueError("Audius could not retrieve that track. Try again or choose another provider.") from None
                    if tracks:
                        tracks = tracks[:1]
                        backend = "audius"
                    elif audius_link or source == "audius":
                        raise ValueError("No matching public Audius track found. Paid, private, and restricted tracks aren't played.")
                elif text_search and source == "audius":
                    raise ValueError("Audius voice playback is unavailable right now.")
                if not tracks:
                    if not self.node_available():
                        raise ValueError("No matching Audius track found and the other audio node is unavailable.")
                    if isinstance(player, NativePlayer) and (player.current or player.queue):
                        raise ValueError("No matching Audius track found. Finish or stop this Audius queue to switch providers.")
                    result = await self.node.get_tracks(query)
                    if result.load_type == lavalink.LoadType.ERROR:
                        log.warning("Music source could not load a track")
                        await self.reply(interaction, "The music provider couldn't load that track. Try an Audius track or a different Bandcamp link.")
                        return
                    tracks = [track for track in result.tracks if track.source_name in {"soundcloud", "bandcamp"}]
                    if text_search:
                        tracks = choose_matches([track for track in tracks if matches_query(track, raw_query)], recording)
                    if not tracks:
                        raise ValueError("No matching playable track was found. Try a direct Audius or Bandcamp track link.")
                    if result.load_type != lavalink.LoadType.PLAYLIST:
                        tracks = tracks[:1]
                tracks = await self.enqueue(interaction, tracks, backend)
                await self.reply(interaction, embed=music_embed("Added to queue", track_label(tracks[0]) if len(tracks) == 1 else f"Added {len(tracks)} tracks."), ephemeral=False)
        except ValueError as exc:
            await self.reply(interaction, str(exc))
        except Exception as exc:
            log.warning("Music playback request failed: %s", type(exc).__name__)
            await self.reply(interaction, "Couldn't start playback. Check voice permissions and try another track.")

    async def enqueue(self, interaction, tracks, backend):
        """Queue already-resolved audio; caller holds the guild playback lock."""
        player = self.player(interaction.guild_id)
        channel = self.voice_channel(interaction)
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
            if isinstance(player, NativePlayer) and not player.current:
                raise ValueError("Audius did not provide a playable audio stream. Try another track.")
        return tracks

    @music.command(name="importplaylist", description="Queue matching public recordings from your own playlist CSV")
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
            async with self.lock(interaction.guild_id):
                self.voice_channel(interaction)
                player = self.player(interaction.guild_id)
                if player and not isinstance(player, NativePlayer) and (player.current or player.queue or player.starting):
                    raise ValueError("Finish the current queue or use /music stop before importing a playlist.")
                tracks = []
                # Bound request concurrency and total work. No arbitrary audio URLs.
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

    @music.command(name="sources", description="Show music source availability and supported links")
    async def sources(self, interaction: discord.Interaction):
        audius = "Audio verified" if self.audius_verified else ("Ready; audio not verified" if self.native_ready else "Unavailable")
        node = "Connected" if self.node_available() else "Unavailable"
        await self.reply(interaction, embed=music_embed("Music sources",
            f"**Spotify / YouTube** — Single links can identify recordings via MusicBrainz when indexed. Rockstar plays matching public audio, not Spotify or YouTube streams. /music listenlinks opens official players; /music importplaylist imports a song list CSV.\n\n"
            f"**Audius** — {audius}\nAutomatic /play searches eligible public tracks first.\n\n"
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
