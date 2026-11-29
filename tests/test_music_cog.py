# test_music_cog.py

import pytest
from unittest.mock import MagicMock, AsyncMock, patch
import asyncio
import time
import discord

# Assuming your music cog is in cogs/Music.py
from cogs.Music import (FALLBACK_PLAYER_CLIENTS, Music, PlayerControls, QueuePaginator,
                        Song, YTDLSource)
from cogs.sources import YOUTUBE_PLAYER_CLIENTS
from cogs.sources import Resolution

# --- Test Data ---
full_song_data = {
    'webpage_url': 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
    'title': 'Never Gonna Give You Up',
    'uploader': 'Rick Astley',
    'thumbnail': 'http://example.com/thumb.jpg',
    'duration': 212,
    'url': 'http://example.com/stream.mp3',
    'requester': MagicMock()
}

playlist_entry_1 = {
    'title': 'Song 1', 'webpage_url': 'http://googleusercontent.com/youtube.com/1', 'uploader': 'Artist 1',
    'duration': 180, 'thumbnail': '...', 'url': 'http://example.com/stream1.mp3', 'requester': MagicMock()
}
playlist_entry_2 = {
    'title': 'Song 2', 'webpage_url': 'http://googleusercontent.com/youtube.com/2', 'uploader': 'Artist 2',
    'duration': 240, 'thumbnail': '...', 'url': 'http://example.com/stream2.mp3', 'requester': MagicMock()
}

# --- Fixtures ---

@pytest.fixture
def mock_bot():
    bot = MagicMock()
    bot.change_presence = AsyncMock()
    bot.loop = asyncio.new_event_loop()
    bot.loop.create_task = MagicMock()
    yield bot
    bot.loop.close()

@pytest.fixture
def music_cog(mock_bot):
    with patch('discord.ext.tasks.Loop.start'):
        cog = Music(bot=mock_bot)
        cog.save_queue_to_db = AsyncMock()
        # Stub the session-persistence DB writes so tests don't touch sqlite.
        cog.save_session = AsyncMock()
        cog.clear_session = AsyncMock()
        cog.save_now_playing = AsyncMock()
        cog.clear_now_playing = AsyncMock()
        return cog

@pytest.fixture
def mock_ctx():
    ctx = MagicMock()
    ctx.send = AsyncMock()
    ctx.defer = AsyncMock()
    # None marks a classic (prefix) invocation so hybrid command checks use the
    # non-interaction path.
    ctx.interaction = None
    ctx.guild.id = 12345
    ctx.author = MagicMock()
    ctx.author.voice.channel.connect = AsyncMock(return_value=AsyncMock())
    ctx.channel.send = AsyncMock()
    return ctx

@pytest.fixture
def mock_player():
    player = MagicMock(spec=YTDLSource)
    player.title = "Mock Song"
    player.url = "http://example.com/song"
    player.thumbnail = "http://example.com/thumb.jpg"
    player.duration = 180
    player.uploader = "Mock Uploader"
    player.requester = MagicMock()
    player.requester.display_name = "TestUser"
    player.requester.display_avatar.url = "http://example.com/avatar.jpg"
    return player

# --- Core Logic Tests ---

@pytest.mark.asyncio
@patch('cogs.Music.YTDLSource.from_data', new_callable=AsyncMock)
async def test_play_next_with_prefetched_data(mock_from_data, music_cog, mock_ctx, mock_player):
    song = Song(full_song_data, mock_ctx.author)
    music_cog.queues[mock_ctx.guild.id] = [song]
    mock_ctx.guild.voice_client = MagicMock()
    mock_ctx.guild.voice_client.is_connected.return_value = True
    mock_from_data.return_value = mock_player

    await music_cog.play_next(mock_ctx)

    mock_from_data.assert_awaited_once()
    mock_ctx.guild.voice_client.play.assert_called_once()
    music_cog.save_queue_to_db.assert_awaited()

@pytest.mark.asyncio
@patch('cogs.Music.YTDLSource.from_url', new_callable=AsyncMock)
async def test_play_next_with_database_loaded_song(mock_from_url, music_cog, mock_ctx, mock_player):
    db_song_data = {k: v for k, v in full_song_data.items() if k != 'url'}
    song = Song(db_song_data, mock_ctx.author)
    delattr(song, 'stream_url')
    delattr(song, 'data') # FIX: Fully simulate a DB load by removing .data as well

    music_cog.queues[mock_ctx.guild.id] = [song]
    mock_ctx.guild.voice_client = MagicMock()
    mock_ctx.guild.voice_client.is_connected.return_value = True
    mock_from_url.return_value = mock_player

    await music_cog.play_next(mock_ctx)

    mock_from_url.assert_awaited_once()
    mock_ctx.guild.voice_client.play.assert_called_once()

# --- Command Tests ---

@pytest.mark.asyncio
async def test_play_single_song_empty_queue(music_cog, mock_ctx):
    mock_ctx.voice_client = None
    song = Song(full_song_data, mock_ctx.author)
    message_mock = AsyncMock()
    mock_ctx.send.return_value = message_mock

    with patch.object(music_cog, '_search_and_create_song', new_callable=AsyncMock) as mock_search:
        mock_search.return_value = song
        with patch.object(music_cog, 'play_next', new_callable=AsyncMock) as mock_play_next:
            await music_cog.play.callback(music_cog, mock_ctx, query="some song")

            mock_search.assert_awaited_with("some song", mock_ctx.author)
            assert music_cog.queues[mock_ctx.guild.id] == [song]
            mock_play_next.assert_awaited_once()
            message_mock.delete.assert_awaited_once()

@pytest.mark.asyncio
async def test_play_song_while_already_playing(music_cog, mock_ctx):
    mock_ctx.voice_client = MagicMock()
    mock_ctx.voice_client.is_playing.return_value = True
    song = Song(full_song_data, mock_ctx.author)
    message_mock = AsyncMock()
    mock_ctx.send.return_value = message_mock

    with patch.object(music_cog, '_search_and_create_song', new_callable=AsyncMock) as mock_search:
        mock_search.return_value = song
        with patch.object(music_cog, 'play_next', new_callable=AsyncMock) as mock_play_next:
            await music_cog.play.callback(music_cog, mock_ctx, query="a new song")

            mock_search.assert_awaited_with("a new song", mock_ctx.author)
            assert len(music_cog.queues[mock_ctx.guild.id]) == 1
            mock_play_next.assert_not_awaited()
            sent_embed = message_mock.edit.call_args.kwargs['embed']
            assert "Added to Queue" in sent_embed.title

@pytest.mark.asyncio
async def test_play_playlist(music_cog, mock_bot, mock_ctx):
    mock_ctx.voice_client = None
    message_mock = AsyncMock()
    mock_ctx.send.return_value = message_mock

    song1 = Song(playlist_entry_1, mock_ctx.author)
    song2 = Song(playlist_entry_2, mock_ctx.author)

    with patch.object(music_cog, '_search_and_create_song', new_callable=AsyncMock) as mock_search:
        mock_search.side_effect = [song1, song2]
        with patch.object(music_cog, 'play_next', new_callable=AsyncMock) as mock_play_next:
            await music_cog.play.callback(music_cog, mock_ctx, query="spotify playlist link")

            # --- FIX: Adjust assertions ---
            # 1. Assert the "Processing..." message was sent
            mock_ctx.send.assert_awaited_once()

            # 2. Assert the first song was queued
            assert len(music_cog.queues[mock_ctx.guild.id]) == 1
            assert music_cog.queues[mock_ctx.guild.id][0].title == "Song 1"

            # 3. Assert playback was started
            mock_play_next.assert_awaited_once()

            # 4. Assert the background task was created
            mock_bot.loop.create_task.assert_called_once()


@pytest.mark.asyncio
async def test_stop_command(music_cog, mock_ctx):
    mock_vc = MagicMock()
    mock_vc.is_connected.return_value = True
    mock_vc.is_playing.return_value = True
    mock_vc.is_paused.return_value = False
    mock_vc.disconnect = AsyncMock()

    mock_ctx.guild.voice_client = mock_vc

    mock_ctx.author.guild_permissions.administrator = True
    music_cog.queues[mock_ctx.guild.id] = [Song(full_song_data, mock_ctx.author)]

    await music_cog.stop.callback(music_cog, mock_ctx)

    assert not music_cog.queues.get(mock_ctx.guild.id)
    mock_vc.stop.assert_called_once()
    # Responses go through ctx.send so 'ephemeral' is handled correctly.
    mock_ctx.send.assert_awaited_once()

# --- Lazy Playlist Resolution Tests ---

spotify_track_data = {
    'name': 'Bohemian Rhapsody',
    'duration_ms': 354000,
    'artists': [{'name': 'Queen'}],
    'album': {'images': [{'url': 'http://example.com/cover.jpg'}]},
}


