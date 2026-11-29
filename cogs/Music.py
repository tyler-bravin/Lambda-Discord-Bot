# cogs/Music.py

"""
The music player: playback, queueing and the vote-based control system.

Where a song *comes from* (YouTube, SoundCloud, Spotify, Apple Music) is handled
by :mod:`cogs.sources`; the interactive buttons live in :mod:`cogs.views`. This
module owns the player itself.

Key Features:
- YouTube and SoundCloud streaming, plus Spotify and Apple Music via metadata lookup.
- Persistent queues and volume settings stored in an SQLite database.
- Interactive player controls (play/pause, skip, stop, previous) via buttons.
- Vote-based system for player actions to ensure democratic control.
- Looping, seeking, autoplay and automatic disconnection when idle.
- Auto-resume of the queue after a restart, and an optional web player.
"""

import asyncio
import json
import logging
import os
import random
import shlex
import time
import traceback
import urllib.parse
from collections import deque
from typing import Optional, Union

import aiosqlite
import discord
import spotipy
from discord.ext import commands, tasks
from dotenv import load_dotenv
from spotipy.oauth2 import SpotifyClientCredentials

from cogs.sources import (
    DATA_DIR,
    YOUTUBE_PLAYER_CLIENTS,
    Song,
    create_ytdl,
    extract_flat_playlist_blocking,
    extract_info_blocking,
    ffmpeg_options,
    resolve_query,
    upgrade_ytdlp_blocking,
)
from cogs.buffered_audio import buffered
from cogs.lyrics import fetch_lyrics, strip_timestamps
from cogs.views import LoopControlsView, PlayerControls, QueuePaginator

log = logging.getLogger(__name__)

# The clients a retry re-resolves through: everything after the preferred one,
# which is the one that just handed us an unplayable stream. Empty when only one
# client is configured, in which case the retry behaves as it always did.
FALLBACK_PLAYER_CLIENTS = YOUTUBE_PLAYER_CLIENTS[1:]


class ResumeContext:
    """
    A minimal stand-in for ``commands.Context`` used to drive playback when there
    is no real command invocation — specifically when resuming a queue on startup.

    ``play_next`` and ``on_song_end`` only ever touch ``.guild``, ``.channel`` and
    ``.send`` on the context, so this exposes exactly those.
    """
    def __init__(self, guild: discord.Guild, channel: discord.abc.Messageable):
        self.guild = guild
        self.channel = channel

    async def send(self, *args, **kwargs):
        return await self.channel.send(*args, **kwargs)


class YTDLSource(discord.PCMVolumeTransformer):
    """
    A playable audio stream, wrapping FFmpeg with real-time volume control.

    Acts as a factory: build one from pre-fetched yt-dlp data (fast path) or from
    a URL (re-extracts, used when a stream URL has expired or a placeholder song
    needs resolving).
    """
    def __init__(self, source, *, data, volume=0.5):
        super().__init__(source, volume)
        self.data = data
        self.title = data.get('title')
        self.url = data.get('webpage_url')
        self.thumbnail = data.get('thumbnail')
        self.duration = data.get('duration')
        self.uploader = data.get('uploader')
        self.requester = data.get('requester')

    # Upper bound on the pre-playback wait, so a bogus timestamp can't stall playback.
    MAX_AVAILABILITY_WAIT = 30

    @property
    def ffmpeg_returncode(self) -> Optional[int]:
        """
        FFmpeg's exit status, or ``None`` while it is still running.

        ``Popen.returncode`` stays ``None`` until the process is reaped, so this
        polls rather than reading the attribute directly.
        """
        source = self.original
        # The read-ahead buffer sits between this transformer and FFmpeg.
        source = getattr(source, 'source', source)
        process = getattr(source, '_process', None)
        if process is None:
            return None
        try:
            return process.poll()
        except Exception:  # pragma: no cover - the process was already cleaned up
            return None

    @staticmethod
    def _ffmpeg_options(seek: int = 0, headers: Optional[dict] = None,
                        audio_filter: Optional[str] = None) -> dict:
        """
        FFmpeg options for a stream, optionally starting at an offset (seconds).

        ``headers`` are the HTTP headers yt-dlp resolved the stream with. YouTube
        hands out stream URLs for a specific client (e.g. the TV app) and rejects
        requests with a 403 when they don't carry that client's headers, so FFmpeg
        must send the same ones instead of its default ``Lavf`` user agent.

        ``audio_filter`` is an FFmpeg filtergraph (see Music.AUDIO_FILTERS). It
        belongs after the input, unlike the reconnect and seek arguments.
        """
        before = ffmpeg_options['before_options']
        if headers:
            headers = dict(headers)
            user_agent = headers.pop('User-Agent', None)
            if user_agent:
                before += f" -user_agent {shlex.quote(user_agent)}"
            if headers:
                blob = ''.join(f"{key}: {value}\r\n" for key, value in headers.items())
                before += f" -headers {shlex.quote(blob)}"
        if seek and seek > 0:
            # -ss before the input seeks quickly by keyframe.
            before += f" -ss {int(seek)}"
        options = ffmpeg_options['options']
        if audio_filter:
            options += f" -af {shlex.quote(audio_filter)}"
        return {**ffmpeg_options, 'before_options': before, 'options': options}

    @classmethod
    async def _wait_until_available(cls, data: dict):
        """
        Waits out YouTube's pre-playback period before the stream is opened.

        YouTube stream URLs can carry a required waiting period (yt-dlp exposes it
        as ``available_at``); opening the URL before then returns 403 Forbidden.
        yt-dlp's own downloader sleeps for it, but FFmpeg doesn't know about it.
        """
        available_at = data.get('available_at')
        if not available_at:
            return
        delay = available_at - time.time()
        if delay > 0:
            log.debug("Waiting %.1fs for %r to become available", delay, data.get('title'))
            await asyncio.sleep(min(delay, cls.MAX_AVAILABILITY_WAIT))

    @classmethod
    async def _create(cls, filename, data, *, volume, seek, audio_filter=None):
        await cls._wait_until_available(data)
        options = cls._ffmpeg_options(seek, data.get('http_headers'), audio_filter)
        # Read ahead of playback so an HTTPS reconnect mid-track is absorbed instead
        # of stalling the stream and then being raced through (see buffered_audio).
        source = await buffered(discord.FFmpegPCMAudio(filename, **options))
        return cls(source, data=data, volume=volume)

    @classmethod
    async def from_data(cls, data, *, volume=0.5, seek=0, audio_filter=None):
        """
        Creates a YTDLSource directly from pre-fetched yt-dlp data.
        This is the "fast path" for playback as it avoids blocking network calls.
        """
        return await cls._create(data.get('url'), data, volume=volume, seek=seek,
                                 audio_filter=audio_filter)

    @classmethod
    async def from_url(cls, url, *, loop=None, stream=False, requester=None, volume=0.5, seek=0,
                       audio_filter=None, player_clients=None):
        """
        Creates a YTDLSource by fetching info from a URL.
        The blocking `extract_info` call runs in an executor to avoid stalling the
        bot's event loop.

        ``player_clients`` forces specific YouTube player clients, used on a retry
        so it doesn't resolve through the same restricted client that just failed.
        """
        loop = loop or asyncio.get_running_loop()
        data = await loop.run_in_executor(None, lambda: extract_info_blocking(
            url, download=not stream, player_clients=player_clients))

        if 'entries' in data:
            data = data['entries'][0]

        data['requester'] = requester
        filename = data['url'] if stream else create_ytdl().prepare_filename(data)
        return await cls._create(filename, data, volume=volume, seek=seek,
                                 audio_filter=audio_filter)


# --- Core Music Cog ---

