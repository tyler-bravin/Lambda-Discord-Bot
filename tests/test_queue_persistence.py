"""
Tests for queue persistence across a restart, against a real SQLite file.

Two things used to go missing. The song being played is popped off the queue
before that queue is saved, so it survived nowhere and every restart dropped it.
And the restore had no error handling at all: one unreadable entry aborted the
loop, leaving a silently truncated queue — and, because it runs in a bare task,
taking the volume load and the session resume down with it.
"""
import json
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import pytest

from cogs.Music import Music
from cogs.sources import Song

CATALOGUE_URL = ("https://juicewrldapi.com/juicewrld/files/download/?path="
                 "Compilation%2F2.+Unreleased%2FSong.mp3")


@pytest.fixture
def db_path():
    handle, path = tempfile.mkstemp(suffix=".db")
    os.close(handle)
    yield path
    os.unlink(path)


@pytest.fixture
def requester():
    member = MagicMock()
    member.id = 999
    return member


@pytest.fixture
def bot(requester):
    guild = MagicMock()
    guild.id = 12345
    guild.get_member.return_value = requester
    client = MagicMock()
    client.get_guild.return_value = guild
    client.user = MagicMock()
    return client


@pytest.fixture
def cog(bot, db_path):
    """A cog pointed at a real, empty database with the schema in place."""
    with patch('discord.ext.tasks.Loop.start'):
        music = Music(bot=bot)
    music.db_path = db_path
    return music


async def create_schema(path):
    async with aiosqlite.connect(path) as db:
        await db.execute('CREATE TABLE IF NOT EXISTS queues '
                         '(guild_id INTEGER PRIMARY KEY, queue_data TEXT NOT NULL)')
        await db.execute('CREATE TABLE IF NOT EXISTS now_playing '
                         '(guild_id INTEGER PRIMARY KEY, song_data TEXT NOT NULL)')
        await db.commit()


def youtube_song(index, requester):
    return Song({
        'webpage_url': f"https://www.youtube.com/watch?v=vid{index:07d}",
        'url': f"https://rr3---sn-x.googlevideo.com/videoplayback?expire=1&n={index}",
        'title': f"Track {index}", 'duration': 200, 'uploader': "Chan",
    }, requester)


def catalogue_song(index, requester):
    return Song({
        'webpage_url': CATALOGUE_URL, 'url': CATALOGUE_URL, 'permanent_stream': True,
        'title': f"Juice WRLD {index}", 'uploader': "Juice WRLD",
    }, requester)


def mixed_queue(requester, count=27):
    return [youtube_song(index, requester) if index % 3 else catalogue_song(index, requester)
            for index in range(count)]


async def restart(cog, bot, db_path):
    """A fresh cog over the same database, as a redeploy gives you."""
    with patch('discord.ext.tasks.Loop.start'):
        restarted = Music(bot=bot)
    restarted.db_path = db_path
    await restarted.load_queues_from_db()
    return restarted


# --- The whole queue comes back ---

@pytest.mark.asyncio
async def test_a_full_queue_survives_a_restart(cog, bot, db_path, requester):
    await create_schema(db_path)
    cog.queues[12345] = mixed_queue(requester, 27)
    await cog.save_queue_to_db(12345)

    restarted = await restart(cog, bot, db_path)
    assert len(restarted.queues[12345]) == 27


@pytest.mark.asyncio
async def test_the_order_is_preserved(cog, bot, db_path, requester):
    await create_schema(db_path)
    cog.queues[12345] = mixed_queue(requester, 10)
    titles = [song.title for song in cog.queues[12345]]
    await cog.save_queue_to_db(12345)

    restarted = await restart(cog, bot, db_path)
    assert [song.title for song in restarted.queues[12345]] == titles


@pytest.mark.asyncio
async def test_a_catalogue_song_comes_back_ready_to_play(cog, bot, db_path, requester):
    """Permanent stream URLs don't expire, so they need no lookup after a restart."""
    await create_schema(db_path)
    cog.queues[12345] = [catalogue_song(0, requester)]
    await cog.save_queue_to_db(12345)

    restored = (await restart(cog, bot, db_path)).queues[12345][0]
    assert restored.permanent_stream
    assert restored.stream_url == CATALOGUE_URL


# --- The interrupted song ---