def test_song_from_spotify_track_is_unresolved_placeholder():
    requester = MagicMock()
    song = Song.from_spotify_track(spotify_track_data, requester)

    assert song.url is None
    assert song.stream_url is None
    assert song.search_query == 'Bohemian Rhapsody Queen'
    assert song.duration == 354
    assert song.thumbnail == 'http://example.com/cover.jpg'

    # Placeholders must survive a database round-trip still unresolved.
    restored = Song(song.to_dict(), requester)
    assert restored.url is None
    assert restored.search_query == 'Bohemian Rhapsody Queen'


@pytest.mark.asyncio
@patch('cogs.Music.YTDLSource.from_data', new_callable=AsyncMock)
async def test_play_next_resolves_placeholder(mock_from_data, music_cog, mock_ctx, mock_player):
    placeholder = Song.from_spotify_track(spotify_track_data, mock_ctx.author)
    music_cog.queues[mock_ctx.guild.id] = [placeholder]
    mock_ctx.guild.voice_client = MagicMock()
    mock_ctx.guild.voice_client.is_connected.return_value = True
    mock_from_data.return_value = mock_player

    resolved_song = Song(full_song_data, mock_ctx.author)
    with patch.object(music_cog, '_search_and_create_song', new_callable=AsyncMock) as mock_search:
        mock_search.return_value = resolved_song
        await music_cog.play_next(mock_ctx)

    # The placeholder was resolved via its search query and then played.
    mock_search.assert_awaited_once_with('Bohemian Rhapsody Queen', mock_ctx.author)
    assert placeholder.url == full_song_data['webpage_url']
    mock_from_data.assert_awaited_once()
    mock_ctx.guild.voice_client.play.assert_called_once()


@pytest.mark.asyncio
async def test_play_queues_resolved_playlist_instantly(music_cog, mock_ctx):
    """A resolved playlist is queued wholesale with no up-front YouTube searches."""
    mock_ctx.voice_client = None
    mock_ctx.send.return_value = AsyncMock()

    placeholders = [
        Song.from_spotify_track(spotify_track_data, mock_ctx.author),
        Song.from_spotify_track({'name': 'Song 2', 'artists': [{'name': 'Artist 2'}]}, mock_ctx.author),
    ]
    resolution = Resolution(songs=placeholders, is_playlist=True)

    with patch('cogs.Music.resolve_query', new_callable=AsyncMock) as mock_resolve:
        mock_resolve.return_value = resolution
        with patch.object(music_cog, '_search_and_create_song', new_callable=AsyncMock) as mock_search:
            with patch.object(music_cog, 'play_next', new_callable=AsyncMock) as mock_play_next:
                await music_cog.play.callback(
                    music_cog, mock_ctx, query="https://open.spotify.com/playlist/abc123")

                mock_search.assert_not_awaited()
                queued = music_cog.queues[mock_ctx.guild.id]
                assert len(queued) == 2
                assert all(song.url is None and song.search_query for song in queued)
                mock_play_next.assert_awaited_once()

    # The whole batch is persisted with a single database write.
    music_cog.save_queue_to_db.assert_awaited_once_with(mock_ctx.guild.id)


@pytest.mark.asyncio
async def test_play_reports_resolution_error(music_cog, mock_ctx):
    """A resolver error is surfaced to the user and nothing is queued."""
    mock_ctx.voice_client = None
    message_mock = AsyncMock()
    mock_ctx.send.return_value = message_mock

    with patch('cogs.Music.resolve_query', new_callable=AsyncMock) as mock_resolve:
        mock_resolve.return_value = Resolution(error="Apple Music playlists aren't supported.")
        with patch.object(music_cog, 'play_next', new_callable=AsyncMock) as mock_play_next:
            await music_cog.play.callback(
                music_cog, mock_ctx, query="https://music.apple.com/gb/playlist/x/pl.123")

    embed = message_mock.edit.call_args.kwargs['embed']
    assert "Apple Music playlists aren't supported." in embed.description
    assert not music_cog.queues.get(mock_ctx.guild.id)
    mock_play_next.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_cache_roundtrip(music_cog, tmp_path):
    """A resolved search is cached and returned as a placeholder on the next hit."""
    import aiosqlite
    music_cog.db_path = str(tmp_path / "cache.db")
    async with aiosqlite.connect(music_cog.db_path) as db:
        await db.execute('CREATE TABLE search_cache '
                         '(query TEXT PRIMARY KEY, data TEXT NOT NULL, cached_at INTEGER NOT NULL)')
        await db.commit()

    requester = MagicMock()
    song = Song(full_song_data, requester)

    assert await music_cog._search_cache_get("Never Gonna Give You Up") is None
    await music_cog._search_cache_put("Never Gonna Give You Up", song)

    # Case-insensitive hit returns the cached metadata as an unresolved placeholder.
    cached = await music_cog._search_cache_get("never gonna give you up")
    assert cached is not None
    assert cached['webpage_url'] == full_song_data['webpage_url']
    revived = Song(cached, requester)
    assert revived.url == full_song_data['webpage_url']
    assert revived.stream_url is None


def test_song_from_flat_entry_builds_placeholder():
    requester = MagicMock()
    entry = {'id': 'abc123', 'title': 'A Video', 'duration': 100,
             'channel': 'Some Channel', 'thumbnails': [{'url': 'http://t/1.jpg'}]}
    song = Song.from_flat_entry(entry, requester)

    assert song.url == 'https://www.youtube.com/watch?v=abc123'
    assert song.stream_url is None
    assert song.uploader == 'Some Channel'


@pytest.mark.asyncio
async def test_seek_does_not_advance_queue(music_cog, mock_ctx, mock_player):
    """Seeking must replace the source without popping the next queued song."""
    song = Song(full_song_data, mock_ctx.author)
    music_cog.current_song[mock_ctx.guild.id] = song
    music_cog.queues[mock_ctx.guild.id] = [Song(playlist_entry_1, mock_ctx.author)]

    mock_vc = MagicMock()
    mock_vc.is_playing.return_value = True
    mock_vc.is_paused.return_value = False
    mock_vc.source = mock_player
    mock_player.volume = 0.5
    mock_player.url = full_song_data['webpage_url']
    mock_player.duration = 212
    mock_ctx.voice_client = mock_vc
    mock_ctx.guild.voice_client = mock_vc

    with patch('cogs.Music.YTDLSource.from_url', new_callable=AsyncMock) as mock_from_url:
        mock_from_url.return_value = MagicMock()
        await music_cog.seek.callback(music_cog, mock_ctx, position="1:00")

    # Seek requested 60s into the source.
    assert mock_from_url.await_args.kwargs['seek'] == 60
    # The player was stopped and restarted, but the upcoming song is untouched.
    mock_vc.stop.assert_called_once()
    mock_vc.play.assert_called_once()
    assert len(music_cog.queues[mock_ctx.guild.id]) == 1


@pytest.mark.asyncio
async def test_autoplay_toggle(music_cog, mock_ctx):
    assert not music_cog.autoplay_enabled.get(mock_ctx.guild.id)
    await music_cog.autoplay.callback(music_cog, mock_ctx)
    assert music_cog.autoplay_enabled[mock_ctx.guild.id] is True
    await music_cog.autoplay.callback(music_cog, mock_ctx)
    assert music_cog.autoplay_enabled[mock_ctx.guild.id] is False


# --- Auto-Resume Tests ---

@pytest.mark.asyncio
async def test_play_next_saves_session(music_cog, mock_ctx, mock_player):
    """Playing a song should record the voice/text channel for restart resume."""
    song = Song(full_song_data, mock_ctx.author)
    music_cog.queues[mock_ctx.guild.id] = [song]

    mock_vc = MagicMock()
    mock_vc.is_connected.return_value = True
    mock_vc.channel.id = 999
    mock_ctx.guild.voice_client = mock_vc
    mock_ctx.channel.id = 777

    with patch('cogs.Music.YTDLSource.from_data', new_callable=AsyncMock) as mock_from_data:
        mock_from_data.return_value = mock_player
        await music_cog.play_next(mock_ctx)

    music_cog.save_session.assert_awaited_once_with(mock_ctx.guild.id, 999, 777)


@pytest.mark.asyncio
async def test_play_next_clears_session_when_queue_empty(music_cog, mock_ctx):
    """When the queue drains, the saved session must be cleared."""
    music_cog.queues[mock_ctx.guild.id] = []
    mock_vc = MagicMock()
    mock_vc.is_connected.return_value = True
    mock_ctx.guild.voice_client = mock_vc

    await music_cog.play_next(mock_ctx)

    music_cog.clear_session.assert_awaited_once_with(mock_ctx.guild.id)


@pytest.mark.asyncio
async def test_skip_with_nothing_playing_does_not_crash(music_cog, mock_ctx):
    """
    Prefix commands must not pass 'ephemeral' to a raw channel send.

    Regression: Messageable.send() rejects ephemeral, so !skip raised a TypeError
    instead of replying.
    """
    mock_vc = MagicMock()
    mock_vc.source = None
    mock_ctx.guild.voice_client = mock_vc

    await music_cog.skip.callback(music_cog, mock_ctx)

    # Replied through ctx.send (which tolerates ephemeral), not channel.send.
    mock_ctx.send.assert_awaited_once()
    embed = mock_ctx.send.call_args.kwargs['embed']
    assert "Nothing to skip" in embed.description