class Music(commands.Cog):
    """The main cog for handling all music-related commands and events."""
    INACTIVITY_TIMEOUT_SECONDS = 120
    SONG_HISTORY_MAXLEN = 20
    # Reuse a pre-fetched stream URL only while it is this fresh. YouTube stream
    # URLs expire after ~6 hours; refresh well before that to avoid mid-queue failures.
    STREAM_URL_TTL_SECONDS = 3600
    # How long a cached "search text -> video" mapping stays valid.
    SEARCH_CACHE_TTL_SECONDS = 7 * 24 * 3600
    # How long to wait in the voice thread for FFmpeg's exit status before assuming
    # it is still running (i.e. that we stopped it deliberately). See _playback_failed.
    FFMPEG_EXIT_GRACE_SECONDS = 0.1
    # How many songs may fail back-to-back before playback stops instead of
    # advancing. One dud video shouldn't halt the queue, but a systemic failure
    # (YouTube refusing our IP, a dead network) would otherwise burn through
    # every song in seconds, retrying and dropping each one in turn.
    MAX_CONSECUTIVE_FAILURES = 3

    # Selectable effects, as FFmpeg filtergraphs applied after the input. Streams
    # are decoded at 48 kHz, which is what the resampling filters key off.
    # Deliberately not persisted: an effect is a "right now" choice, so a restart
    # putting playback back to normal is the safer default.
    # Discord caps an embed description at 4096 characters; leave room for the
    # title and footer rather than sitting exactly on the limit.
    LYRICS_EMBED_LIMIT = 3900

    AUDIO_FILTERS = {
        'none': None,
        'bassboost': 'bass=g=12',
        'nightcore': 'asetrate=48000*1.25,aresample=48000',
        'slowed': 'asetrate=48000*0.85,aresample=48000',
        'vocals': 'treble=g=4,bass=g=-4',
        '8d': 'apulsator=hz=0.09',
    }

    def __init__(self, bot):
        self.bot = bot
        # State Management Dictionaries
        self.queues: dict[int, list[Song]] = {}               # guild_id: [Song, ...]
        self.voice_clients: dict[int, discord.VoiceClient] = {} # guild_id: discord.VoiceClient
        self.loop_states: dict[int, str] = {}                 # guild_id: 'off' | 'song' | 'queue'
        self.song_start_times: dict[int, float] = {}          # guild_id: float (timestamp)
        self.song_history: dict[int, deque[Song]] = {}        # guild_id: deque([Song, ...])
        self.now_playing_messages: dict[int, discord.Message] = {} # guild_id: discord.Message
        self.guild_volumes: dict[int, int] = {}               # guild_id: int (0-200)
        self.inactive_since: dict[int, float] = {}            # guild_id: float (timestamp)
        self.current_song: dict[int, Song] = {}               # guild_id: currently playing Song
        self.autoplay_enabled: dict[int, bool] = {}           # guild_id: autoplay related tracks when queue empties
        self.seek_in_progress: set[int] = set()               # guild_ids being seeked (suppress queue advance)
        self.guild_filters: dict[int, str] = {}               # guild_id: AUDIO_FILTERS key (session only)
        self.playback_failures: dict[int, int] = {}           # guild_id: songs failed back-to-back

        # Vote Tracking Dictionaries
        self.skip_votes: dict[int, set[int]] = {}             # guild_id: {user_id, ...}
        self.pause_votes: dict[int, set[int]] = {}            # guild_id: {user_id, ...}
        self.stop_votes: dict[int, set[int]] = {}             # guild_id: {user_id, ...}
        self.clear_votes: dict[int, set[int]] = {}            # guild_id: {user_id, ...}
        self.remove_votes: dict[int, dict[int, set[int]]] = {} # guild_id: {song_index: {user_id, ...}}
        self.shuffle_votes: dict[int, set[int]] = {}          # guild_id: {user_id, ...}
        self.disconnect_votes: dict[int, set[int]] = {}       # guild_id: {user_id, ...}
        self.loop_votes: dict[int, dict[str, set[int]]] = {}  # guild_id: {mode: {user_id, ...}}

        # Database and API Initialization
        self.db_path = os.path.join(DATA_DIR, 'music_queue.db')
        self.sp = None

        # Set once the background updater installs a new yt-dlp; the bot restarts
        # to pick it up as soon as no guild is playing music.
        self.pending_ytdlp_restart = False

        load_dotenv()
        try:
            client_id = os.getenv("SPOTIPY_CLIENT_ID")
            client_secret = os.getenv("SPOTIPY_CLIENT_SECRET")
            if not client_id or not client_secret:
                raise ValueError("SPOTIPY_CLIENT_ID / SPOTIPY_CLIENT_SECRET not set.")
            client_credentials_manager = SpotifyClientCredentials(client_id=client_id, client_secret=client_secret)
            self.sp = spotipy.Spotify(client_credentials_manager=client_credentials_manager)
            log.info("Spotipy initialized successfully.")
        except Exception as e:
            log.warning("Could not initialize Spotipy. Spotify links will not work. Error: %s", e)
            self.sp = None

        self.bot.loop.create_task(self.initialize_database())
        self.auto_disconnect.start()
        if os.getenv("YTDLP_AUTO_UPDATE", "1") not in ("0", "false", "False"):
            self.ytdlp_update.start()

    async def cog_load(self):
        """Re-registers the persistent player controls so the buttons on old
        'Now Playing' messages keep working after a restart."""
        self.bot.add_view(PlayerControls(self, None))

    def cog_unload(self):
        """Cancels background tasks when the cog is unloaded."""
        self.auto_disconnect.cancel()
        self.ytdlp_update.cancel()

    # --- Internal Helper Methods ---
    def _song_has_fresh_stream(self, song) -> bool:
        """Whether the song's pre-fetched stream URL is still safe to play directly."""
        if not (getattr(song, 'stream_url', None) and getattr(song, 'data', None)):
            return False
        # Direct-file sources (the Juice WRLD API) hand out permanent URLs. The TTL
        # exists for YouTube's signed links, which expire; it doesn't apply here.
        if getattr(song, 'permanent_stream', False):
            return True
        return (time.time() - getattr(song, 'fetched_at', 0)) < self.STREAM_URL_TTL_SECONDS

    async def _refresh_song_data(self, song: Song) -> bool:
        """
        Fetches fresh YouTube data for a song, updating it in place.

        Handles both unresolved placeholders (Spotify tracks that only carry a
        search query) and songs whose direct stream URL has expired. Returns
        False if nothing playable could be found.
        """
        query = song.url or song.search_query
        if not query:
            return False
        resolved = await self._search_and_create_song(query, song.requester)
        if not resolved:
            return False
        song.data = resolved.data
        song.url = resolved.url
        song.stream_url = resolved.stream_url
        song.fetched_at = resolved.fetched_at
        song.title = resolved.title or song.title
        song.thumbnail = resolved.thumbnail or song.thumbnail
        song.duration = resolved.duration or song.duration
        song.uploader = resolved.uploader or song.uploader
        return True

    async def _collect_songs(self, ctx, query: str, status_message=None):
        """
        Turns a user's query into songs ready for the queue.

        Returns ``(songs, is_playlist, error)``. Playlist tracks come back as
        unresolved placeholders (resolved just before they play); a single
        request is searched immediately so it can be shown with its real title.
        """
        resolution = await resolve_query(query, ctx.author, spotify=self.sp, loop=self.bot.loop)

        if resolution.notice and status_message:
            await status_message.edit(embed=discord.Embed(
                description=resolution.notice, color=discord.Color.green()))
        if resolution.error:
            return None, False, resolution.error

        if resolution.is_playlist:
            return resolution.songs, True, None

        song = await self._search_and_create_song(resolution.query, ctx.author)
        if not song:
            return None, False, "Could not find a playable video for your request."
        return [song], False, None

    def _player_url(self, guild_id: int) -> Union[str, None]:
        """
        The public now-playing page for this guild, or None when the optional web
        dashboard isn't running. Used to add a "Live Player" link to the player.
        """
        web = self.bot.get_cog("WebServer")
        if web and getattr(web, "_runner", None) and getattr(web, "base_url", None):
            return f"{web.base_url.rstrip('/')}/np/{guild_id}"
        return None

    async def _prefetch_next(self, guild_id: int):
        """
        Resolves the upcoming song while the current one plays, so the transition
        between songs is gapless instead of pausing for a YouTube lookup.
        """
        queue = self.queues.get(guild_id)
        if not queue:
            return
        song = queue[0]
        if self._song_has_fresh_stream(song):
            return
        try:
            if await self._refresh_song_data(song):
                await self.save_queue_to_db(guild_id)
        except Exception:
            log.debug("Prefetching the next song failed", exc_info=True)

    @staticmethod
    def _youtube_id(url: str) -> Union[str, None]:
        """Extracts the 11-character video id from a YouTube URL, or None."""
        if not url:
            return None
        parsed = urllib.parse.urlparse(url)
        if "youtu.be" in parsed.netloc:
            return parsed.path.lstrip("/") or None
        if "youtube.com" in parsed.netloc:
            return urllib.parse.parse_qs(parsed.query).get("v", [None])[0]
        return None

    async def _enqueue_autoplay(self, guild_id: int) -> bool:
        """
        Appends a related track to the queue using YouTube's mix (radio) list for
        the last played song. Skips anything already in the recent history so the
        radio doesn't loop on itself. Returns True if a track was added.
        """
        last = self.current_song.get(guild_id)
        video_id = self._youtube_id(last.url) if last else None
        if not video_id:
            return False

        mix_url = f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}"
        try:
            loop = self.bot.loop or asyncio.get_running_loop()
            entries = await loop.run_in_executor(None, lambda: extract_flat_playlist_blocking(mix_url))
        except Exception:
            log.debug("Autoplay mix fetch failed", exc_info=True)
            return False

        history = self.song_history.get(guild_id) or deque()
        recent_ids = {self._youtube_id(s.url) for s in history}
        recent_ids.add(video_id)

        for entry in entries:
            if not entry:
                continue
            if entry.get("id") in recent_ids:
                continue
            song = Song.from_flat_entry(entry, self.bot.user)
            if song:
                self.queues.setdefault(guild_id, []).append(song)
                await self.save_queue_to_db(guild_id)
                return True
        return False

    @staticmethod
    def _is_url(query: str) -> bool:
        """Whether a query is a URL rather than free-text search terms."""
        return query.startswith("http://") or query.startswith("https://")

    async def _search_cache_get(self, query: str) -> Union[dict, None]:
        """Returns cached video metadata for a search query, or None if absent/expired."""
        key = query.strip().lower()
        try:
            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute("SELECT data, cached_at FROM search_cache WHERE query = ?", (key,)) as cursor:
                    row = await cursor.fetchone()
                    if not row:
                        return None
                    data_json, cached_at = row
                    if time.time() - cached_at > self.SEARCH_CACHE_TTL_SECONDS:
                        await db.execute("DELETE FROM search_cache WHERE query = ?", (key,))
                        await db.commit()
                        return None
                    return json.loads(data_json)
        except Exception:
            log.debug("Search cache read failed", exc_info=True)
            return None

    async def _search_cache_put(self, query: str, song: Song):
        """Stores a resolved song's non-expiring metadata for a search query."""
        key = query.strip().lower()
        payload = {
            'webpage_url': song.url,
            'title': song.title,
            'duration': song.duration,
            'uploader': song.uploader,
            'thumbnail': song.thumbnail,
        }
        try:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "INSERT OR REPLACE INTO search_cache (query, data, cached_at) VALUES (?, ?, ?)",
                    (key, json.dumps(payload), int(time.time())))
                await db.commit()
        except Exception:
            log.debug("Search cache write failed", exc_info=True)

    async def _search_and_create_song(self, query: str, requester: discord.Member) -> Union[Song, None]:
        """
        Searches for a query using yt-dlp and creates a Song object from the result.

        For free-text searches the resolved query->video mapping is cached, so a
        repeated request returns instantly as a placeholder (resolved to a fresh
        stream at play time) without hitting YouTube's search again.
        """
        is_text_search = not self._is_url(query)
        if is_text_search:
            cached = await self._search_cache_get(query)
            if cached and cached.get('webpage_url'):
                return Song(cached, requester)

        try:
            loop = self.bot.loop or asyncio.get_running_loop()
            # Run the blocking yt-dlp search in an executor to avoid stalling the bot.
            data = await loop.run_in_executor(None, lambda: extract_info_blocking(query, download=False))
            if not data: return None
            # For searches, yt-dlp returns a playlist; we take the first entry.
            if 'entries' in data:
                if not data['entries']: return None
                data = data['entries'][0]
            data['requester'] = requester
            song = Song(data, requester)
        except Exception:
            traceback.print_exc()
            return None

        if is_text_search and song.url:
            await self._search_cache_put(query, song)
        return song

    async def _cleanup_player_message(self, guild_id: int):
        """
        Removes the interactive view from the previous 'Now Playing' message.
        This prevents users from interacting with outdated controls.
        """
        old_message = self.now_playing_messages.pop(guild_id, None)
        if old_message:
            try:
                await old_message.edit(view=None)
            except discord.HTTPException:
                # Best-effort cleanup — ignore if the message is gone or its
                # (interaction) token has expired. Must never stop playback.
                pass

    async def _handle_disconnect(self, vc: discord.VoiceClient):
        """A centralized cleanup routine for when the bot disconnects from a voice channel."""
        guild_id = vc.guild.id
        self.queues.pop(guild_id, None)
        await self.save_queue_to_db(guild_id)
        await self.clear_session(guild_id)
        await self._cleanup_player_message(guild_id)
        # Reset all state for the guild to ensure a fresh start next time.
        self.loop_states.pop(guild_id, None)
        self.song_start_times.pop(guild_id, None)
        await self._set_current_song(guild_id, None)
        self.autoplay_enabled.pop(guild_id, None)
        self.voice_clients.pop(guild_id, None)
        self.inactive_since.pop(guild_id, None)
        self.playback_failures.pop(guild_id, None)
        if vc.is_connected():
            await vc.disconnect()

    async def _get_context(self, interaction_or_ctx):
        """
        A helper to abstract away the difference between an Interaction and a Context.
        This allows command logic to be reused for both prefix commands and button interactions.
        """
        if isinstance(interaction_or_ctx, discord.Interaction):
            return {"is_interaction": True, "ctx": None, "interaction": interaction_or_ctx,
                    "author": interaction_or_ctx.user, "guild": interaction_or_ctx.guild,
                    "channel": interaction_or_ctx.channel}
        else:  # It's a Context object
            return {"is_interaction": False, "ctx": interaction_or_ctx, "interaction": None,
                    "author": interaction_or_ctx.author, "guild": interaction_or_ctx.guild,
                    "channel": interaction_or_ctx.channel}

    async def _send_response(self, context_data, *args, **kwargs):
        """A helper to send a response correctly to either an Interaction or a Context."""
        if context_data["is_interaction"]:
            interaction = context_data["interaction"]
            # Interactions must be responded to differently depending on if it's the first response.
            if not interaction.response.is_done():
                await interaction.response.send_message(*args, **kwargs)
            else:
                await interaction.followup.send(*args, **kwargs)
            return

        ctx = context_data.get("ctx")
        if ctx is not None:
            # Context.send honours 'ephemeral' for slash invocations and ignores it
            # for prefix ones; the raw channel would reject it outright.
            await ctx.send(*args, **kwargs)
            return

        kwargs.pop("ephemeral", None)
        await context_data["channel"].send(*args, **kwargs)

    # --- Vote Tallying ---
    # Outcomes returned by _tally_vote.
    VOTE_ALREADY = "already"   # this user had already voted
    VOTE_PASSED = "passed"     # this vote met the majority threshold
    VOTE_PENDING = "pending"   # vote counted, threshold not yet reached

    @staticmethod
    def _required_votes(vc) -> int:
        """Majority of the non-bot listeners in the bot's voice channel."""
        listeners = [member for member in vc.channel.members if not member.bot]
        return (len(listeners) // 2) + 1

    def _tally_vote(self, vc, voters: set, user_id: int):
        """
        Records a single majority vote and reports the outcome.

        Centralizes the vote-counting arithmetic that every vote-based command
        shares. Returns ``(status, current_votes, required_votes)`` where status
        is one of VOTE_ALREADY, VOTE_PASSED or VOTE_PENDING. On VOTE_PASSED the
        caller is responsible for both performing the action and clearing the
        relevant vote set.
        """
        required = self._required_votes(vc)
        if user_id in voters:
            return self.VOTE_ALREADY, len(voters), required
        voters.add(user_id)
        if len(voters) >= required:
            return self.VOTE_PASSED, len(voters), required
        return self.VOTE_PENDING, len(voters), required

    # --- Database & State Persistence ---
    async def initialize_database(self):
        """Initializes the SQLite database and creates tables if they don't exist."""
        # The guild cache must be populated before load_queues_from_db, otherwise
        # every queue is skipped because bot.get_guild returns None.
        await self.bot.wait_until_ready()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute('CREATE TABLE IF NOT EXISTS queues (guild_id INTEGER PRIMARY KEY, queue_data TEXT NOT NULL)')
            await db.execute('CREATE TABLE IF NOT EXISTS guild_settings (guild_id INTEGER PRIMARY KEY, volume INTEGER DEFAULT 50)')
            # Remembers which voice/text channel a guild was using so playback can
            # resume automatically after a restart or redeploy.
            await db.execute('CREATE TABLE IF NOT EXISTS guild_sessions '
                             '(guild_id INTEGER PRIMARY KEY, voice_channel_id INTEGER NOT NULL, text_channel_id INTEGER NOT NULL)')
            # Caches "search text -> resolved YouTube video metadata" so repeated
            # songs skip the YouTube search step.
            # The song being played has already been popped off the queue, so it
            # lives nowhere else and a restart would drop it (see save_now_playing).
            await db.execute('CREATE TABLE IF NOT EXISTS now_playing '
                             '(guild_id INTEGER PRIMARY KEY, song_data TEXT NOT NULL)')
            await db.execute('CREATE TABLE IF NOT EXISTS search_cache '
                             '(query TEXT PRIMARY KEY, data TEXT NOT NULL, cached_at INTEGER NOT NULL)')
            await db.commit()
        await self.load_queues_from_db()
        await self.load_volumes_from_db()
        await self.resume_sessions()

    async def load_queues_from_db(self):
        """
        Loads all guild queues from the database into memory on startup.

        Every step here is per-song and logged. One unreadable entry used to abort
        the whole restore, leaving a silently truncated queue — and taking the
        volume load and session resume down with it, since this runs in a bare
        task. A queue that comes back short now says so in the log.
        """
        stored: dict[int, list] = {}
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT guild_id, queue_data FROM queues") as cursor:
                async for guild_id, queue_json in cursor:
                    try:
                        stored[guild_id] = json.loads(queue_json)
                    except (TypeError, ValueError):
                        log.exception("Unreadable saved queue for guild %s", guild_id)
            # The playing song was already off the queue when the queue was saved,
            # so it goes back at the front rather than being lost to the restart.
            async with db.execute("SELECT guild_id, song_data FROM now_playing") as cursor:
                async for guild_id, song_json in cursor:
                    try:
                        stored.setdefault(guild_id, []).insert(0, json.loads(song_json))
                    except (TypeError, ValueError):
                        log.exception("Unreadable interrupted song for guild %s", guild_id)

        total = 0
        for guild_id, song_dicts in stored.items():
            guild = self.bot.get_guild(guild_id)
            if not guild:
                log.warning("Skipping %d saved songs for guild %s: no longer a member",
                            len(song_dicts), guild_id)
                continue
            queue = []
            for song_dict in song_dicts:
                try:
                    # Reconstruct the requester Member object from the stored ID.
                    requester = guild.get_member(song_dict['requester_id']) or self.bot.user
                    queue.append(Song(song_dict, requester))
                except Exception:
                    log.exception("Dropping an unreadable saved song in guild %s", guild_id)
            if len(queue) != len(song_dicts):
                log.warning("Restored only %d of %d saved songs for guild %s",
                            len(queue), len(song_dicts), guild_id)
            self.queues[guild_id] = queue
            total += len(queue)
        log.info("Queues loaded from database: %d songs across %d guild(s)",
                 total, len(self.queues))

    async def load_volumes_from_db(self):
        """Loads all guild volume settings from the database into memory on startup."""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT guild_id, volume FROM guild_settings") as cursor:
                async for row in cursor:
                    guild_id, volume = row
                    self.guild_volumes[guild_id] = volume
        log.info("Guild volumes loaded from database.")

    async def save_queue_to_db(self, guild_id):
        """Saves a guild's current queue to the database."""
        queue = self.queues.get(guild_id, [])
        queue_data = [song.to_dict() for song in queue]
        async with aiosqlite.connect(self.db_path) as db:
            if not queue_data:
                # If the queue is empty, remove its entry from the database to keep it clean.
                await db.execute("DELETE FROM queues WHERE guild_id = ?", (guild_id,))
            else:
                queue_json = json.dumps(queue_data)
                await db.execute("INSERT OR REPLACE INTO queues (guild_id, queue_data) VALUES (?, ?)", (guild_id, queue_json))
            await db.commit()

    async def save_now_playing(self, guild_id: int, song):
        """
        Persists the song being played so a restart resumes it.

        ``play_next`` pops a song off the queue before saving that queue, so the
        saved queue begins at the *next* song. Without this record the song that a
        redeploy interrupts is never heard — it is gone from the queue and the
        in-memory ``current_song`` dies with the process.
        """
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("INSERT OR REPLACE INTO now_playing (guild_id, song_data) VALUES (?, ?)",
                             (guild_id, json.dumps(song.to_dict())))
            await db.commit()

    async def clear_now_playing(self, guild_id: int):
        """Forgets the interrupted song, once it is finished or back in the queue."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("DELETE FROM now_playing WHERE guild_id = ?", (guild_id,))
            await db.commit()

    async def _set_current_song(self, guild_id: int, song):
        """
        Records, or with ``None`` clears, the song being played — in memory and on disk.

        Both halves belong together: the playing song exists nowhere else, so any
        path that forgets it in memory has to forget it on disk too, or a restart
        resurrects a song that was stopped.
        """
        if song is None:
            self.current_song.pop(guild_id, None)
            await self.clear_now_playing(guild_id)
        else:
            self.current_song[guild_id] = song
            await self.save_now_playing(guild_id, song)

    async def save_volume_to_db(self, guild_id: int, volume: int):
        """Saves a guild's volume setting to the database."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("INSERT OR REPLACE INTO guild_settings (guild_id, volume) VALUES (?, ?)", (guild_id, volume))
            await db.commit()

    async def save_session(self, guild_id: int, voice_channel_id: int, text_channel_id: int):
        """Records the voice/text channel in use so playback can resume after a restart."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT OR REPLACE INTO guild_sessions (guild_id, voice_channel_id, text_channel_id) VALUES (?, ?, ?)",
                (guild_id, voice_channel_id, text_channel_id))
            await db.commit()

    async def clear_session(self, guild_id: int):
        """Forgets a guild's saved session so it won't try to resume."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("DELETE FROM guild_sessions WHERE guild_id = ?", (guild_id,))
            await db.commit()

    async def resume_sessions(self):
        """
        Rejoins voice channels and resumes queued playback after a restart.

        Runs once on startup. A guild is resumed only if it still has a saved
        queue and at least one human is in the saved voice channel; otherwise the
        stale session is discarded. This makes restarts (including the automatic
        yt-dlp update restart) invisible to listeners.
        """
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT guild_id, voice_channel_id, text_channel_id FROM guild_sessions") as cursor:
                sessions = await cursor.fetchall()

        for guild_id, voice_channel_id, text_channel_id in sessions:
            queue = self.queues.get(guild_id)
            guild = self.bot.get_guild(guild_id)
            voice_channel = guild.get_channel(voice_channel_id) if guild else None
            text_channel = guild.get_channel(text_channel_id) if guild else None

            # Discard the session if there's nothing to resume, the channels are
            # gone, or nobody is left listening.
            if (not queue or not isinstance(voice_channel, discord.VoiceChannel)
                    or text_channel is None
                    or not any(not m.bot for m in voice_channel.members)):
                await self.clear_session(guild_id)
                continue

            try:
                vc = await voice_channel.connect(self_deaf=True)
                self.voice_clients[guild_id] = vc
            except Exception:
                log.exception("Failed to rejoin voice for guild %s on resume", guild_id)
                continue

            try:
                await text_channel.send(embed=discord.Embed(
                    description="🔄 Resuming the queue after a restart.", color=discord.Color.blurple()))
            except discord.HTTPException:
                pass
            log.info("Resuming playback for guild %s", guild_id)
            await self.play_next(ResumeContext(guild, text_channel))

    # --- Core Playback Engine ---
    @classmethod
    def _playback_failed(cls, player) -> bool:
        """
        Whether FFmpeg stopped because the stream broke rather than because we stopped it.

        FFmpeg's exit status is the only dependable signal here: discord.py reports
        no error when the process dies mid-stream, so a 403 from YouTube looks
        exactly like a song ending and the queue advances in silence. ``0`` means
        the stream played out, a negative code means we killed it (skip, stop and
        seek terminate the process), and a positive code is a real failure — ``8``
        is an HTTP error such as 403 Forbidden.

        On a natural end FFmpeg has normally exited by the time its stdout hits
        EOF, but it is given a moment to be reaped so a genuine failure isn't
        misread as "still running". A code we stopped ourselves is never reaped
        this early, so an intentional skip falls through the wait immediately.
        """
        if player is None:
            return False
        deadline = time.monotonic() + cls.FFMPEG_EXIT_GRACE_SECONDS
        while True:
            code = getattr(player, 'ffmpeg_returncode', None)
            if code is not None:
                return code > 0
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)

    def _make_after(self, ctx, song, player=None):
        """
        Builds the ``after`` callback that advances the queue when a song ends.

        Runs in the voice thread, so it schedules onto the event loop. If a seek
        is in progress for the guild it does nothing — seeking stops the player to
        swap in a new source and must not advance the queue.

        ``player`` is the source being played, used to tell a broken stream apart
        from a song that simply finished.
        """
        guild_id = ctx.guild.id

        def report(fut):
            # run_coroutine_threadsafe swallows exceptions unless the future is
            # inspected. Without this, a failure while advancing the queue makes
            # the bot go silent with nothing in the logs.
            try:
                fut.result()
            except Exception:
                log.exception("Failed to advance the queue in guild %s", guild_id)

        def after_playback(error):
            if error:
                log.error("Playback error in guild %s: %s", guild_id, error)
            if guild_id in self.seek_in_progress:
                self.seek_in_progress.discard(guild_id)
                return
            failed = error is not None or self._playback_failed(player)
            future = asyncio.run_coroutine_threadsafe(
                self.on_song_end(ctx, song, failed=failed), self.bot.loop)
            future.add_done_callback(report)

        return after_playback

    async def _handle_failed_playback(self, ctx, song):
        """
        Reacts to a stream that died part-way through.

        The first failure is retried once from a fresh extraction, which recovers
        the common case: an expired or IP-rejected stream URL. A second failure is
        reported in chat and the song is dropped, so a bad track can't wedge the
        queue. Either way the listener is told what happened instead of the song
        vanishing silently.

        Once ``MAX_CONSECUTIVE_FAILURES`` songs have failed back-to-back the cause
        is no longer the song, so advancing the queue only destroys it. Playback
        stops there with the queue intact (see ``_trip_playback_breaker``).
        """
        guild_id = ctx.guild.id
        log.warning("Stream for %r failed in guild %s (retried=%s)",
                    song.title, guild_id, song.playback_retried)

        if not song.playback_retried:
            song.playback_retried = True
            if not getattr(song, 'permanent_stream', False):
                # The stream URL is what failed, so force a fresh extraction. A
                # permanent URL is kept instead: there is nothing fresher to fetch,
                # and clearing it would push a direct file link through yt-dlp.
                song.stream_url = None
                song.fetched_at = 0.0
            self.queues.setdefault(guild_id, []).insert(0, song)
            await self.save_queue_to_db(guild_id)
            await self._announce(ctx, embed=discord.Embed(
                description=f"⚠️ The stream for **{song.title}** dropped out. Retrying…",
                color=discord.Color.orange()))
            if ctx.guild.voice_client:
                await self.play_next(ctx)
            return

        # The retry failed too, so this song is done. It only counts towards the
        # breaker here: a single song failing twice is still one failure.
        if await self._breaker_tripped(ctx, song):
            return

        await self._announce(ctx, embed=discord.Embed(
            title="❌ Playback Error",
            description=f"**{song.title}** keeps failing to stream — the source may be "
                        "blocked or rate-limiting us. Skipping it.",
            color=discord.Color.red()))
        await self.save_queue_to_db(guild_id)
        if ctx.guild.voice_client:
            await self.play_next(ctx)

    async def _breaker_tripped(self, ctx, song) -> bool:
        """
        Counts one song that couldn't be played and trips the breaker at the limit.

        Returns True once playback has been stopped, in which case the caller must
        not advance the queue.
        """
        guild_id = ctx.guild.id
        failures = self.playback_failures.get(guild_id, 0) + 1
        self.playback_failures[guild_id] = failures
        if failures < self.MAX_CONSECUTIVE_FAILURES:
            return False
        await self._trip_playback_breaker(ctx, song, failures)
        return True

    async def _trip_playback_breaker(self, ctx, song, failures: int):
        """
        Stops playback after a run of failures, keeping the queue as it was.

        The song that tripped it goes back to the front rather than being dropped:
        when the cause is upstream the song is probably fine, and the whole point
        is to stop losing tracks. The counter resets so the next ``!play`` gets a
        full budget again instead of tripping on its first failure.
        """
        guild_id = ctx.guild.id
        self.playback_failures.pop(guild_id, None)
        queue = self.queues.setdefault(guild_id, [])
        queue.insert(0, song)
        song.playback_retried = False
        await self.save_queue_to_db(guild_id)

        log.error("Stopping playback in guild %s after %s consecutive stream failures",
                  guild_id, failures)
        await self._announce(ctx, embed=discord.Embed(
            title="⏹️ Playback stopped",
            description=f"**{failures}** songs in a row failed to stream, so something "
                        "upstream is refusing us rather than any one track being bad.\n\n"
                        f"Your queue is untouched — **{len(queue)}** song(s) still in it. "
                        f"Try `{self.bot.command_prefix}play` again in a few minutes.",
            color=discord.Color.red()))
        # The stale 'Now Playing' message and its dead controls go, and the song is
        # no longer current — it's back at the front of the queue.
        await self._cleanup_player_message(guild_id)
        await self._set_current_song(guild_id, None)
        # Deliberately *not* arming the inactivity timer: _handle_disconnect clears
        # the queue and saves the empty one, which would bin in two minutes exactly
        # what this method just preserved. The bot waits in the channel instead.

    async def on_song_end(self, ctx, finished_song_data, *, failed=False):
        """
        Callback function that is executed automatically after a song finishes playing.
        This handles looping logic and triggers the next song in the queue.

        ``failed`` marks a song whose stream broke rather than finished. Such a
        song never reaches the history or the loop queue — it didn't really play.
        """
        guild_id = ctx.guild.id
        loop_state = self.loop_states.get(guild_id, 'off')

        if failed and finished_song_data is not None:
            return await self._handle_failed_playback(ctx, finished_song_data)

        # A clean play earns the song a fresh retry budget if it comes round again,
        # and ends any run of failures — including when the listener skipped it,
        # since that still proves playback is working. A None song means play_next
        # gave up before anything played, so it must not clear the run.
        if finished_song_data is not None:
            finished_song_data.playback_retried = False
            self.playback_failures.pop(guild_id, None)

        # Add the finished song to the history deque for the 'previous' command.
        if finished_song_data:
            if guild_id not in self.song_history:
                self.song_history[guild_id] = deque(maxlen=self.SONG_HISTORY_MAXLEN)
            self.song_history[guild_id].append(finished_song_data)

        # Handle loop logic.
        if loop_state == 'song' and finished_song_data:
            self.queues.setdefault(guild_id, []).insert(0, finished_song_data)
        elif loop_state == 'queue' and finished_song_data:
            self.queues.setdefault(guild_id, []).append(finished_song_data)

        await self.save_queue_to_db(guild_id)

        # If the bot is still in a voice channel, attempt to play the next song.
        if ctx.guild.voice_client:
            await self.play_next(ctx)

    async def _now_playing_message(self, ctx, guild_id, player):
        """Builds and sends the 'Now Playing' embed with player controls."""
        embed = discord.Embed(title="🎶 Now Playing",
                              description=f"[{player.title}]({player.url})", color=discord.Color.blue())
        if player.thumbnail:
            embed.set_thumbnail(url=player.thumbnail)
        embed.add_field(name="Uploader", value=player.uploader or "Unknown", inline=True)
        if player.duration:
            # Some sources report duration as a float; int() keeps ':02d' happy.
            minutes, seconds = divmod(int(player.duration), 60)
            embed.add_field(name="Duration", value=f"{minutes}:{seconds:02d}", inline=True)
        embed.set_footer(text=f"Requested by {player.requester.display_name}",
                         icon_url=player.requester.display_avatar.url)
        controls = PlayerControls(self, player, player_url=self._player_url(guild_id))
        return await self._announce(ctx, embed=embed, view=controls)

    async def _announce(self, ctx, **kwargs):
        """
        Sends a playback status message via the text channel rather than ctx.send.

        play_next reuses the original command's context for the whole listening
        session, but a slash command's interaction webhook token expires after
        15 minutes — after which ctx.send/edit fails with 401 and, unhandled,
        stops the queue advancing. The channel's own token never expires. Send
        failures are swallowed so a missing status message never halts the music.
        """
        channel = getattr(ctx, "channel", None)
        if channel is None:
            return None
        try:
            return await channel.send(**kwargs)
        except discord.HTTPException:
            log.debug("Could not send playback status message", exc_info=True)
            return None

    async def play_next(self, ctx):
        """
        The main playback handler. Pops the next song, plays it, and updates state.
        """
        guild_id = ctx.guild.id
        await self._cleanup_player_message(guild_id)
        self.inactive_since.pop(guild_id, None)

        vc = ctx.guild.voice_client
        if not vc or not vc.is_connected():
            self.voice_clients.pop(guild_id, None)
            return

        if guild_id in self.queues and self.queues[guild_id]:
            # Reset all vote counts for the new song.
            self.skip_votes.pop(guild_id, None)
            self.pause_votes.pop(guild_id, None)
            self.stop_votes.pop(guild_id, None)
            # ... clear other votes ...

            next_song = self.queues[guild_id].pop(0)
            guild_volume = self.guild_volumes.get(guild_id, 50)
            volume = guild_volume / 100.0

            # Placeholder songs (e.g. Spotify playlist tracks) have no URL yet and
            # are resolved here, at play time, unless the prefetcher already did it.
            if not getattr(next_song, 'url', None):
                resolved = False
                try:
                    resolved = await self._refresh_song_data(next_song)
                except Exception:
                    log.exception("Failed to resolve %r", next_song.title)
                if not resolved:
                    if await self._breaker_tripped(ctx, next_song):
                        return
                    await self._announce(ctx, embed=discord.Embed(
                        title="❌ Playback Error",
                        description=f"Could not find a playable video for `{next_song.title}`. Skipping.",
                        color=discord.Color.red()))
                    return await self.on_song_end(ctx, None)

            # Fast path is only safe while the pre-fetched stream URL is fresh;
            # YouTube stream URLs expire and then FFmpeg fails with a 403.
            stream_fresh = self._song_has_fresh_stream(next_song)

            audio_filter = self._filtergraph(guild_id)
            # A song that already failed once is re-resolved through the fallback
            # clients: the default one handed us a URL the CDN refused, so asking
            # it again would only reproduce the same 403.
            retry_clients = FALLBACK_PLAYER_CLIENTS if next_song.playback_retried else None

            player = None
            try:
                if stream_fresh:
                    player = await YTDLSource.from_data(next_song.data, volume=volume,
                                                        audio_filter=audio_filter)
                else:
                    # Re-fetch a fresh stream URL from the page URL.
                    player = await YTDLSource.from_url(
                        next_song.url, loop=self.bot.loop, stream=True,
                        requester=next_song.requester, volume=volume,
                        audio_filter=audio_filter, player_clients=retry_clients
                    )
            except Exception:
                log.exception("Failed to create player for %r", next_song.title)
                # If the cached data was the problem, retry once with a fresh extraction.
                if stream_fresh and next_song.url:
                    try:
                        player = await YTDLSource.from_url(
                            next_song.url, loop=self.bot.loop, stream=True,
                            requester=next_song.requester, volume=volume,
                            audio_filter=audio_filter, player_clients=retry_clients
                        )
                    except Exception:
                        log.exception("Retry with fresh extraction also failed for %r", next_song.title)

            if player is None:
                if await self._breaker_tripped(ctx, next_song):
                    return
                await self._announce(ctx, embed=discord.Embed(
                    title="❌ Playback Error",
                    description=f"Could not play `{next_song.title}`.\nIt may be unavailable or restricted.\nSkipping.",
                    color=discord.Color.red()))
                return await self.on_song_end(ctx, None)

            try:
                vc.play(player, after=self._make_after(ctx, next_song, player))
            except discord.ClientException:
                # This can happen if the bot disconnects while trying to play.
                return

            await self._set_current_song(guild_id, next_song)
            self.song_start_times[guild_id] = time.time()

            # --- Critical state first: these must happen even if the cosmetic
            # 'Now Playing' message below fails, or the queue would desync. ---
            channel = getattr(ctx, 'channel', None)
            if channel is not None:
                await self.save_session(guild_id, vc.channel.id, channel.id)
            await self.save_queue_to_db(guild_id)
            await self.bot.change_presence(activity=discord.Activity(type=discord.ActivityType.playing, name=player.title))
            # Warm up the next song in the background for a gapless transition.
            if self.queues.get(guild_id):
                self.bot.loop.create_task(self._prefetch_next(guild_id))

            # Post the 'Now Playing' message. Best-effort: an embed/send error
            # here must never crash the queue advance (it runs in a callback).
            try:
                self.now_playing_messages[guild_id] = await self._now_playing_message(ctx, guild_id, player)
            except Exception:
                log.exception("Failed to post the now-playing message in guild %s", guild_id)
        else:
            # Autoplay: when the queue empties, try to keep the music going with a
            # related track before declaring the queue finished.
            if self.autoplay_enabled.get(guild_id) and await self._enqueue_autoplay(guild_id):
                return await self.play_next(ctx)

            # If the queue is empty, reset presence and mark the bot as inactive for auto-disconnection.
            self.song_start_times.pop(guild_id, None)
            await self._set_current_song(guild_id, None)
            # Nothing left to resume, so forget the saved session.
            await self.clear_session(guild_id)
            await self.bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name=f"{self.bot.command_prefix}play"))
            await self._announce(ctx, embed=discord.Embed(description="✅ Queue finished.", color=discord.Color.green()))
            self.inactive_since[guild_id] = time.time()

    # --- Event Listeners & Background Tasks ---
    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        """Listener that triggers on voice state changes to detect if the bot is left alone."""
        # If the bot itself was disconnected (kicked, channel deleted), clean up its state
        # so the next !play starts from a consistent slate.
        if member.id == self.bot.user.id and before.channel is not None and after.channel is None:
            guild_id = member.guild.id
            await self._cleanup_player_message(guild_id)
            await self.clear_session(guild_id)
            self.voice_clients.pop(guild_id, None)
            self.song_start_times.pop(guild_id, None)
            self.inactive_since.pop(guild_id, None)
            return

        # Ignore bots' voice state changes.
        if not member.bot and after.channel is None:
            vc = member.guild.voice_client
            # If the bot is in a channel and there's only 1 member left (the bot itself)...
            if vc and len(vc.channel.members) == 1:
                await self._handle_disconnect(vc)

    def _any_voice_activity(self) -> bool:
        """Returns True if any guild is currently playing or has playback paused."""
        return any(vc.is_playing() or vc.is_paused() for vc in self.bot.voice_clients)

    @tasks.loop(seconds=30)
    async def auto_disconnect(self):
        """A background task that runs periodically to check for inactivity."""
        for guild_id, inactive_start_time in list(self.inactive_since.items()):
            if time.time() - inactive_start_time >= self.INACTIVITY_TIMEOUT_SECONDS:
                guild = self.bot.get_guild(guild_id)
                if guild and guild.voice_client:
                    if not guild.voice_client.is_playing() and not guild.voice_client.is_paused():
                        try:
                            await guild.voice_client.channel.send("👋 Disconnecting due to 2 minutes of inactivity.")
                        except Exception:
                            pass # Channel might not be accessible.
                        await self._handle_disconnect(guild.voice_client)

        # If a yt-dlp update is waiting and nothing is playing anywhere, exit cleanly.
        # The container's restart policy brings the bot back up on the new version.
        if self.pending_ytdlp_restart and not self._any_voice_activity():
            log.info("Restarting bot to apply the pending yt-dlp update.")
            await self.bot.close()

    @auto_disconnect.before_loop
    async def before_auto_disconnect(self):
        await self.bot.wait_until_ready()

    @tasks.loop(hours=6)
    async def ytdlp_update(self):
        """
        Periodically upgrades yt-dlp.

        YouTube regularly changes its player in ways that break older yt-dlp
        releases, so staying current is the single most important thing for
        keeping playback working 24/7. If pip installs a new version, a restart
        is scheduled for the next moment the bot is idle.
        """
        try:
            updated = await asyncio.get_running_loop().run_in_executor(None, upgrade_ytdlp_blocking)
        except Exception:
            log.exception("yt-dlp update check failed")
            return
        if updated:
            log.info("A new yt-dlp version was installed; will restart when idle to apply it.")
            self.pending_ytdlp_restart = True

    @ytdlp_update.before_loop
    async def before_ytdlp_update(self):
        await self.bot.wait_until_ready()

    # --- User-Facing Commands ---
    @commands.hybrid_command(name='play', aliases=['p'])
    async def play(self, ctx, *, query: str = None):
        """Plays a song from a URL or search query, or resumes playback."""
        if not ctx.author.voice:
            return await ctx.send(embed=discord.Embed(description="❌ You are not in a voice channel.", color=discord.Color.red()))

        # Acknowledge early: connecting to voice and searching can exceed the 3s
        # window a slash interaction allows before it expires. Harmless (shows
        # typing) for prefix invocations.
        await ctx.defer()

        vc = ctx.voice_client
        was_playing = vc and (vc.is_playing() or vc.is_paused())

        if not vc:
            vc = await ctx.author.voice.channel.connect(self_deaf=True)
            self.voice_clients[ctx.guild.id] = vc

        if vc and vc.is_paused() and query is None:
            vc.resume()
            self.inactive_since.pop(ctx.guild.id, None)
            self.pause_votes.pop(ctx.guild.id, None)
            return await ctx.send(embed=discord.Embed(description="▶️ Resumed playback.", color=discord.Color.green()))

        if query is None:
            return await ctx.send(embed=discord.Embed(title="ℹ️ How to use `!play`",
                                                      description=f"`{self.bot.command_prefix}play <song name, URL, or playlist URL>`",
                                                      color=discord.Color.blue()))

        processing_embed = await ctx.send(embed=discord.Embed(description="🔎 Processing request...", color=discord.Color.yellow()))

        songs, is_playlist, error = await self._collect_songs(ctx, query, processing_embed)
        if error:
            return await processing_embed.edit(embed=discord.Embed(
                title="❌ Couldn't Add That", description=error, color=discord.Color.red()))

        queue = self.queues.setdefault(ctx.guild.id, [])
        queue.extend(songs)
        await self.save_queue_to_db(ctx.guild.id)

        if is_playlist:
            await processing_embed.edit(embed=discord.Embed(
                description=f"✅ Added **{len(songs)}** tracks to the queue.",
                color=discord.Color.green()))
        elif was_playing:
            song = songs[0]
            await processing_embed.edit(embed=discord.Embed(title="✅ Added to Queue", description=f"Added **[{song.title}]({song.url})** to the queue.", color=discord.Color.green()))
        else:
            # If nothing was playing, delete the "Processing..." message as the "Now Playing" will appear.
            await processing_embed.delete()

        # Start playback if the bot wasn't already playing.
        if not was_playing:
            await self.play_next(ctx)

    @commands.hybrid_command(name='playnext', aliases=['pn'])
    async def playnext(self, ctx, *, query: str):
        """Adds a song to the front of the queue so it plays next."""
        if not ctx.author.voice:
            return await ctx.send(embed=discord.Embed(description="❌ You are not in a voice channel.", color=discord.Color.red()))

        await ctx.defer()

        vc = ctx.voice_client
        was_playing = vc and (vc.is_playing() or vc.is_paused())
        if not vc:
            vc = await ctx.author.voice.channel.connect(self_deaf=True)
            self.voice_clients[ctx.guild.id] = vc

        status = await ctx.send(embed=discord.Embed(description="🔎 Processing request...", color=discord.Color.yellow()))

        songs, is_playlist, error = await self._collect_songs(ctx, query, status)
        if error:
            return await status.edit(embed=discord.Embed(
                title="❌ Couldn't Add That", description=error, color=discord.Color.red()))

        # Insert at the front, keeping the requested order among themselves.
        queue = self.queues.setdefault(ctx.guild.id, [])
        for offset, song in enumerate(songs):
            queue.insert(offset, song)
        await self.save_queue_to_db(ctx.guild.id)

        if is_playlist:
            description = f"⏭️ Added **{len(songs)}** tracks to the front of the queue."
        else:
            song = songs[0]
            description = f"⏭️ **[{song.title}]({song.url})** will play next."
        await status.edit(embed=discord.Embed(description=description, color=discord.Color.green()))

        if not was_playing:
            await self.play_next(ctx)

    @commands.hybrid_command(name='move', aliases=['mv'])
    async def move(self, ctx, position: int, destination: int):
        """Moves a queued song to a different position."""
        queue = self.queues.get(ctx.guild.id)
        if not queue or len(queue) < 2:
            return await ctx.send(embed=discord.Embed(description="❌ There aren't enough songs queued to move anything.", color=discord.Color.red()))

        for number in (position, destination):
            if not 1 <= number <= len(queue):
                return await ctx.send(embed=discord.Embed(
                    description=f"❌ Invalid position. Pick a number between 1 and {len(queue)}.",
                    color=discord.Color.red()))

        if position == destination:
            return await ctx.send(embed=discord.Embed(description="ℹ️ That song is already in that position.", color=discord.Color.blue()))

        song = queue[position - 1]
        # Same rule as removing: an admin, or the person who queued the song.
        if not (ctx.author.guild_permissions.administrator or ctx.author.id == song.requester_id):
            return await ctx.send(embed=discord.Embed(
                description="❌ Only an admin or the person who queued that song can move it.",
                color=discord.Color.red()))

        queue.pop(position - 1)
        queue.insert(destination - 1, song)
        await self.save_queue_to_db(ctx.guild.id)
        await ctx.send(embed=discord.Embed(
            description=f"↕️ Moved **{song.title}** from **#{position}** to **#{destination}**.",
            color=discord.Color.green()))

    @commands.hybrid_command(name='lyrics')
    async def lyrics(self, ctx, *, query: str = None):
        """Shows lyrics for the current song, or for a title you name."""
        song = self.current_song.get(ctx.guild.id)
        title = query or (song.title if song else None)
        if not title:
            return await ctx.send(embed=discord.Embed(
                description="❌ Nothing is playing. Try `!lyrics <song title>`.",
                color=discord.Color.red()))

        # The LRCLIB round trip can exceed the slash 3s window.
        await ctx.defer()
        # Only match on duration for the song we're actually playing; a title the
        # user typed could be any recording of it.
        duration = song.duration if (song and not query) else None
        result = await fetch_lyrics(title, duration)

        if not result:
            return await ctx.send(embed=discord.Embed(
                description=f"❌ No lyrics found for **{title}**.", color=discord.Color.red()))

        body = result.get("plain") or strip_timestamps(result.get("synced") or "")
        if not body.strip():
            return await ctx.send(embed=discord.Embed(
                description=f"❌ No lyrics found for **{title}**.", color=discord.Color.red()))

        truncated = len(body) > self.LYRICS_EMBED_LIMIT
        if truncated:
            # Cut at a line break so the text doesn't stop mid-word.
            body = body[:self.LYRICS_EMBED_LIMIT].rsplit("\n", 1)[0]

        embed = discord.Embed(title=f"📜 {result.get('matched') or title}",
                              description=body, color=discord.Color.blurple())
        footer = "Lyrics via LRCLIB"
        if truncated:
            footer += " · trimmed to fit Discord's limit"
        if result.get("synced"):
            player_url = self._player_url(ctx.guild.id)
            if player_url:
                footer += " · the live player scrolls these in time"
        embed.set_footer(text=footer)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name='jump', aliases=['skipto'])
    async def jump(self, ctx, position: int):
        """Skips straight to a queue position, dropping everything before it."""
        guild_id = ctx.guild.id
        vc = ctx.voice_client
        if not vc or not vc.is_connected() or not (vc.is_playing() or vc.is_paused()):
            return await ctx.send(embed=discord.Embed(
                description="❌ I'm not playing anything to jump from.", color=discord.Color.red()))

        queue = self.queues.get(guild_id)
        if not queue:
            return await ctx.send(embed=discord.Embed(
                description="❌ The queue is empty — there's nowhere to jump to.",
                color=discord.Color.red()))
        if not 1 <= position <= len(queue):
            return await ctx.send(embed=discord.Embed(
                description=f"❌ Invalid position. Pick a number between 1 and {len(queue)}.",
                color=discord.Color.red()))
        if not ctx.author.voice or ctx.author.voice.channel != vc.channel:
            return await ctx.send(embed=discord.Embed(
                description="❌ You must be in my voice channel to jump.", color=discord.Color.red()))

        target = queue[position - 1]
        # Jumping discards the songs in front of the target as well as the one
        # currently playing, so permission is judged over that whole set.
        current = self.current_song.get(guild_id)
        dropped = queue[:position - 1] + ([current] if current else [])
        owns_all = all(song.requester_id == ctx.author.id for song in dropped)

        if ctx.author.guild_permissions.administrator or owns_all:
            return await self._apply_jump(ctx, position, target, len(dropped))

        voters = self.skip_votes.setdefault(guild_id, set())
        status, votes, required_votes = self._tally_vote(vc, voters, ctx.author.id)
        if status == self.VOTE_ALREADY:
            return await ctx.send(embed=discord.Embed(
                description="ℹ️ You have already voted to skip this song.", color=discord.Color.yellow()))
        if status == self.VOTE_PASSED:
            self.skip_votes.pop(guild_id, None)
            return await self._apply_jump(ctx, position, target, len(dropped),
                                          prefix=f"🗳️ Vote passed! ({votes}/{required_votes}). ")
        await ctx.send(embed=discord.Embed(
            description=f"🗳️ Vote to jump added. **{votes}/{required_votes}** votes now.",
            color=discord.Color.blue()))

    async def _apply_jump(self, ctx, position: int, target, dropped: int, prefix: str = ""):
        """Drops the queue in front of `position` and skips onto the target song."""
        guild_id = ctx.guild.id
        note = ""
        # Single-song loop would put the current song straight back at the front,
        # landing the jump on the song it was supposed to leave.
        if self.loop_states.get(guild_id) == 'song':
            self.loop_states.pop(guild_id, None)
            note = "\nLooping this song was turned off so the jump could land."

        del self.queues[guild_id][:position - 1]
        await self.save_queue_to_db(guild_id)
        await ctx.send(embed=discord.Embed(
            description=f"{prefix}⏭️ Jumping to **[{target.title}]({target.url})**, "
                        f"skipping **{dropped}** song(s).{note}",
            color=discord.Color.green()))
        # The after callback then starts whatever is now at the front of the queue.
        ctx.voice_client.stop()

    @commands.hybrid_command(name='volume', aliases=['vol'])
    async def volume(self, ctx, volume: int = None):
        """Sets the player's volume (0-200), saved permanently for the server."""
        vc = ctx.voice_client
        if not vc or not vc.is_connected():
            return await ctx.send(embed=discord.Embed(description="❌ I am not in a voice channel.", color=discord.Color.red()), delete_after=10)

        if volume is None:
            current_volume = self.guild_volumes.get(ctx.guild.id, 50)
            return await ctx.send(embed=discord.Embed(description=f"ℹ️ Current volume is set to **{current_volume}%**.", color=discord.Color.blue()))

        if not 0 <= volume <= 200:
            return await ctx.send(embed=discord.Embed(description="❌ Volume must be between 0 and 200.", color=discord.Color.red()))

        if vc.source:
            vc.source.volume = volume / 100
        self.guild_volumes[ctx.guild.id] = volume
        await self.save_volume_to_db(ctx.guild.id, volume)
        await ctx.send(embed=discord.Embed(description=f"✅ Volume permanently set to **{volume}%**.", color=discord.Color.green()))

    @commands.hybrid_command(name='nowplaying', aliases=['np', 'now'])
    async def nowplaying(self, ctx):
        """Displays detailed information about the currently playing song."""
        vc = ctx.voice_client
        if not vc or not vc.source:
            return await ctx.send(embed=discord.Embed(description="ℹ️ I am not playing anything.", color=discord.Color.blue()), delete_after=10)

        song = vc.source
        start_time = self.song_start_times.get(ctx.guild.id)
        embed = discord.Embed(title="🎶 Now Playing", description=f"**[{song.title}]({song.url})**", color=discord.Color.green())
        if song.thumbnail: embed.set_thumbnail(url=song.thumbnail)
        embed.set_footer(text=f"Requested by {song.requester.display_name}", icon_url=song.requester.display_avatar.url)

        # Create a visual progress bar based on elapsed time.
        if song.duration and start_time:
            elapsed = time.time() - start_time
            if elapsed > song.duration: elapsed = song.duration
            elapsed_str = time.strftime('%M:%S', time.gmtime(elapsed))
            duration_str = time.strftime('%M:%S', time.gmtime(song.duration))
            progress = int((elapsed / song.duration) * 20)
            progress_bar = '─' * progress + '◉' + '─' * (20 - progress)
            embed.add_field(name="Progress", value=f"`{elapsed_str} {progress_bar} {duration_str}`", inline=False)

        await ctx.send(embed=embed)

    @staticmethod
    def _parse_timestamp(text: str) -> Union[int, None]:
        """Parses 'SS', 'MM:SS' or 'HH:MM:SS' into seconds. Returns None if invalid."""
        if not text:
            return None
        try:
            parts = [int(p) for p in text.strip().split(":")]
        except ValueError:
            return None
        if not 1 <= len(parts) <= 3 or any(p < 0 for p in parts):
            return None
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + part
        return seconds

    @commands.hybrid_command(name='seek')
    async def seek(self, ctx, *, position: str = None):
        """Jumps to a position in the current song (e.g. `!seek 1:30`)."""
        vc = ctx.voice_client
        if not vc or not vc.source or not (vc.is_playing() or vc.is_paused()):
            return await ctx.send(embed=discord.Embed(description="❌ I'm not playing anything to seek.", color=discord.Color.red()))

        if position is None:
            return await ctx.send(embed=discord.Embed(description="ℹ️ Usage: `!seek <seconds | MM:SS | HH:MM:SS>`.", color=discord.Color.blue()))

        seconds = self._parse_timestamp(position)
        if seconds is None:
            return await ctx.send(embed=discord.Embed(description="❌ Invalid position. Try `90`, `1:30` or `1:02:03`.", color=discord.Color.red()))

        source = vc.source
        song = self.current_song.get(ctx.guild.id)
        seek_url = song.url if song else getattr(source, 'url', None)
        if source.duration and seconds >= source.duration:
            return await ctx.send(embed=discord.Embed(description=f"❌ That's past the end of the song ({source.duration}s).", color=discord.Color.red()))
        if not seek_url:
            return await ctx.send(embed=discord.Embed(description="❌ I can't seek this source.", color=discord.Color.red()))

        # Re-extracting the stream can exceed the slash 3s window.
        await ctx.defer()

        if not await self._restart_at(ctx, seconds, seek_url=seek_url):
            return await ctx.send(embed=discord.Embed(
                description="❌ Could not seek — the stream may have expired.",
                color=discord.Color.red()))

        await ctx.send(embed=discord.Embed(
            description=f"⏩ Seeked to **{time.strftime('%M:%S', time.gmtime(seconds))}**.",
            color=discord.Color.green()))

    def _filtergraph(self, guild_id: int) -> Union[str, None]:
        """The FFmpeg filtergraph for a guild's selected effect, if any."""
        return self.AUDIO_FILTERS.get(self.guild_filters.get(guild_id, 'none'))

    @staticmethod
    async def _filtergraph_is_valid(graph: str) -> bool:
        """
        Checks a filtergraph by running it over a tenth of a second of silence.

        A graph this FFmpeg build can't parse makes every stream fail the instant
        it starts, which would otherwise chew through the whole queue one failed
        retry at a time. This runs only when someone changes the filter, so the
        extra process is cheap insurance. If FFmpeg isn't on PATH there's nothing
        to check against, so the graph is allowed through.
        """
        try:
            process = await asyncio.create_subprocess_exec(
                'ffmpeg', '-hide_banner', '-loglevel', 'error',
                '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo',
                '-af', graph, '-t', '0.1', '-f', 'null', '-',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        except (FileNotFoundError, NotImplementedError):
            log.debug("Can't validate filtergraphs: no usable ffmpeg")
            return True

        _, stderr = await process.communicate()
        if process.returncode != 0:
            log.error("FFmpeg rejected filtergraph %r: %s", graph,
                      stderr.decode(errors='replace').strip())
            return False
        return True

    async def _restart_at(self, ctx, seconds: int, *, seek_url: str = None) -> bool:
        """
        Rebuilds the current song's stream at ``seconds`` and resumes from there.

        Shared by seek and the filter command: both have to re-extract the source,
        because FFmpeg's start offset and filtergraph are fixed when the process
        is launched. Returns False if the stream couldn't be rebuilt, leaving the
        existing playback untouched.
        """
        guild_id = ctx.guild.id
        vc = ctx.voice_client
        source = vc.source
        song = self.current_song.get(guild_id)
        url = seek_url or (song.url if song else getattr(source, 'url', None))
        if not url:
            return False

        try:
            if seek_url is None and getattr(song, 'permanent_stream', False):
                # A permanent direct file has nothing to re-extract: relaunching
                # FFmpeg over the same URL is the whole job.
                new_source = await YTDLSource.from_data(
                    song.data, volume=source.volume, seek=seconds,
                    audio_filter=self._filtergraph(guild_id))
            else:
                new_source = await YTDLSource.from_url(
                    url, loop=self.bot.loop, stream=True, requester=source.requester,
                    volume=source.volume, seek=seconds,
                    audio_filter=self._filtergraph(guild_id))
        except Exception:
            log.exception("Could not rebuild the stream for guild %s", guild_id)
            return False

        # Suppress the queue-advance that vc.stop() would otherwise trigger.
        self.seek_in_progress.add(guild_id)
        vc.stop()
        try:
            vc.play(new_source, after=self._make_after(ctx, song, new_source))
        except discord.ClientException:
            self.seek_in_progress.discard(guild_id)
            return False

        await self._set_current_song(guild_id, song)
        # Back-date the start time so the nowplaying progress bar stays accurate.
        self.song_start_times[guild_id] = time.time() - seconds
        return True

    @commands.hybrid_command(name='filter', aliases=['fx'])
    async def audio_effect(self, ctx, name: str = None):
        """Applies an audio effect to playback (`!filter` on its own lists them)."""
        guild_id = ctx.guild.id
        current = self.guild_filters.get(guild_id, 'none')

        if name is None:
            embed = discord.Embed(
                title="🎛️ Audio filters",
                description="\n".join(
                    f"{'**▸** ' if key == current else '• '}`{key}`"
                    for key in self.AUDIO_FILTERS),
                color=discord.Color.blue())
            embed.set_footer(text="Filters reset to none when the bot restarts.")
            return await ctx.send(embed=embed)

        name = name.lower().strip()
        if name not in self.AUDIO_FILTERS:
            return await ctx.send(embed=discord.Embed(
                description=f"❌ Unknown filter. Pick one of: "
                            f"{', '.join(f'`{k}`' for k in self.AUDIO_FILTERS)}.",
                color=discord.Color.red()))

        vc = ctx.voice_client
        if not vc or not vc.is_connected():
            return await ctx.send(embed=discord.Embed(
                description="❌ I am not in a voice channel.", color=discord.Color.red()))
        if not ctx.author.voice or ctx.author.voice.channel != vc.channel:
            return await ctx.send(embed=discord.Embed(
                description="❌ You must be in my voice channel to change the filter.",
                color=discord.Color.red()))

        graph = self.AUDIO_FILTERS[name]
        if graph and not await self._filtergraph_is_valid(graph):
            return await ctx.send(embed=discord.Embed(
                description=f"❌ This FFmpeg build can't apply `{name}`, so it wasn't "
                            "enabled — playback is unchanged.",
                color=discord.Color.red()))

        self.guild_filters[guild_id] = name
        label = "turned off" if name == 'none' else f"set to **{name}**"

        # Nothing playing: the setting still applies to whatever starts next.
        if not (vc.is_playing() or vc.is_paused()):
            return await ctx.send(embed=discord.Embed(
                description=f"🎛️ Filter {label} — it applies from the next song.",
                color=discord.Color.green()))

        # Re-extracting the stream can exceed the slash 3s window.
        await ctx.defer()
        elapsed = int(time.time() - self.song_start_times.get(guild_id, time.time()))
        if not await self._restart_at(ctx, max(elapsed, 0)):
            return await ctx.send(embed=discord.Embed(
                description=f"⚠️ Filter {label}, but the current song couldn't be "
                            "restarted — it will apply from the next song.",
                color=discord.Color.orange()))

        await ctx.send(embed=discord.Embed(
            description=f"🎛️ Filter {label}.", color=discord.Color.green()))

    @commands.hybrid_command(name='autoplay', aliases=['radio'])
    async def autoplay(self, ctx):
        """Toggles autoplay: when the queue empties, related tracks keep playing."""
        guild_id = ctx.guild.id
        enabled = not self.autoplay_enabled.get(guild_id, False)
        self.autoplay_enabled[guild_id] = enabled
        if enabled:
            await ctx.send(embed=discord.Embed(description="📻 Autoplay **enabled** — I'll keep the music going with related tracks.", color=discord.Color.green()))
        else:
            await ctx.send(embed=discord.Embed(description="⏹️ Autoplay **disabled**.", color=discord.Color.blue()))

    @commands.hybrid_command(name='loop')
    async def loop(self, ctx, mode: str = None):
        """Sets the loop mode (off, song, queue) via command or interactive view."""
        if mode:
            modes = ['song', 'queue', 'off']
            if mode.lower() not in modes:
                return await ctx.send(embed=discord.Embed(description=f"❌ Invalid mode. Please choose from: `{'`, `'.join(modes)}`.", color=discord.Color.red()))
            mode = mode.lower()

            if ctx.author.guild_permissions.administrator:
                self.loop_states[ctx.guild.id] = mode
                return await ctx.send(embed=discord.Embed(description=f"✅ Loop mode force-set to **{mode}**.", color=discord.Color.green()))

            vc = ctx.voice_client
            if not ctx.author.voice or not vc or ctx.author.voice.channel != vc.channel:
                return await ctx.send(embed=discord.Embed(description="❌ You must be in my voice channel to vote.", color=discord.Color.red()))

            guild_votes = self.loop_votes.setdefault(ctx.guild.id, {})
            voters = guild_votes.setdefault(mode, set())
            status, votes, required_votes = self._tally_vote(vc, voters, ctx.author.id)

            if status == self.VOTE_ALREADY:
                return await ctx.send(embed=discord.Embed(description=f"ℹ️ You have already voted to set loop to **{mode}**.", color=discord.Color.yellow()))
            if status == self.VOTE_PASSED:
                self.loop_states[ctx.guild.id] = mode
                self.loop_votes.pop(ctx.guild.id, None)
                await ctx.send(embed=discord.Embed(description=f"🗳️ Vote passed! Loop mode set to **{mode}**.", color=discord.Color.green()))
            else:
                await ctx.send(embed=discord.Embed(description=f"🗳️ Vote to set loop to **{mode}** added. **{votes}/{required_votes}** votes now.", color=discord.Color.blue()))
            return

        # If no mode is provided, show the interactive view.
        current_mode = self.loop_states.get(ctx.guild.id, 'off')
        embed = discord.Embed(title="🔁 Loop Settings", description=f"Select a loop mode below. The current mode is **{current_mode}**.", color=discord.Color.purple())
        view = LoopControlsView(music_cog=self, ctx=ctx)
        message = await ctx.send(embed=embed, view=view)
        view.message = message

    @commands.hybrid_command(name='disconnect', aliases=['leave', 'dc'])
    async def disconnect(self, ctx):
        """Disconnects the bot from the voice channel via a vote."""
        vc = ctx.voice_client
        if not vc or not vc.is_connected():
            return await ctx.send(embed=discord.Embed(description="❌ I'm already disconnected.", color=discord.Color.red()))

        if not ctx.author.voice or ctx.author.voice.channel != vc.channel:
            return await ctx.send(embed=discord.Embed(description="❌ You must be in my voice channel to vote-disconnect.", color=discord.Color.red()))

        if ctx.author.guild_permissions.administrator:
            await self.bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name=f"{self.bot.command_prefix}play"))
            await self._handle_disconnect(vc)
            return await ctx.send(embed=discord.Embed(description="👋 Force-disconnected by an admin.", color=discord.Color.blue()))

        voters = self.disconnect_votes.setdefault(ctx.guild.id, set())
        status, votes, required_votes = self._tally_vote(vc, voters, ctx.author.id)

        if status == self.VOTE_ALREADY:
            return await ctx.send(embed=discord.Embed(description="ℹ️ You have already voted to disconnect.", color=discord.Color.yellow()))
        if status == self.VOTE_PASSED:
            await self.bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name=f"{self.bot.command_prefix}play"))
            await self._handle_disconnect(vc)
            await ctx.send(embed=discord.Embed(description=f"🗳️ Vote passed! ({votes}/{required_votes}). Disconnecting.", color=discord.Color.blue()))
        else:
            await ctx.send(embed=discord.Embed(description=f"🗳️ Vote to disconnect added. **{votes}/{required_votes}** votes now.", color=discord.Color.blue()))

    @commands.hybrid_command(name='queue', aliases=['q'])
    async def queue(self, ctx):
        """Displays the current song queue with pagination."""
        vc = ctx.voice_client
        now_playing = vc.source if vc and (vc.is_playing() or vc.is_paused()) else None
        current_queue = self.queues.get(ctx.guild.id, [])

        if not current_queue and not now_playing:
            return await ctx.send(embed=discord.Embed(description="ℹ️ The queue is empty.", color=discord.Color.blue()))

        paginator = QueuePaginator(queue=current_queue, now_playing=now_playing)
        initial_embed = await paginator.get_page_embed()
        await ctx.send(embed=initial_embed, view=paginator)

    @commands.hybrid_command(name='shuffle', aliases=['shuf'])
    async def shuffle(self, ctx):
        """Shuffles the current queue via a vote."""
        guild_queue = self.queues.get(ctx.guild.id)
        if not guild_queue or len(guild_queue) < 2:
            return await ctx.send(embed=discord.Embed(description="❌ The queue is too short to shuffle.", color=discord.Color.red()))

        vc = ctx.voice_client
        if not ctx.author.voice or not vc or ctx.author.voice.channel != vc.channel:
            return await ctx.send(embed=discord.Embed(description="❌ You must be in my voice channel to vote-shuffle.", color=discord.Color.red()))

        if ctx.author.guild_permissions.administrator:
            random.shuffle(guild_queue)
            await self.save_queue_to_db(ctx.guild.id)
            return await ctx.send(embed=discord.Embed(description="🔀 Queue has been force-shuffled by an admin.", color=discord.Color.green()))

        voters = self.shuffle_votes.setdefault(ctx.guild.id, set())
        status, votes, required_votes = self._tally_vote(vc, voters, ctx.author.id)

        if status == self.VOTE_ALREADY:
            return await ctx.send(embed=discord.Embed(description="ℹ️ You have already voted to shuffle.", color=discord.Color.yellow()))
        if status == self.VOTE_PASSED:
            random.shuffle(guild_queue)
            await self.save_queue_to_db(ctx.guild.id)
            self.shuffle_votes.pop(ctx.guild.id, None)
            await ctx.send(embed=discord.Embed(description=f"🗳️ Vote passed! ({votes}/{required_votes}). The queue has been shuffled.", color=discord.Color.green()))
        else:
            await ctx.send(embed=discord.Embed(description=f"🗳️ Vote to shuffle added. **{votes}/{required_votes}** votes now, need **{required_votes}** to pass.", color=discord.Color.blue()))

    @commands.hybrid_command(name='remove', aliases=['rm'])
    async def remove(self, ctx, number: int):
        """Removes a specific song from the queue by its number, via a vote."""
        guild_queue = self.queues.get(ctx.guild.id)
        if not guild_queue:
            return await ctx.send(embed=discord.Embed(description="❌ The queue is empty.", color=discord.Color.red()))
        if not 1 <= number <= len(guild_queue):
            return await ctx.send(embed=discord.Embed(description=f"❌ Invalid number. Please provide a number between 1 and {len(guild_queue)}.", color=discord.Color.red()))

        vc = ctx.voice_client
        if not ctx.author.voice or not vc or ctx.author.voice.channel != vc.channel:
            return await ctx.send(embed=discord.Embed(description="❌ You must be in my voice channel to vote.", color=discord.Color.red()))

        song_to_remove = guild_queue[number - 1]
        # Admin or the original requester can remove a song without a vote.
        if ctx.author.guild_permissions.administrator or ctx.author.id == song_to_remove.requester_id:
            removed_song = guild_queue.pop(number - 1)
            await self.save_queue_to_db(ctx.guild.id)
            self.remove_votes.pop(ctx.guild.id, None)
            return await ctx.send(embed=discord.Embed(description=f"✅ Force-removed **{removed_song.title}** from the queue.", color=discord.Color.green()))

        guild_votes = self.remove_votes.setdefault(ctx.guild.id, {})
        voters = guild_votes.setdefault(number, set())
        status, votes, required_votes = self._tally_vote(vc, voters, ctx.author.id)

        if status == self.VOTE_ALREADY:
            return await ctx.send(embed=discord.Embed(description=f"ℹ️ You have already voted to remove song #{number}.", color=discord.Color.yellow()))
        if status == self.VOTE_PASSED:
            removed_song = guild_queue.pop(number - 1)
            await self.save_queue_to_db(ctx.guild.id)
            self.remove_votes.pop(ctx.guild.id, None)
            await ctx.send(embed=discord.Embed(description=f"🗳️ Vote passed! Removed **{removed_song.title}** from the queue.", color=discord.Color.green()))
        else:
            await ctx.send(embed=discord.Embed(description=f"🗳️ Vote to remove song #{number} added. **{votes}/{required_votes}** votes now.", color=discord.Color.blue()))

    @commands.hybrid_command(name='clear')
    async def clear(self, ctx):
        """Clears all songs from the queue, via a vote."""
        guild_queue = self.queues.get(ctx.guild.id)
        if not guild_queue:
            return await ctx.send(embed=discord.Embed(description="❌ The queue is already empty.", color=discord.Color.red()))

        vc = ctx.voice_client
        if not ctx.author.voice or not vc or ctx.author.voice.channel != vc.channel:
            return await ctx.send(embed=discord.Embed(description="❌ You must be in my voice channel to vote-clear.", color=discord.Color.red()))

        if ctx.author.guild_permissions.administrator:
            guild_queue.clear()
            await self.save_queue_to_db(ctx.guild.id)
            return await ctx.send(embed=discord.Embed(description="✅ Queue force-cleared by an admin.", color=discord.Color.green()))

        voters = self.clear_votes.setdefault(ctx.guild.id, set())
        status, votes, required_votes = self._tally_vote(vc, voters, ctx.author.id)

        if status == self.VOTE_ALREADY:
            return await ctx.send(embed=discord.Embed(description="ℹ️ You have already voted to clear the queue.", color=discord.Color.yellow()))
        if status == self.VOTE_PASSED:
            guild_queue.clear()
            await self.save_queue_to_db(ctx.guild.id)
            self.clear_votes.pop(ctx.guild.id, None)
            await ctx.send(embed=discord.Embed(description=f"🗳️ Vote passed! ({votes}/{required_votes}). The queue has been cleared.", color=discord.Color.green()))
        else:
            await ctx.send(embed=discord.Embed(description=f"🗳️ Vote to clear added. **{votes}/{required_votes}** votes now, need **{required_votes}** to pass.", color=discord.Color.blue()))

    # --- Reusable Command Logic with Voting ---

    async def _stop_logic(self, interaction_or_ctx):
        """Reusable logic for stopping the player, callable by commands and buttons."""
        context_data = await self._get_context(interaction_or_ctx)
        author = context_data["author"]
        guild = context_data["guild"]

        vc = guild.voice_client
        if not vc or not vc.is_connected():
            return await self._send_response(context_data,
                                             embed=discord.Embed(description="❌ I'm not connected to a voice channel.",
                                                                 color=discord.Color.red()), ephemeral=True)

        # The core stopping logic is now merged here for consistency.
        self.queues[guild.id] = []
        self.loop_states.pop(guild.id, None)
        # Stop means stop: don't let autoplay resurrect the queue, and don't let a
        # restart resurrect the song that was stopped.
        self.autoplay_enabled.pop(guild.id, None)
        self.playback_failures.pop(guild.id, None)
        await self.save_queue_to_db(guild.id)
        await self._set_current_song(guild.id, None)
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        await self._cleanup_player_message(guild.id)
        await self.bot.change_presence(
            activity=discord.Activity(type=discord.ActivityType.listening, name=f"{self.bot.command_prefix}play"))
        self.inactive_since[guild.id] = time.time()

        if author.guild_permissions.administrator:
            msg = "⏹️ Music force-stopped and queue cleared by an admin."
            return await self._send_response(context_data,
                                             embed=discord.Embed(description=msg, color=discord.Color.red()))

        # --- Voting Logic ---
        voters = self.stop_votes.setdefault(guild.id, set())
        status, votes, required_votes = self._tally_vote(vc, voters, author.id)

        if status == self.VOTE_ALREADY:
            return await self._send_response(context_data,
                                             embed=discord.Embed(description="ℹ️ You have already voted to stop.",
                                                                 color=discord.Color.yellow()), ephemeral=True)
        if status == self.VOTE_PASSED:
            self.stop_votes.pop(guild.id, None)
            msg = f"🗳️ Vote passed! ({votes}/{required_votes}). Music has been stopped and queue cleared."
            await self._send_response(context_data, embed=discord.Embed(description=msg, color=discord.Color.red()))
        else:
            msg = f"🗳️ Vote to stop added. **{votes}/{required_votes}** votes now."
            await self._send_response(context_data, embed=discord.Embed(description=msg, color=discord.Color.blue()),
                                      ephemeral=True)

    @commands.hybrid_command(name='stop')
    async def stop(self, ctx):
        """Stops the music, clears the queue, and disconnects, via a vote."""
        await self._stop_logic(ctx)

    async def _pause_logic(self, interaction_or_ctx):
        context_data = await self._get_context(interaction_or_ctx)
        author = context_data["author"]
        guild = context_data["guild"]

        vc = guild.voice_client
        if not vc or not vc.is_playing():
            return await self._send_response(context_data, embed=discord.Embed(description="❌ I'm not playing anything to pause.", color=discord.Color.red()), ephemeral=True)

        # The song requester or an admin can pause without a vote.
        if author.guild_permissions.administrator or author == vc.source.requester:
            vc.pause()
            self.inactive_since[guild.id] = time.time()
            return await self._send_response(context_data, embed=discord.Embed(description="⏸️ Force-paused the song.", color=discord.Color.orange()), ephemeral=True)

        voters = self.pause_votes.setdefault(guild.id, set())
        status, votes, required_votes = self._tally_vote(vc, voters, author.id)

        if status == self.VOTE_ALREADY:
            return await self._send_response(context_data, embed=discord.Embed(description="ℹ️ You have already voted to pause this song.", color=discord.Color.yellow()), ephemeral=True)

        if status == self.VOTE_PASSED:
            vc.pause()
            self.inactive_since[guild.id] = time.time()
            self.pause_votes.pop(guild.id, None)
            msg = f"🗳️ Vote passed! ({votes}/{required_votes}). Pausing song."
            await self._send_response(context_data, embed=discord.Embed(description=msg, color=discord.Color.orange()))
        else:
            msg = f"🗳️ Vote to pause added. **{votes}/{required_votes}** votes now."
            await self._send_response(context_data, embed=discord.Embed(description=msg, color=discord.Color.blue()), ephemeral=True)

    @commands.hybrid_command(name='pause')
    async def pause(self, ctx):
        """Pauses the current song, via a vote."""
        await self._pause_logic(ctx)

    async def _skip_logic(self, interaction_or_ctx):
        context_data = await self._get_context(interaction_or_ctx)
        author = context_data["author"]
        guild = context_data["guild"]

        vc = guild.voice_client
        if not vc or not vc.source:
            return await self._send_response(context_data, embed=discord.Embed(description="❌ Nothing to skip.", color=discord.Color.red()), ephemeral=True)

        # The song requester or an admin can skip without a vote.
        if author.guild_permissions.administrator or author == vc.source.requester:
            vc.stop() # Stopping the player triggers the 'after' callback, which plays the next song.
            return await self._send_response(context_data, embed=discord.Embed(description="⏭️ Force-skipped the song.", color=discord.Color.blue()), ephemeral=True)

        voters = self.skip_votes.setdefault(guild.id, set())
        status, votes, required_votes = self._tally_vote(vc, voters, author.id)

        if status == self.VOTE_ALREADY:
            return await self._send_response(context_data, embed=discord.Embed(description="ℹ️ You have already voted to skip this song.", color=discord.Color.yellow()), ephemeral=True)

        if status == self.VOTE_PASSED:
            vc.stop()
            msg = f"🗳️ Vote passed! ({votes}/{required_votes}). Skipping song."
            await self._send_response(context_data, embed=discord.Embed(description=msg, color=discord.Color.green()))
        else:
            msg = f"🗳️ Vote to skip added. **{votes}/{required_votes}** votes now."
            await self._send_response(context_data, embed=discord.Embed(description=msg, color=discord.Color.blue()), ephemeral=True)

    @commands.hybrid_command(name='skip', aliases=['s'])
    async def skip(self, ctx):
        """Skips the current song, via a vote."""
        await self._skip_logic(ctx)

    # --- Web dashboard integration ---
    # These methods let the optional web "now playing" screen read state and,
    # when enabled, drive playback. Permission mirrors the bot: an admin, or a
    # user currently in the bot's voice channel, may control.
    def web_snapshot(self, guild, offset: int = 0, limit: int = 10) -> dict:
        """
        A JSON-serializable snapshot of the guild's player for the web UI.

        The queue is paginated: ``offset``/``limit`` select a window, and the full
        length is reported separately so the page can render page controls.
        """
        gid = guild.id
        vc = guild.voice_client
        playing = bool(vc and vc.is_playing())
        paused = bool(vc and vc.is_paused())

        now = None
        song = self.current_song.get(gid)
        if song and (playing or paused):
            start = self.song_start_times.get(gid)
            elapsed = 0
            if start:
                elapsed = max(0.0, time.time() - start)
                if song.duration:
                    elapsed = min(elapsed, song.duration)
            now = {
                "title": song.title,
                "url": song.url,
                "thumbnail": song.thumbnail,
                "uploader": song.uploader,
                "duration": song.duration,
                "elapsed": round(elapsed),
                "requester": getattr(song.requester, "display_name", None),
            }

        full_queue = self.queues.get(gid, [])
        limit = max(1, min(limit, 50))
        offset = max(0, min(offset, max(0, len(full_queue) - 1)))
        queue = [{
            "title": s.title, "url": s.url, "thumbnail": s.thumbnail,
            "duration": s.duration, "uploader": s.uploader,
        } for s in full_queue[offset:offset + limit]]

        return {
            "connected": bool(vc and vc.is_connected()),
            "playing": playing,
            "paused": paused,
            "now": now,
            "queue": queue,
            "queue_offset": offset,
            "queue_length": len(full_queue),
            "volume": self.guild_volumes.get(gid, 50),
            "loop": self.loop_states.get(gid, "off"),
        }

    def web_can_control(self, guild, member) -> bool:
        """Whether a member may control playback from the web (admin or in-channel)."""
        vc = guild.voice_client
        if not vc or not vc.is_connected() or member is None:
            return False
        if member.guild_permissions.administrator:
            return True
        return bool(member.voice and member.voice.channel == vc.channel)

    def _is_requester(self, gid, member) -> bool:
        """Whether the member queued the currently playing song."""
        song = self.current_song.get(gid)
        return bool(song and getattr(song, "requester_id", None) == member.id)

    def _web_vote(self, guild, member, votes: set, *, can_force: bool):
        """
        Tallies a web control vote against a shared vote set — the same set the
        Discord commands use, so votes cast in chat and on the web combine.
        Returns ``(passed, message)``; ``passed`` is True when the action should
        run now (threshold met or the member can force it).
        """
        if can_force:
            return True, None
        status, count, required = self._tally_vote(guild.voice_client, votes, member.id)
        if status == self.VOTE_PASSED:
            return True, f"🗳️ Vote passed ({count}/{required})."
        if status == self.VOTE_ALREADY:
            return False, f"You've already voted ({count}/{required} needed)."
        return False, f"🗳️ Vote added — {count}/{required} needed."

    async def web_control(self, guild, member, action: str, value=None) -> dict:
        """
        Applies a control action from the web UI.

        Skip, pause and stop go through the SAME majority-vote system as the
        Discord commands (sharing the vote sets, so votes combine across both). An
        admin — or, for skip/pause, the song's requester — bypasses the vote.
        Resume, previous and volume act directly, matching Discord.
        """
        if not self.web_can_control(guild, member):
            return {"ok": False, "error": "You must be an admin or in the bot's voice channel."}

        gid = guild.id
        vc = guild.voice_client
        is_admin = member.guild_permissions.administrator

        if action == "resume":
            if vc.is_paused():
                vc.resume()
                self.inactive_since.pop(gid, None)
                self.pause_votes.pop(gid, None)
            return {"ok": True}

        if action == "pause":
            if not vc.is_playing():
                return {"ok": False, "error": "Nothing is playing."}
            passed, msg = self._web_vote(guild, member, self.pause_votes.setdefault(gid, set()),
                                         can_force=is_admin or self._is_requester(gid, member))
            if not passed:
                return {"ok": False, "pending": True, "message": msg}
            self.pause_votes.pop(gid, None)
            vc.pause()
            self.inactive_since[gid] = time.time()
            return {"ok": True, "message": msg}

        if action == "skip":
            if not (vc.is_playing() or vc.is_paused()):
                return {"ok": False, "error": "Nothing to skip."}
            passed, msg = self._web_vote(guild, member, self.skip_votes.setdefault(gid, set()),
                                         can_force=is_admin or self._is_requester(gid, member))
            if not passed:
                return {"ok": False, "pending": True, "message": msg}
            self.skip_votes.pop(gid, None)
            vc.stop()
            return {"ok": True, "message": msg}

        if action == "stop":
            passed, msg = self._web_vote(guild, member, self.stop_votes.setdefault(gid, set()),
                                         can_force=is_admin)
            if not passed:
                return {"ok": False, "pending": True, "message": msg}
            self.stop_votes.pop(gid, None)
            await self._web_stop(guild)
            return {"ok": True, "message": msg}

        if action == "previous":
            if not await self._web_previous(guild):
                return {"ok": False, "error": "There's no previous song."}
            return {"ok": True}

        if action == "volume":
            try:
                v = max(0, min(200, int(value)))
            except (TypeError, ValueError):
                return {"ok": False, "error": "Invalid volume."}
            self.guild_volumes[gid] = v
            if vc.source:
                vc.source.volume = v / 100
            await self.save_volume_to_db(gid, v)
            return {"ok": True}

        return {"ok": False, "error": "Unknown action."}

    async def _web_stop(self, guild):
        """Stops playback and clears the queue (no vote, no chat response)."""
        gid = guild.id
        self.queues[gid] = []
        self.loop_states.pop(gid, None)
        self.autoplay_enabled.pop(gid, None)
        self.playback_failures.pop(gid, None)
        await self.save_queue_to_db(gid)
        await self._set_current_song(gid, None)
        vc = guild.voice_client
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        await self._cleanup_player_message(gid)
        await self.bot.change_presence(
            activity=discord.Activity(type=discord.ActivityType.listening, name=f"{self.bot.command_prefix}play"))
        self.inactive_since[gid] = time.time()

    async def _web_previous(self, guild) -> bool:
        """Requeues the previous song. Mirrors the ⏮️ player button."""
        gid = guild.id
        history = self.song_history.get(gid)
        if not history or len(history) < 2:
            return False
        current_song = history.pop()
        previous_song = history.pop()
        queue = self.queues.setdefault(gid, [])
        queue.insert(0, current_song)
        queue.insert(0, previous_song)
        vc = guild.voice_client
        if vc:
            vc.stop()
        return True


async def setup(bot):
    """The entry point for loading the Music cog."""
    await bot.add_cog(Music(bot))