@pytest.mark.asyncio
async def test_the_playing_song_survives_a_restart(cog, bot, db_path, requester):
    """It is already off the queue, so without its own record a restart loses it."""
    await create_schema(db_path)
    queue = mixed_queue(requester, 5)
    playing = queue.pop(0)          # what play_next does
    cog.queues[12345] = queue
    await cog.save_queue_to_db(12345)
    await cog._set_current_song(12345, playing)

    restarted = await restart(cog, bot, db_path)
    assert len(restarted.queues[12345]) == 5
    assert restarted.queues[12345][0].title == playing.title


@pytest.mark.asyncio
async def test_the_playing_song_comes_back_even_with_an_empty_queue(cog, bot, db_path,
                                                                    requester):
    await create_schema(db_path)
    await cog.save_queue_to_db(12345)       # empty: deletes the row
    await cog._set_current_song(12345, youtube_song(1, requester))

    restarted = await restart(cog, bot, db_path)
    assert len(restarted.queues[12345]) == 1


@pytest.mark.asyncio
async def test_a_stopped_song_is_not_resurrected(cog, bot, db_path, requester):
    """Clearing it in memory has to clear it on disk, or stop doesn't stick."""
    await create_schema(db_path)
    await cog._set_current_song(12345, youtube_song(1, requester))
    await cog._set_current_song(12345, None)

    restarted = await restart(cog, bot, db_path)
    assert restarted.queues.get(12345, []) == []


@pytest.mark.asyncio
async def test_the_playing_song_is_not_duplicated(cog, bot, db_path, requester):
    """The breaker puts the song back on the queue; it must not also be the record."""
    await create_schema(db_path)
    song = youtube_song(1, requester)
    await cog._set_current_song(12345, song)
    cog.queues[12345] = [song]              # back at the front of the queue
    await cog.save_queue_to_db(12345)
    await cog._set_current_song(12345, None)

    restarted = await restart(cog, bot, db_path)
    assert len(restarted.queues[12345]) == 1


# --- A damaged save no longer costs the rest of the queue ---

@pytest.mark.asyncio
async def test_one_unreadable_song_does_not_cost_the_others(cog, bot, db_path, requester):
    await create_schema(db_path)
    cog.queues[12345] = mixed_queue(requester, 27)
    await cog.save_queue_to_db(12345)

    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT queue_data FROM queues") as cursor:
            stored = json.loads((await cursor.fetchone())[0])
        del stored[3]['requester_id']       # the entry that used to abort the loop
        await db.execute("UPDATE queues SET queue_data = ?", (json.dumps(stored),))
        await db.commit()

    restarted = await restart(cog, bot, db_path)
    assert len(restarted.queues[12345]) == 26


@pytest.mark.asyncio
async def test_unreadable_json_loses_only_that_guild(cog, bot, db_path, requester):
    await create_schema(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("INSERT INTO queues VALUES (?, ?)", (12345, "{not json"))
        await db.commit()

    restarted = await restart(cog, bot, db_path)
    assert restarted.queues.get(12345, []) == []


@pytest.mark.asyncio
async def test_a_short_restore_is_logged(cog, bot, db_path, requester, caplog):
    """A queue that comes back short has to say so, or it can't be diagnosed."""
    await create_schema(db_path)
    cog.queues[12345] = mixed_queue(requester, 5)
    await cog.save_queue_to_db(12345)

    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT queue_data FROM queues") as cursor:
            stored = json.loads((await cursor.fetchone())[0])
        del stored[1]['requester_id']
        await db.execute("UPDATE queues SET queue_data = ?", (json.dumps(stored),))
        await db.commit()

    with caplog.at_level("WARNING"):
        await restart(cog, bot, db_path)
    assert "Restored only 4 of 5" in caplog.text


@pytest.mark.asyncio
async def test_the_restored_total_is_logged(cog, bot, db_path, requester, caplog):
    await create_schema(db_path)
    cog.queues[12345] = mixed_queue(requester, 27)
    await cog.save_queue_to_db(12345)

    with caplog.at_level("INFO"):
        await restart(cog, bot, db_path)
    assert "27 songs across 1 guild(s)" in caplog.text


@pytest.mark.asyncio
async def test_a_guild_the_bot_has_left_is_reported(cog, bot, db_path, requester, caplog):
    await create_schema(db_path)
    cog.queues[12345] = mixed_queue(requester, 4)
    await cog.save_queue_to_db(12345)
    bot.get_guild.return_value = None

    with caplog.at_level("WARNING"):
        restarted = await restart(cog, bot, db_path)
    assert restarted.queues.get(12345, []) == []
    assert "no longer a member" in caplog.text