@pytest.mark.asyncio
async def test_send_response_strips_ephemeral_without_a_context(music_cog):
    """The raw-channel fallback (e.g. resume contexts) must drop 'ephemeral'."""
    channel = AsyncMock()
    context_data = {"is_interaction": False, "ctx": None, "interaction": None,
                    "channel": channel}

    await music_cog._send_response(context_data, content="hi", ephemeral=True)

    assert "ephemeral" not in channel.send.call_args.kwargs


# --- Play Next / Move Tests ---

@pytest.mark.asyncio
async def test_playnext_inserts_at_front(music_cog, mock_ctx):
    existing = Song(playlist_entry_1, mock_ctx.author)
    music_cog.queues[mock_ctx.guild.id] = [existing]
    mock_ctx.voice_client = MagicMock()
    mock_ctx.voice_client.is_playing.return_value = True
    mock_ctx.send.return_value = AsyncMock()

    jumper = Song(full_song_data, mock_ctx.author)
    with patch.object(music_cog, '_collect_songs', new_callable=AsyncMock) as mock_collect:
        mock_collect.return_value = ([jumper], False, None)
        with patch.object(music_cog, 'play_next', new_callable=AsyncMock):
            await music_cog.playnext.callback(music_cog, mock_ctx, query="a song")

    queue = music_cog.queues[mock_ctx.guild.id]
    assert queue[0] is jumper and queue[1] is existing


@pytest.mark.asyncio
async def test_playnext_keeps_playlist_order_at_front(music_cog, mock_ctx):
    existing = Song(playlist_entry_1, mock_ctx.author)
    music_cog.queues[mock_ctx.guild.id] = [existing]
    mock_ctx.voice_client = MagicMock()
    mock_ctx.voice_client.is_playing.return_value = True
    mock_ctx.send.return_value = AsyncMock()

    first = Song.from_spotify_track({'name': 'A', 'artists': [{'name': 'X'}]}, mock_ctx.author)
    second = Song.from_spotify_track({'name': 'B', 'artists': [{'name': 'X'}]}, mock_ctx.author)
    with patch.object(music_cog, '_collect_songs', new_callable=AsyncMock) as mock_collect:
        mock_collect.return_value = ([first, second], True, None)
        with patch.object(music_cog, 'play_next', new_callable=AsyncMock):
            await music_cog.playnext.callback(music_cog, mock_ctx, query="a playlist")

    queue = music_cog.queues[mock_ctx.guild.id]
    assert [queue[0], queue[1], queue[2]] == [first, second, existing]


@pytest.mark.asyncio
async def test_move_reorders_queue_for_requester(music_cog, mock_ctx):
    mock_ctx.author.id = 4242
    mock_ctx.author.guild_permissions.administrator = False
    songs = []
    for title in ("one", "two", "three"):
        song = Song({**full_song_data, 'title': title}, mock_ctx.author)
        song.requester_id = 4242
        songs.append(song)
    music_cog.queues[mock_ctx.guild.id] = songs

    await music_cog.move.callback(music_cog, mock_ctx, position=3, destination=1)

    assert [s.title for s in music_cog.queues[mock_ctx.guild.id]] == ["three", "one", "two"]
    music_cog.save_queue_to_db.assert_awaited()


@pytest.mark.asyncio
async def test_move_rejects_other_peoples_songs(music_cog, mock_ctx):
    mock_ctx.author.id = 1
    mock_ctx.author.guild_permissions.administrator = False
    songs = [Song(full_song_data, mock_ctx.author) for _ in range(2)]
    for song in songs:
        song.requester_id = 999  # queued by someone else
    music_cog.queues[mock_ctx.guild.id] = list(songs)

    await music_cog.move.callback(music_cog, mock_ctx, position=1, destination=2)

    assert music_cog.queues[mock_ctx.guild.id] == songs  # untouched
    embed = mock_ctx.send.call_args.kwargs['embed']
    assert "admin or the person who queued" in embed.description


@pytest.mark.asyncio
async def test_move_rejects_out_of_range(music_cog, mock_ctx):
    music_cog.queues[mock_ctx.guild.id] = [Song(full_song_data, mock_ctx.author) for _ in range(2)]

    await music_cog.move.callback(music_cog, mock_ctx, position=1, destination=99)

    embed = mock_ctx.send.call_args.kwargs['embed']
    assert "Invalid position" in embed.description


# --- Playback Messaging Tests ---

@pytest.mark.asyncio
async def test_now_playing_message_handles_float_duration(music_cog, mock_ctx, mock_player):
    """A float duration must not crash the 'Duration' field formatting."""
    mock_player.duration = 213.0  # some sources report floats
    mock_ctx.channel.send = AsyncMock(return_value="msg")

    result = await music_cog._now_playing_message(mock_ctx, mock_ctx.guild.id, mock_player)

    assert result == "msg"
    embed = mock_ctx.channel.send.call_args.kwargs["embed"]
    dur_field = next(f for f in embed.fields if f.name == "Duration")
    assert dur_field.value == "3:33"


@pytest.mark.asyncio
async def test_play_next_survives_now_playing_error(music_cog, mock_ctx, mock_player):
    """A failing now-playing message must not stop the queue (save still runs)."""
    song = Song(full_song_data, mock_ctx.author)
    music_cog.queues[mock_ctx.guild.id] = [song]
    mock_ctx.guild.voice_client = MagicMock()
    mock_ctx.guild.voice_client.is_connected.return_value = True

    with patch('cogs.Music.YTDLSource.from_data', new_callable=AsyncMock) as mock_from_data:
        mock_from_data.return_value = mock_player
        with patch.object(music_cog, '_now_playing_message', new_callable=AsyncMock) as mock_np:
            mock_np.side_effect = ValueError("embed boom")
            await music_cog.play_next(mock_ctx)  # must not raise

    mock_ctx.guild.voice_client.play.assert_called_once()  # song still started
    music_cog.save_queue_to_db.assert_awaited()            # queue still persisted




@pytest.mark.asyncio
async def test_announce_uses_channel_not_interaction(music_cog):
    """Playback messages go via the channel (permanent token), not ctx.send."""
    ctx = MagicMock()
    ctx.channel.send = AsyncMock(return_value="msg")
    ctx.send = AsyncMock()

    result = await music_cog._announce(ctx, content="hi")

    assert result == "msg"
    ctx.channel.send.assert_awaited_once_with(content="hi")
    ctx.send.assert_not_called()


@pytest.mark.asyncio
async def test_announce_swallows_http_errors(music_cog):
    """A failed status message (e.g. expired token) must not raise / stop playback."""
    ctx = MagicMock()
    ctx.channel.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(), "boom"))

    result = await music_cog._announce(ctx, content="hi")  # must not raise
    assert result is None


@pytest.mark.asyncio
async def test_cleanup_player_message_ignores_expired_token(music_cog):
    """Editing an old now-playing message that 401s must be swallowed."""
    old = AsyncMock()
    old.edit.side_effect = discord.HTTPException(MagicMock(), "Invalid Webhook Token")
    music_cog.now_playing_messages[42] = old

    await music_cog._cleanup_player_message(42)  # must not raise
    assert 42 not in music_cog.now_playing_messages


# --- Web Player Tests ---

def _guild_with_vc(playing=True):
    guild = MagicMock()
    guild.id = 777
    vc = MagicMock()
    vc.is_connected.return_value = True
    vc.is_playing.return_value = playing
    vc.is_paused.return_value = False
    guild.voice_client = vc
    return guild, vc


def test_web_snapshot(music_cog):
    guild, vc = _guild_with_vc()
    song = Song(full_song_data, MagicMock())
    music_cog.current_song[guild.id] = song
    music_cog.song_start_times[guild.id] = time.time()
    music_cog.queues[guild.id] = [Song(playlist_entry_1, MagicMock())]

    snap = music_cog.web_snapshot(guild)
    assert snap["now"]["title"] == full_song_data["title"]
    assert snap["playing"] is True
    assert snap["queue_length"] == 1 and len(snap["queue"]) == 1


def test_web_snapshot_paginates(music_cog):
    guild, vc = _guild_with_vc()
    music_cog.queues[guild.id] = [Song(playlist_entry_1, MagicMock()) for _ in range(37)]

    page1 = music_cog.web_snapshot(guild, offset=0, limit=10)
    assert len(page1["queue"]) == 10 and page1["queue_offset"] == 0 and page1["queue_length"] == 37

    page_last = music_cog.web_snapshot(guild, offset=30, limit=10)
    assert len(page_last["queue"]) == 7 and page_last["queue_offset"] == 30

    # Out-of-range offset is clamped, never errors.
    clamped = music_cog.web_snapshot(guild, offset=999, limit=10)
    assert clamped["queue_offset"] == 36 and len(clamped["queue"]) == 1


def test_web_can_control(music_cog):
    guild, vc = _guild_with_vc()
    channel = MagicMock()
    vc.channel = channel

    admin = MagicMock()
    admin.guild_permissions.administrator = True
    assert music_cog.web_can_control(guild, admin) is True

    listener = MagicMock()
    listener.guild_permissions.administrator = False
    listener.voice.channel = channel
    assert music_cog.web_can_control(guild, listener) is True

    outsider = MagicMock()
    outsider.guild_permissions.administrator = False
    outsider.voice = None
    assert music_cog.web_can_control(guild, outsider) is False
    assert music_cog.web_can_control(guild, None) is False


@pytest.mark.asyncio
async def test_web_control_denied_for_outsider(music_cog):
    guild, vc = _guild_with_vc()
    vc.channel = MagicMock()
    outsider = MagicMock()
    outsider.guild_permissions.administrator = False
    outsider.voice = None

    result = await music_cog.web_control(guild, outsider, "pause")
    assert result["ok"] is False
    vc.pause.assert_not_called()


@pytest.mark.asyncio
async def test_web_control_pause_for_admin(music_cog):
    guild, vc = _guild_with_vc()
    admin = MagicMock()
    admin.guild_permissions.administrator = True

    result = await music_cog.web_control(guild, admin, "pause")
    assert result["ok"] is True
    vc.pause.assert_called_once()


def _listener_in_channel(vc, uid):
    m = MagicMock()
    m.id = uid
    m.bot = False  # counts as a human listener for the vote threshold
    m.guild_permissions.administrator = False
    m.voice.channel = vc.channel
    return m


@pytest.mark.asyncio
async def test_web_skip_requires_vote(music_cog):
    """A non-admin, non-requester web skip registers a vote instead of skipping."""
    guild, vc = _guild_with_vc()
    # Three human listeners -> majority of 2 required.
    vc.channel.members = [_listener_in_channel(vc, i) for i in range(3)]
    music_cog.current_song[guild.id] = Song(full_song_data, MagicMock(id=99))  # requester is someone else

    voter = _listener_in_channel(vc, 1)
    result = await music_cog.web_control(guild, voter, "skip")

    assert result["ok"] is False and result["pending"] is True
    assert "1/2" in result["message"]
    vc.stop.assert_not_called()
    assert 1 in music_cog.skip_votes[guild.id]


@pytest.mark.asyncio
async def test_web_skip_passes_on_second_vote(music_cog):
    guild, vc = _guild_with_vc()
    vc.channel.members = [_listener_in_channel(vc, i) for i in range(3)]  # need 2
    music_cog.current_song[guild.id] = Song(full_song_data, MagicMock(id=99))
    music_cog.skip_votes[guild.id] = {1}  # one vote already in (e.g. from Discord)

    result = await music_cog.web_control(guild, _listener_in_channel(vc, 2), "skip")

    assert result["ok"] is True
    vc.stop.assert_called_once()
    assert guild.id not in music_cog.skip_votes  # votes cleared on pass


@pytest.mark.asyncio
async def test_web_skip_requester_bypasses_vote(music_cog):
    guild, vc = _guild_with_vc()
    vc.channel.members = [_listener_in_channel(vc, i) for i in range(3)]
    requester = _listener_in_channel(vc, 5)
    music_cog.current_song[guild.id] = Song(full_song_data, MagicMock(id=5))  # this member queued it

    result = await music_cog.web_control(guild, requester, "skip")

    assert result["ok"] is True
    vc.stop.assert_called_once()


@pytest.mark.asyncio
async def test_web_stop_requires_vote_for_non_admin(music_cog):
    """Stop wipes the queue, so a non-admin must pass a vote first."""
    guild, vc = _guild_with_vc()
    vc.channel.members = [_listener_in_channel(vc, i) for i in range(3)]
    music_cog.queues[guild.id] = [Song(playlist_entry_1, MagicMock()) for _ in range(5)]

    result = await music_cog.web_control(guild, _listener_in_channel(vc, 1), "stop")

    assert result["ok"] is False and result["pending"] is True
    assert len(music_cog.queues[guild.id]) == 5  # queue untouched


# --- UI and Other Feature Tests ---

@pytest.mark.asyncio
async def test_lyrics_button_creation():
    mock_cog = MagicMock()
    mock_player = MagicMock(spec=YTDLSource)
    mock_player.title = "Bohemian Rhapsody"
    mock_player.uploader = "Queen"

    controls = PlayerControls(music_cog=mock_cog, player=mock_player)

    lyrics_button = next(
        (child for child in controls.children if isinstance(child, discord.ui.Button) and child.label == "Lyrics"), None
    )
    assert lyrics_button is not None
    assert lyrics_button.style == discord.ButtonStyle.link
    assert "genius.com" in lyrics_button.url
    assert "Bohemian+Rhapsody+Queen" in lyrics_button.url

def test_live_player_button_added_when_web_running(mock_player):
    controls = PlayerControls(MagicMock(), mock_player, player_url="https://x.dev/np/1")
    button = next((c for c in controls.children
                   if isinstance(c, discord.ui.Button) and c.label == "Live Player"), None)
    assert button is not None
    assert button.url == "https://x.dev/np/1"


def test_live_player_button_absent_without_web(mock_player):
    controls = PlayerControls(MagicMock(), mock_player)
    assert not any(getattr(c, "label", None) == "Live Player" for c in controls.children)


def test_player_url_none_when_web_disabled(music_cog):
    music_cog.bot.get_cog.return_value = None
    assert music_cog._player_url(123) is None


def test_player_url_built_from_web_base(music_cog):
    web = MagicMock()
    web._runner = object()
    web.base_url = "https://lambda.example.dev/"
    music_cog.bot.get_cog.return_value = web
    assert music_cog._player_url(123) == "https://lambda.example.dev/np/123"


@pytest.mark.asyncio
async def test_queue_command_with_songs(music_cog, mock_ctx, mock_player):
    mock_vc = MagicMock()
    mock_vc.is_playing.return_value = True
    mock_vc.source = mock_player
    mock_ctx.voice_client = mock_vc
    music_cog.queues[mock_ctx.guild.id] = [Song(full_song_data, mock_ctx.author)]

    await music_cog.queue.callback(music_cog, mock_ctx)

    mock_ctx.send.assert_awaited_once()
    sent_view = mock_ctx.send.call_args.kwargs.get('view')
    assert isinstance(sent_view, QueuePaginator)

# --- YouTube stream handoff to FFmpeg ---

def test_ffmpeg_options_pass_ytdlp_headers():
    """FFmpeg must send the headers yt-dlp resolved the stream with, or YouTube 403s."""
    import shlex
    headers = {
        'User-Agent': 'Mozilla/5.0 (ChromiumStylePlatform) Cobalt/Version',
        'Accept': 'text/html,application/xhtml+xml',
        'Accept-Language': 'en-us,en;q=0.5',
    }
    opts = YTDLSource._ffmpeg_options(0, headers)
    # discord.py runs before_options through shlex.split; check the round trip.
    args = shlex.split(opts['before_options'])
    assert args[args.index('-user_agent') + 1] == headers['User-Agent']
    assert args[args.index('-headers') + 1] == (
        "Accept: text/html,application/xhtml+xml\r\nAccept-Language: en-us,en;q=0.5\r\n")
    assert args[:2] == ['-reconnect', '1']
    assert '-ss' not in args
    assert opts['options'] == '-vn'


def test_ffmpeg_options_seek_and_no_headers():
    import shlex
    args = shlex.split(YTDLSource._ffmpeg_options(90)['before_options'])
    assert args[-2:] == ['-ss', '90']
    assert '-headers' not in args and '-user_agent' not in args


def test_ffmpeg_options_does_not_mutate_headers():
    headers = {'User-Agent': 'UA', 'Accept': '*/*'}
    YTDLSource._ffmpeg_options(0, headers)
    assert headers == {'User-Agent': 'UA', 'Accept': '*/*'}


def _fake_audio(*args, **kwargs):
    source = MagicMock(spec=discord.AudioSource)
    source.is_opus.return_value = False
    return source


@pytest.mark.asyncio
async def test_from_data_waits_for_available_at():
    """YouTube's pre-playback wait: opening the stream early returns 403."""
    data = {**full_song_data, 'available_at': time.time() + 4,
            'http_headers': {'User-Agent': 'UA'}}
    with patch('cogs.Music.asyncio.sleep', new_callable=AsyncMock) as mock_sleep, \
            patch('cogs.Music.discord.FFmpegPCMAudio', side_effect=_fake_audio) as mock_ffmpeg:
        await YTDLSource.from_data(data)
    delay = mock_sleep.await_args.args[0]
    assert 3 < delay <= 4
    assert '-user_agent UA' in mock_ffmpeg.call_args.kwargs['before_options']


@pytest.mark.asyncio
async def test_from_data_skips_wait_when_already_available():
    data = {**full_song_data, 'available_at': time.time() - 60}
    with patch('cogs.Music.asyncio.sleep', new_callable=AsyncMock) as mock_sleep, \
            patch('cogs.Music.discord.FFmpegPCMAudio', side_effect=_fake_audio):
        await YTDLSource.from_data(data)
    mock_sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_availability_wait_is_capped():
    data = {**full_song_data, 'available_at': time.time() + 10_000}
    with patch('cogs.Music.asyncio.sleep', new_callable=AsyncMock) as mock_sleep:
        await YTDLSource._wait_until_available(data)
    assert mock_sleep.await_args.args[0] == YTDLSource.MAX_AVAILABILITY_WAIT


# --- Playback failure detection ---

def _exited(code):
    """A fake YTDLSource whose FFmpeg process has exited with ``code``."""
    source = MagicMock(spec=YTDLSource)
    source.ffmpeg_returncode = code
    return source


def test_playback_failed_on_ffmpeg_error_code():
    # 8 is FFmpeg's HTTP error status, e.g. a 403 from YouTube mid-stream.
    assert Music._playback_failed(_exited(8)) is True


def test_playback_failed_false_on_clean_exit():
    assert Music._playback_failed(_exited(0)) is False


def test_playback_failed_false_when_we_killed_it():
    # A deliberate skip/stop kills FFmpeg, which reports a negative status.
    assert Music._playback_failed(_exited(-9)) is False


def test_playback_failed_false_while_still_running():
    # Still running at callback time means we stopped it; cleanup reaps it later.
    assert Music._playback_failed(_exited(None)) is False


def test_playback_failed_false_without_a_player():
    assert Music._playback_failed(None) is False


@pytest.mark.asyncio
async def test_after_callback_flags_a_broken_stream(music_cog, mock_ctx):
    """A positive FFmpeg exit status reaches on_song_end as a failure."""
    song = Song(full_song_data, MagicMock())
    # The callback hands the coroutine to the bot's loop from the voice thread.
    music_cog.bot.loop = asyncio.get_running_loop()
    with patch.object(music_cog, 'on_song_end', new_callable=AsyncMock) as on_end:
        music_cog._make_after(mock_ctx, song, _exited(8))(None)
        await asyncio.sleep(0.05)
        on_end.assert_awaited_once()
        assert on_end.await_args.kwargs['failed'] is True


@pytest.mark.asyncio
async def test_after_callback_does_not_flag_a_finished_song(music_cog, mock_ctx):
    song = Song(full_song_data, MagicMock())
    music_cog.bot.loop = asyncio.get_running_loop()
    with patch.object(music_cog, 'on_song_end', new_callable=AsyncMock) as on_end:
        music_cog._make_after(mock_ctx, song, _exited(0))(None)
        await asyncio.sleep(0.05)
        assert on_end.await_args.kwargs['failed'] is False


@pytest.mark.asyncio
async def test_failed_playback_retries_the_song_once(music_cog, mock_ctx):
    """A broken stream is requeued at the front with its stale stream URL cleared."""
    song = Song(full_song_data, MagicMock())
    assert song.stream_url  # the fast-path URL that just failed
    music_cog.queues[mock_ctx.guild.id] = []

    with patch.object(music_cog, 'play_next', new_callable=AsyncMock) as play_next:
        await music_cog.on_song_end(mock_ctx, song, failed=True)

    assert music_cog.queues[mock_ctx.guild.id] == [song]
    assert song.playback_retried is True
    # Cleared so play_next re-extracts instead of reusing the URL that just 403'd.
    assert song.stream_url is None
    assert song.fetched_at == 0.0
    play_next.assert_awaited_once()
    mock_ctx.channel.send.assert_awaited()


@pytest.mark.asyncio
async def test_failed_playback_gives_up_after_one_retry(music_cog, mock_ctx):
    """A second failure reports the problem and drops the song."""
    song = Song(full_song_data, MagicMock())
    song.playback_retried = True
    music_cog.queues[mock_ctx.guild.id] = []

    with patch.object(music_cog, 'play_next', new_callable=AsyncMock) as play_next:
        await music_cog.on_song_end(mock_ctx, song, failed=True)

    assert music_cog.queues[mock_ctx.guild.id] == []
    play_next.assert_awaited_once()
    embed = mock_ctx.channel.send.await_args.kwargs['embed']
    assert "keeps failing" in embed.description


@pytest.mark.asyncio
async def test_failed_playback_skips_history_and_loop(music_cog, mock_ctx):
    """A song that never really played isn't looped or added to history."""
    gid = mock_ctx.guild.id
    song = Song(full_song_data, MagicMock())
    song.playback_retried = True  # so it is dropped rather than requeued
    music_cog.loop_states[gid] = 'queue'
    music_cog.queues[gid] = []

    with patch.object(music_cog, 'play_next', new_callable=AsyncMock):
        await music_cog.on_song_end(mock_ctx, song, failed=True)

    assert music_cog.queues[gid] == []
    assert not music_cog.song_history.get(gid)


@pytest.mark.asyncio
async def test_clean_play_restores_the_retry_budget(music_cog, mock_ctx):
    """A song that plays through can be retried again if it fails much later."""
    song = Song(full_song_data, MagicMock())
    song.playback_retried = True
    mock_ctx.guild.voice_client = None

    await music_cog.on_song_end(mock_ctx, song, failed=False)

    assert song.playback_retried is False


# --- Jump ---

def _playing_ctx(mock_ctx, music_cog, queue, *, current=None, admin=False):
    """A context where the author shares the bot's voice channel and music is playing."""
    vc = MagicMock()
    vc.is_connected.return_value = True
    vc.is_playing.return_value = True
    vc.is_paused.return_value = False
    vc.channel = MagicMock()
    mock_ctx.voice_client = vc
    mock_ctx.guild.voice_client = vc
    mock_ctx.author.voice.channel = vc.channel
    mock_ctx.author.guild_permissions.administrator = admin
    mock_ctx.author.id = 777
    music_cog.queues[mock_ctx.guild.id] = queue
    if current is not None:
        music_cog.current_song[mock_ctx.guild.id] = current
    return vc


def _song(title, requester_id=777):
    song = Song({**full_song_data, 'title': title}, MagicMock())
    song.requester_id = requester_id
    return song


@pytest.mark.asyncio
async def test_jump_drops_the_songs_in_front_of_the_target(music_cog, mock_ctx):
    queue = [_song("a"), _song("b"), _song("c")]
    vc = _playing_ctx(mock_ctx, music_cog, queue, current=_song("playing"))

    await music_cog.jump.callback(music_cog, mock_ctx, position=3)

    assert [s.title for s in music_cog.queues[mock_ctx.guild.id]] == ["c"]
    # Stopping the player makes the after callback start the new front of the queue.
    vc.stop.assert_called_once()


@pytest.mark.asyncio
async def test_jump_rejects_a_position_outside_the_queue(music_cog, mock_ctx):
    queue = [_song("a"), _song("b")]
    vc = _playing_ctx(mock_ctx, music_cog, queue)

    await music_cog.jump.callback(music_cog, mock_ctx, position=5)

    assert len(music_cog.queues[mock_ctx.guild.id]) == 2
    vc.stop.assert_not_called()
    assert "between 1 and 2" in mock_ctx.send.await_args.kwargs['embed'].description


@pytest.mark.asyncio
async def test_jump_requires_sharing_the_voice_channel(music_cog, mock_ctx):
    queue = [_song("a"), _song("b")]
    vc = _playing_ctx(mock_ctx, music_cog, queue)
    mock_ctx.author.voice.channel = MagicMock()  # a different channel

    await music_cog.jump.callback(music_cog, mock_ctx, position=2)

    assert len(music_cog.queues[mock_ctx.guild.id]) == 2
    vc.stop.assert_not_called()


@pytest.mark.asyncio
async def test_jump_needs_a_vote_from_someone_elses_queue(music_cog, mock_ctx):
    """A non-admin dropping other people's songs has to win a skip vote."""
    queue = [_song("a", requester_id=999), _song("b")]
    vc = _playing_ctx(mock_ctx, music_cog, queue, current=_song("playing", requester_id=999))
    vc.channel.members = [MagicMock(bot=False) for _ in range(6)]

    await music_cog.jump.callback(music_cog, mock_ctx, position=2)

    assert len(music_cog.queues[mock_ctx.guild.id]) == 2  # nothing dropped yet
    vc.stop.assert_not_called()
    assert "Vote to jump" in mock_ctx.send.await_args.kwargs['embed'].description


@pytest.mark.asyncio
async def test_jump_is_immediate_for_an_admin(music_cog, mock_ctx):
    queue = [_song("a", requester_id=999), _song("b", requester_id=999)]
    vc = _playing_ctx(mock_ctx, music_cog, queue,
                      current=_song("playing", requester_id=999), admin=True)

    await music_cog.jump.callback(music_cog, mock_ctx, position=2)

    assert [s.title for s in music_cog.queues[mock_ctx.guild.id]] == ["b"]
    vc.stop.assert_called_once()


@pytest.mark.asyncio
async def test_jump_turns_off_single_song_loop(music_cog, mock_ctx):
    """Otherwise the looped song is requeued at the front and the jump misses."""
    gid = mock_ctx.guild.id
    queue = [_song("a"), _song("b")]
    _playing_ctx(mock_ctx, music_cog, queue, current=_song("playing"))
    music_cog.loop_states[gid] = 'song'

    await music_cog.jump.callback(music_cog, mock_ctx, position=2)

    assert gid not in music_cog.loop_states
    assert "turned off" in mock_ctx.send.await_args.kwargs['embed'].description


@pytest.mark.asyncio
async def test_jump_does_nothing_when_idle(music_cog, mock_ctx):
    mock_ctx.voice_client = None

    await music_cog.jump.callback(music_cog, mock_ctx, position=1)

    assert "not playing anything" in mock_ctx.send.await_args.kwargs['embed'].description


# --- Audio filters ---

def test_filtergraph_defaults_to_none(music_cog):
    assert music_cog._filtergraph(12345) is None


def test_filtergraph_resolves_a_selected_effect(music_cog):
    music_cog.guild_filters[12345] = 'bassboost'
    assert music_cog._filtergraph(12345) == Music.AUDIO_FILTERS['bassboost']


def test_ffmpeg_options_append_the_filtergraph():
    options = YTDLSource._ffmpeg_options(audio_filter='bass=g=12')
    # -af belongs after the input, not among the reconnect/seek arguments.
    assert '-af' in options['options']
    assert '-af' not in options['before_options']


def test_ffmpeg_options_omit_af_without_a_filter():
    assert '-af' not in YTDLSource._ffmpeg_options()['options']


def test_ffmpeg_options_keep_seek_and_filter_separate():
    options = YTDLSource._ffmpeg_options(seek=30, audio_filter='bass=g=12')
    assert '-ss 30' in options['before_options']
    assert '-af' in options['options']


@pytest.mark.asyncio
async def test_filter_without_a_name_lists_the_options(music_cog, mock_ctx):
    await music_cog.audio_effect.callback(music_cog, mock_ctx, name=None)

    embed = mock_ctx.send.await_args.kwargs['embed']
    assert "bassboost" in embed.description
    # The active choice is marked.
    assert "**▸** `none`" in embed.description


@pytest.mark.asyncio
async def test_filter_rejects_an_unknown_name(music_cog, mock_ctx):
    await music_cog.audio_effect.callback(music_cog, mock_ctx, name="earrape")

    assert 12345 not in music_cog.guild_filters
    assert "Unknown filter" in mock_ctx.send.await_args.kwargs['embed'].description


@pytest.mark.asyncio
async def test_filter_restarts_the_current_song(music_cog, mock_ctx):
    _playing_ctx(mock_ctx, music_cog, [], current=_song("playing"))
    music_cog.song_start_times[mock_ctx.guild.id] = time.time() - 42

    with patch.object(music_cog, '_filtergraph_is_valid', new_callable=AsyncMock,
                      return_value=True),             patch.object(music_cog, '_restart_at', new_callable=AsyncMock,
                         return_value=True) as restart:
        await music_cog.audio_effect.callback(music_cog, mock_ctx, name="NightCore")

    assert music_cog.guild_filters[mock_ctx.guild.id] == 'nightcore'
    # Resumes from where the song had got to, not from the beginning.
    assert restart.await_args.args[1] == pytest.approx(42, abs=2)


@pytest.mark.asyncio
async def test_filter_applies_to_the_next_song_when_idle(music_cog, mock_ctx):
    vc = _playing_ctx(mock_ctx, music_cog, [])
    vc.is_playing.return_value = False
    vc.is_paused.return_value = False

    with patch.object(music_cog, '_filtergraph_is_valid', new_callable=AsyncMock,
                      return_value=True):
        await music_cog.audio_effect.callback(music_cog, mock_ctx, name="8d")

    assert music_cog.guild_filters[mock_ctx.guild.id] == '8d'
    assert "next song" in mock_ctx.send.await_args.kwargs['embed'].description


@pytest.mark.asyncio
async def test_filter_keeps_the_setting_if_the_restart_fails(music_cog, mock_ctx):
    """A failed rebuild leaves playback alone but the choice still takes effect later."""
    _playing_ctx(mock_ctx, music_cog, [], current=_song("playing"))
    music_cog.song_start_times[mock_ctx.guild.id] = time.time()

    with patch.object(music_cog, '_filtergraph_is_valid', new_callable=AsyncMock,
                      return_value=True),             patch.object(music_cog, '_restart_at', new_callable=AsyncMock, return_value=False):
        await music_cog.audio_effect.callback(music_cog, mock_ctx, name="slowed")

    assert music_cog.guild_filters[mock_ctx.guild.id] == 'slowed'
    assert "couldn't be restarted" in mock_ctx.send.await_args.kwargs['embed'].description


@pytest.mark.asyncio
async def test_filter_requires_sharing_the_voice_channel(music_cog, mock_ctx):
    _playing_ctx(mock_ctx, music_cog, [], current=_song("playing"))
    mock_ctx.author.voice.channel = MagicMock()

    await music_cog.audio_effect.callback(music_cog, mock_ctx, name="bassboost")

    assert 12345 not in music_cog.guild_filters


@pytest.mark.asyncio
async def test_play_next_applies_the_guild_filter(music_cog, mock_ctx, mock_player):
    """The selected effect reaches the source that play_next builds."""
    song = Song(full_song_data, MagicMock())
    music_cog.queues[mock_ctx.guild.id] = [song]
    music_cog.guild_filters[mock_ctx.guild.id] = 'bassboost'
    mock_ctx.guild.voice_client.is_connected.return_value = True

    with patch('cogs.Music.YTDLSource.from_data', new_callable=AsyncMock,
               return_value=mock_player) as from_data:
        await music_cog.play_next(mock_ctx)

    assert from_data.await_args.kwargs['audio_filter'] == Music.AUDIO_FILTERS['bassboost']


@pytest.mark.asyncio
async def test_filter_is_refused_when_ffmpeg_rejects_the_graph(music_cog, mock_ctx):
    """A graph this FFmpeg can't parse would fail every stream, so it isn't enabled."""
    _playing_ctx(mock_ctx, music_cog, [], current=_song("playing"))

    with patch.object(music_cog, '_filtergraph_is_valid', new_callable=AsyncMock,
                      return_value=False),             patch.object(music_cog, '_restart_at', new_callable=AsyncMock) as restart:
        await music_cog.audio_effect.callback(music_cog, mock_ctx, name="8d")

    assert 12345 not in music_cog.guild_filters
    restart.assert_not_awaited()
    assert "can't apply" in mock_ctx.send.await_args.kwargs['embed'].description


@pytest.mark.asyncio
async def test_turning_the_filter_off_needs_no_validation(music_cog, mock_ctx):
    """`none` has no graph, so it must not depend on an ffmpeg probe succeeding."""
    _playing_ctx(mock_ctx, music_cog, [], current=_song("playing"))
    music_cog.guild_filters[mock_ctx.guild.id] = 'nightcore'

    with patch.object(music_cog, '_filtergraph_is_valid', new_callable=AsyncMock,
                      return_value=False) as validate,             patch.object(music_cog, '_restart_at', new_callable=AsyncMock, return_value=True):
        await music_cog.audio_effect.callback(music_cog, mock_ctx, name="none")

    validate.assert_not_awaited()
    assert music_cog.guild_filters[mock_ctx.guild.id] == 'none'


@pytest.mark.asyncio
async def test_filtergraph_validation_allows_graphs_without_ffmpeg(music_cog):
    """With no ffmpeg to probe against there is nothing to reject on."""
    with patch('asyncio.create_subprocess_exec', side_effect=FileNotFoundError):
        assert await music_cog._filtergraph_is_valid('bass=g=12') is True


@pytest.mark.asyncio
async def test_filtergraph_validation_rejects_a_nonzero_exit(music_cog):
    process = AsyncMock()
    process.communicate = AsyncMock(return_value=(b"", b"No such filter: 'nope'"))
    process.returncode = 1
    with patch('asyncio.create_subprocess_exec', new_callable=AsyncMock,
               return_value=process):
        assert await music_cog._filtergraph_is_valid('nope') is False


# --- Lyrics command ---

@pytest.mark.asyncio
async def test_lyrics_uses_the_current_song(music_cog, mock_ctx):
    music_cog.current_song[mock_ctx.guild.id] = _song("Never Gonna Give You Up")

    with patch('cogs.Music.fetch_lyrics', new_callable=AsyncMock,
               return_value={"plain": "we're no strangers", "synced": None,
                             "matched": "Rick Astley — Never Gonna Give You Up"}) as fetch:
        await music_cog.lyrics.callback(music_cog, mock_ctx, query=None)

    # The playing track's duration is used to reject the wrong recording.
    assert fetch.await_args.args == ("Never Gonna Give You Up", 212)
    embed = mock_ctx.send.await_args.kwargs['embed']
    assert "Rick Astley" in embed.title


@pytest.mark.asyncio
async def test_lyrics_ignores_duration_for_a_typed_query(music_cog, mock_ctx):
    """A title the user typed could be any recording, so don't filter by our length."""
    music_cog.current_song[mock_ctx.guild.id] = _song("something else")

    with patch('cogs.Music.fetch_lyrics', new_callable=AsyncMock,
               return_value={"plain": "words", "synced": None, "matched": "X — Y"}) as fetch:
        await music_cog.lyrics.callback(music_cog, mock_ctx, query="a different song")

    assert fetch.await_args.args == ("a different song", None)


@pytest.mark.asyncio
async def test_lyrics_needs_something_to_look_up(music_cog, mock_ctx):
    await music_cog.lyrics.callback(music_cog, mock_ctx, query=None)

    assert "Nothing is playing" in mock_ctx.send.await_args.kwargs['embed'].description


@pytest.mark.asyncio
async def test_lyrics_reports_when_nothing_matched(music_cog, mock_ctx):
    with patch('cogs.Music.fetch_lyrics', new_callable=AsyncMock, return_value=None):
        await music_cog.lyrics.callback(music_cog, mock_ctx, query="obscure b-side")

    assert "No lyrics found" in mock_ctx.send.await_args.kwargs['embed'].description


@pytest.mark.asyncio
async def test_lyrics_falls_back_to_the_synced_text(music_cog, mock_ctx):
    """When only an LRC body exists, the timestamps are stripped for Discord."""
    with patch('cogs.Music.fetch_lyrics', new_callable=AsyncMock,
               return_value={"plain": None, "synced": "[00:01.00] first\n[00:05.00] second",
                             "matched": "X — Y"}):
        await music_cog.lyrics.callback(music_cog, mock_ctx, query="song")

    description = mock_ctx.send.await_args.kwargs['embed'].description
    assert description == "first\nsecond"


@pytest.mark.asyncio
async def test_lyrics_are_trimmed_to_the_embed_limit(music_cog, mock_ctx):
    long_body = "\n".join(f"line {i}" for i in range(2000))
    with patch('cogs.Music.fetch_lyrics', new_callable=AsyncMock,
               return_value={"plain": long_body, "synced": None, "matched": "X — Y"}):
        await music_cog.lyrics.callback(music_cog, mock_ctx, query="song")

    embed = mock_ctx.send.await_args.kwargs['embed']
    assert len(embed.description) <= Music.LYRICS_EMBED_LIMIT
    # Cut at a line break, so the last line isn't half a word.
    assert not embed.description.endswith("lin")
    assert "trimmed" in embed.footer.text


@pytest.mark.asyncio
async def test_lyrics_treats_an_empty_body_as_no_match(music_cog, mock_ctx):
    with patch('cogs.Music.fetch_lyrics', new_callable=AsyncMock,
               return_value={"plain": "   ", "synced": None, "matched": "X — Y"}):
        await music_cog.lyrics.callback(music_cog, mock_ctx, query="song")

    assert "No lyrics found" in mock_ctx.send.await_args.kwargs['embed'].description


# --- Permanent direct streams (the Juice WRLD API) ---

def _direct_song(requester=None):
    """A song whose stream is a plain file on a URL that never expires."""
    requester = requester or MagicMock()
    return Song({
        'webpage_url': 'https://juicewrldapi.com/juicewrld/files/download/?path=a.mp3',
        'url': 'https://juicewrldapi.com/juicewrld/files/download/?path=a.mp3',
        'title': '2MININHELL',
        'duration': 222,
        'permanent_stream': True,
        'requester': requester,
    }, requester)


def test_a_permanent_stream_never_goes_stale(music_cog):
    """The TTL exists for YouTube's signed URLs; a plain file link doesn't expire."""
    song = _direct_song()
    song.fetched_at = time.time() - (music_cog.STREAM_URL_TTL_SECONDS * 10)
    assert music_cog._song_has_fresh_stream(song) is True


def test_an_expiring_stream_still_goes_stale(music_cog):
    song = Song(full_song_data, MagicMock())
    song.fetched_at = time.time() - (music_cog.STREAM_URL_TTL_SECONDS + 1)
    assert music_cog._song_has_fresh_stream(song) is False


def test_a_song_with_no_stream_is_never_fresh(music_cog):
    song = _direct_song()
    song.stream_url = None
    assert music_cog._song_has_fresh_stream(song) is False


@pytest.mark.asyncio
async def test_retrying_a_direct_file_keeps_its_url(music_cog, mock_ctx):
    """
    There is nothing fresher to fetch for a permanent URL, and clearing it would
    push a direct file link through yt-dlp.
    """
    song = _direct_song()
    original = song.stream_url
    music_cog.queues[mock_ctx.guild.id] = []

    with patch.object(music_cog, 'play_next', new_callable=AsyncMock):
        await music_cog.on_song_end(mock_ctx, song, failed=True)

    assert music_cog.queues[mock_ctx.guild.id] == [song]
    assert song.playback_retried is True
    assert song.stream_url == original


@pytest.mark.asyncio
async def test_a_direct_file_is_dropped_after_a_second_failure(music_cog, mock_ctx):
    song = _direct_song()
    song.playback_retried = True
    music_cog.queues[mock_ctx.guild.id] = []

    with patch.object(music_cog, 'play_next', new_callable=AsyncMock):
        await music_cog.on_song_end(mock_ctx, song, failed=True)

    assert music_cog.queues[mock_ctx.guild.id] == []


@pytest.mark.asyncio
@patch('cogs.Music.YTDLSource.from_url', new_callable=AsyncMock)
@patch('cogs.Music.YTDLSource.from_data', new_callable=AsyncMock)
async def test_seeking_a_direct_file_skips_yt_dlp(mock_from_data, mock_from_url,
                                                  music_cog, mock_ctx, mock_player):
    """Relaunching FFmpeg over the same URL is the whole job — there is no page to re-extract."""
    song = _direct_song()
    music_cog.current_song[mock_ctx.guild.id] = song
    mock_ctx.voice_client = MagicMock()
    mock_ctx.voice_client.source = mock_player
    mock_from_data.return_value = mock_player

    assert await music_cog._restart_at(mock_ctx, 30) is True

    mock_from_url.assert_not_called()
    assert mock_from_data.await_args.args[0] is song.data
    assert mock_from_data.await_args.kwargs['seek'] == 30


@pytest.mark.asyncio
@patch('cogs.Music.YTDLSource.from_url', new_callable=AsyncMock)
@patch('cogs.Music.YTDLSource.from_data', new_callable=AsyncMock)
async def test_seeking_a_youtube_song_still_re_extracts(mock_from_data, mock_from_url,
                                                        music_cog, mock_ctx, mock_player):
    song = Song(full_song_data, MagicMock())
    music_cog.current_song[mock_ctx.guild.id] = song
    mock_ctx.voice_client = MagicMock()
    mock_ctx.voice_client.source = mock_player
    mock_from_url.return_value = mock_player

    assert await music_cog._restart_at(mock_ctx, 30) is True

    mock_from_data.assert_not_called()
    mock_from_url.assert_awaited_once()


@pytest.mark.asyncio
@patch('cogs.Music.YTDLSource.from_data', new_callable=AsyncMock)
async def test_play_next_plays_a_direct_file_without_a_lookup(mock_from_data, music_cog,
                                                              mock_ctx, mock_player):
    """The whole point of the direct source: queue to audio with no extraction."""
    song = _direct_song(mock_ctx.author)
    song.fetched_at = 0.0  # as it comes back from the database
    music_cog.queues[mock_ctx.guild.id] = [song]
    mock_ctx.guild.voice_client = MagicMock()
    mock_ctx.guild.voice_client.is_connected.return_value = True
    mock_from_data.return_value = mock_player

    with patch.object(music_cog, '_refresh_song_data', new_callable=AsyncMock) as refresh:
        await music_cog.play_next(mock_ctx)

    refresh.assert_not_called()
    mock_from_data.assert_awaited_once()
    mock_ctx.guild.voice_client.play.assert_called_once()


# --- Playback circuit breaker ---

def _dead_song(title="Dead Song"):
    """A song whose retry has already been spent, so the next failure is terminal."""
    song = Song({**full_song_data, 'title': title}, MagicMock())
    song.playback_retried = True
    return song


async def _fail_terminally(music_cog, ctx, song):
    with patch.object(music_cog, 'play_next', new_callable=AsyncMock) as play_next:
        await music_cog.on_song_end(ctx, song, failed=True)
    return play_next


@pytest.mark.asyncio
async def test_one_bad_song_does_not_stop_the_queue(music_cog, mock_ctx):
    """A single dud video must still be skipped past, as before."""
    music_cog.queues[mock_ctx.guild.id] = []

    play_next = await _fail_terminally(music_cog, mock_ctx, _dead_song())

    play_next.assert_awaited_once()
    assert music_cog.playback_failures[mock_ctx.guild.id] == 1
    assert music_cog.queues[mock_ctx.guild.id] == []


@pytest.mark.asyncio
async def test_a_run_of_failures_stops_playback_and_keeps_the_queue(music_cog, mock_ctx):
    """
    The bug this exists for: every song failing in turn used to be retried, dropped
    and advanced past, shredding the whole queue in seconds.
    """
    guild_id = mock_ctx.guild.id
    survivors = [Song(playlist_entry_1, MagicMock()), Song(playlist_entry_2, MagicMock())]
    music_cog.queues[guild_id] = list(survivors)

    for index in range(Music.MAX_CONSECUTIVE_FAILURES):
        last = _dead_song(f"Dead {index}")
        play_next = await _fail_terminally(music_cog, mock_ctx, last)

    # The queue is not advanced past the failure that tripped it.
    play_next.assert_not_awaited()
    # And nothing was lost: the tripping song is back at the front.
    assert music_cog.queues[guild_id][0] is last
    assert music_cog.queues[guild_id][1:] == survivors


@pytest.mark.asyncio
async def test_the_tripping_song_gets_its_retry_budget_back(music_cog, mock_ctx):
    """It is probably fine — the cause was upstream — so it must be playable again."""
    music_cog.queues[mock_ctx.guild.id] = []
    for index in range(Music.MAX_CONSECUTIVE_FAILURES):
        last = _dead_song(f"Dead {index}")
        await _fail_terminally(music_cog, mock_ctx, last)

    assert last.playback_retried is False


@pytest.mark.asyncio
async def test_tripping_explains_itself_in_the_channel(music_cog, mock_ctx):
    music_cog.queues[mock_ctx.guild.id] = [Song(playlist_entry_1, MagicMock())]
    for index in range(Music.MAX_CONSECUTIVE_FAILURES):
        await _fail_terminally(music_cog, mock_ctx, _dead_song(f"Dead {index}"))

    embed = mock_ctx.channel.send.await_args.kwargs['embed']
    assert "in a row" in embed.description
    assert "queue is untouched" in embed.description


@pytest.mark.asyncio
async def test_tripping_does_not_arm_the_inactivity_timer(music_cog, mock_ctx):
    """
    _handle_disconnect clears the queue and saves the empty one, so arming the
    timer would bin in two minutes exactly what the breaker just preserved.
    """
    music_cog.queues[mock_ctx.guild.id] = [Song(playlist_entry_1, MagicMock())]
    for index in range(Music.MAX_CONSECUTIVE_FAILURES):
        await _fail_terminally(music_cog, mock_ctx, _dead_song(f"Dead {index}"))

    assert mock_ctx.guild.id not in music_cog.inactive_since


@pytest.mark.asyncio
async def test_the_counter_resets_once_tripped(music_cog, mock_ctx):
    """So the next !play gets a full budget instead of tripping on one failure."""
    music_cog.queues[mock_ctx.guild.id] = []
    for index in range(Music.MAX_CONSECUTIVE_FAILURES):
        await _fail_terminally(music_cog, mock_ctx, _dead_song(f"Dead {index}"))

    assert mock_ctx.guild.id not in music_cog.playback_failures

    # One failure after the trip is treated as isolated again, not as the next strike.
    play_next = await _fail_terminally(music_cog, mock_ctx, _dead_song("After"))
    play_next.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_song_that_plays_clears_the_run(music_cog, mock_ctx):
    guild_id = mock_ctx.guild.id
    music_cog.playback_failures[guild_id] = Music.MAX_CONSECUTIVE_FAILURES - 1
    music_cog.queues[guild_id] = []

    with patch.object(music_cog, 'play_next', new_callable=AsyncMock):
        await music_cog.on_song_end(mock_ctx, Song(full_song_data, MagicMock()))

    assert guild_id not in music_cog.playback_failures


@pytest.mark.asyncio
async def test_giving_up_before_anything_played_does_not_clear_the_run(music_cog, mock_ctx):
    """
    play_next calls on_song_end(ctx, None) when it can't build a player at all.
    Treating that as a clean play would reset the counter on every strike and the
    breaker could never trip.
    """
    guild_id = mock_ctx.guild.id
    music_cog.playback_failures[guild_id] = 2
    music_cog.queues[guild_id] = []

    with patch.object(music_cog, 'play_next', new_callable=AsyncMock):
        await music_cog.on_song_end(mock_ctx, None)

    assert music_cog.playback_failures[guild_id] == 2


@pytest.mark.asyncio
@patch('cogs.Music.YTDLSource.from_data', new_callable=AsyncMock)
@patch('cogs.Music.YTDLSource.from_url', new_callable=AsyncMock)
async def test_a_player_that_cannot_be_built_counts_towards_the_breaker(
        mock_from_url, mock_from_data, music_cog, mock_ctx):
    """Extraction failing for every song is the same systemic problem as a 403 storm."""
    guild_id = mock_ctx.guild.id
    mock_from_url.side_effect = Exception("extraction failed")
    mock_from_data.side_effect = Exception("extraction failed")
    mock_ctx.guild.voice_client = MagicMock()
    mock_ctx.guild.voice_client.is_connected.return_value = True

    music_cog.playback_failures[guild_id] = Music.MAX_CONSECUTIVE_FAILURES - 1
    song = Song(full_song_data, MagicMock())
    music_cog.queues[guild_id] = [song]

    with patch.object(music_cog, 'on_song_end', new_callable=AsyncMock) as on_end:
        await music_cog.play_next(mock_ctx)

    # Tripped instead of advancing, and the song is back in the queue.
    on_end.assert_not_awaited()
    assert music_cog.queues[guild_id] == [song]


@pytest.mark.asyncio
async def test_an_unresolvable_placeholder_counts_towards_the_breaker(music_cog, mock_ctx):
    guild_id = mock_ctx.guild.id
    mock_ctx.guild.voice_client = MagicMock()
    mock_ctx.guild.voice_client.is_connected.return_value = True

    music_cog.playback_failures[guild_id] = Music.MAX_CONSECUTIVE_FAILURES - 1
    placeholder = Song.from_search("Some Track", "Some Artist", MagicMock())
    music_cog.queues[guild_id] = [placeholder]

    with patch.object(music_cog, '_refresh_song_data', new_callable=AsyncMock,
                      return_value=False), \
         patch.object(music_cog, 'on_song_end', new_callable=AsyncMock) as on_end:
        await music_cog.play_next(mock_ctx)

    on_end.assert_not_awaited()
    assert music_cog.queues[guild_id] == [placeholder]


@pytest.mark.asyncio
async def test_disconnecting_clears_the_run(music_cog, mock_ctx):
    guild_id = mock_ctx.guild.id
    music_cog.playback_failures[guild_id] = 2
    vc = MagicMock()
    vc.guild.id = guild_id
    vc.is_connected.return_value = False

    await music_cog._handle_disconnect(vc)

    assert guild_id not in music_cog.playback_failures


# --- Retrying through a different player client ---

async def _play_next_resolving(music_cog, mock_ctx, song, player):
    """Runs play_next down the re-extraction path and returns the from_url mock."""
    music_cog.queues[mock_ctx.guild.id] = [song]
    mock_ctx.guild.voice_client = MagicMock()
    mock_ctx.guild.voice_client.is_connected.return_value = True
    with patch('cogs.Music.YTDLSource.from_url', new_callable=AsyncMock) as from_url:
        from_url.return_value = player
        await music_cog.play_next(mock_ctx)
    return from_url


@pytest.mark.asyncio
async def test_a_first_attempt_uses_the_preferred_clients(music_cog, mock_ctx, mock_player):
    song = Song({k: v for k, v in full_song_data.items() if k != 'url'}, MagicMock())

    from_url = await _play_next_resolving(music_cog, mock_ctx, song, mock_player)

    assert from_url.await_args.kwargs['player_clients'] is None


@pytest.mark.asyncio
async def test_a_retry_resolves_through_the_fallback_clients(music_cog, mock_ctx, mock_player):
    """
    The default client handed back a URL the CDN refused, so re-extracting
    unchanged reproduces the same 403 — which is what the original logs showed.
    """
    song = Song({k: v for k, v in full_song_data.items() if k != 'url'}, MagicMock())
    song.playback_retried = True

    from_url = await _play_next_resolving(music_cog, mock_ctx, song, mock_player)

    clients = from_url.await_args.kwargs['player_clients']
    assert clients == FALLBACK_PLAYER_CLIENTS
    assert clients, "a retry with no alternative client is just the same request again"


def test_the_fallback_list_excludes_the_preferred_client():
    """It is the one that just failed, so retrying through it is pointless."""
    assert FALLBACK_PLAYER_CLIENTS == YOUTUBE_PLAYER_CLIENTS[1:]
    assert YOUTUBE_PLAYER_CLIENTS[0] not in FALLBACK_PLAYER_CLIENTS
