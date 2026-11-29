"""
Tests for the queue embed's character budget.

Discord refuses an entire message when one embed field value exceeds 1024
characters, so `!queue` died with a 400 rather than paginating. The Juice WRLD
catalogue brought it on: a playable URL there is the audio file's own path, which
makes one line roughly four times the length of a YouTube one.
"""
from types import SimpleNamespace

import pytest

from cogs.views import (FIELD_VALUE_LIMIT, MIN_TITLE_CHARS, QueuePaginator,
                        _shorten, _song_link)

# A real catalogue URL, which is where the length comes from.
CATALOGUE_URL = (
    "https://juicewrldapi.com/juicewrld/files/download/?path="
    "Compilation%2F2.+Unreleased+Discography%2F1.+JUICED+UP+THE+EP+%28Sessions%29"
    "%2FAin%27t+Talkin%27+Toronto+%28feat.+JuiceTheKidd%29.mp3")
CATALOGUE_TITLE = "Ain't Talkin' Toronto (with RoadRunner GDo)"
YOUTUBE_URL = "https://www.youtube.com/watch?v=mzB1VGEGcSU"


def song(title, url=YOUTUBE_URL, thumbnail=None):
    return SimpleNamespace(title=title, url=url, thumbnail=thumbnail)


def field(embed, name):
    return next(f for f in embed.fields if f.name == name)


# --- Trimming ---

def test_short_text_is_left_alone():
    assert _shorten("Lucid Dreams", 40) == "Lucid Dreams"


def test_long_text_is_cut_and_marked():
    result = _shorten("Lucid Dreams", 8)
    assert len(result) == 8
    assert result.endswith("…")


def test_trimming_never_exceeds_the_limit():
    for limit in range(0, 20):
        assert len(_shorten("a" * 50, limit)) <= limit or limit == 0


# --- Rendering one song ---

def test_a_link_that_fits_is_kept_whole():
    rendered = _song_link("Lucid Dreams", YOUTUBE_URL, FIELD_VALUE_LIMIT)
    assert rendered == f"[Lucid Dreams]({YOUTUBE_URL})"


def test_markdown_in_a_title_is_escaped():
    """Catalogue names carry asterisks and underscores that would style the line."""
    rendered = _song_link("*Lucid* Dreams_V2", YOUTUBE_URL, FIELD_VALUE_LIMIT)
    assert rendered.startswith("[\\*Lucid\\* Dreams\\_V2](")


def test_a_long_title_is_trimmed_but_stays_linked():
    rendered = _song_link("Juice WRLD " * 40, YOUTUBE_URL, 200)
    assert len(rendered) <= 200
    assert rendered.endswith(f"]({YOUTUBE_URL})")


def test_a_url_too_long_to_fit_loses_the_link_not_the_name():
    """Knowing which song is queued beats being able to click it."""
    rendered = _song_link(CATALOGUE_TITLE, CATALOGUE_URL, 100)
    assert len(rendered) <= 100
    assert CATALOGUE_URL not in rendered
    assert rendered.startswith("Ain't Talkin'")


def test_a_song_with_no_url_still_renders():
    assert _song_link("Unknown Track", None, 200) == "Unknown Track"


def test_a_song_with_no_title_renders_a_placeholder():
    assert "Untitled" in _song_link(None, None, 200)


@pytest.mark.parametrize("limit", [30, 60, 120, 205, 1024])
def test_rendering_respects_every_budget(limit):
    assert len(_song_link(CATALOGUE_TITLE, CATALOGUE_URL, limit)) <= limit


# --- The page itself ---

@pytest.mark.asyncio
async def test_a_page_of_catalogue_tracks_fits_the_field():
    """The regression: five of these produced a 1678-character field and a 400."""
    queue = [song(CATALOGUE_TITLE, CATALOGUE_URL) for _ in range(5)]
    embed = await QueuePaginator(queue, None).get_page_embed()
    assert len(field(embed, "Up Next").value) <= FIELD_VALUE_LIMIT


@pytest.mark.asyncio
async def test_no_song_is_dropped_from_a_crowded_page():
    """A song squeezed off its page is unreachable — pagination is by index."""
    queue = [song(f"Track {i} " + "x" * 300, CATALOGUE_URL) for i in range(5)]
    embed = await QueuePaginator(queue, None).get_page_embed()
    value = field(embed, "Up Next").value
    assert len(value) <= FIELD_VALUE_LIMIT
    assert len(value.splitlines()) == 5
    for position in range(1, 6):
        assert f"**{position}.**" in value


@pytest.mark.asyncio
async def test_ordinary_songs_are_untouched():
    queue = [song("Lucid Dreams"), song("Robbery")]
    embed = await QueuePaginator(queue, None).get_page_embed()
    value = field(embed, "Up Next").value
    assert value == (f"**1.** [Lucid Dreams]({YOUTUBE_URL})\n"
                     f"**2.** [Robbery]({YOUTUBE_URL})")


@pytest.mark.asyncio
async def test_numbering_follows_the_page():
    queue = [song(f"Track {i}") for i in range(12)]
    paginator = QueuePaginator(queue, None)
    paginator.current_page = 1
    value = field(await paginator.get_page_embed(), "Up Next").value
    assert value.startswith("**6.**")
    assert "**10.**" in value


@pytest.mark.asyncio
async def test_now_playing_fits_the_field_too():
    playing = song(CATALOGUE_TITLE * 20, CATALOGUE_URL * 4)
    embed = await QueuePaginator([], playing).get_page_embed()
    assert len(field(embed, "Now Playing").value) <= FIELD_VALUE_LIMIT


@pytest.mark.asyncio
async def test_an_empty_queue_still_builds_an_embed():
    embed = await QueuePaginator([], None).get_page_embed()
    assert field(embed, "Now Playing").value == "Nothing is currently playing."
    assert not any(f.name == "Up Next" for f in embed.fields)


@pytest.mark.asyncio
async def test_every_field_on_every_page_fits():
    """Walks a long mixed queue the way a user clicking through would."""
    queue = []
    for i in range(37):
        long_one = i % 2 == 0
        queue.append(song(f"{i} " + (CATALOGUE_TITLE if long_one else "Robbery"),
                          CATALOGUE_URL if long_one else YOUTUBE_URL))
    paginator = QueuePaginator(queue, song(CATALOGUE_TITLE, CATALOGUE_URL))
    for page in range(paginator.total_pages):
        paginator.current_page = page
        embed = await paginator.get_page_embed()
        for embed_field in embed.fields:
            assert len(embed_field.value) <= FIELD_VALUE_LIMIT, f"page {page}"


@pytest.mark.asyncio
async def test_every_name_stays_readable_on_a_crowded_page():
    """Spending early must not leave a later song with an unreadable stub."""
    queue = [song("Z" * 400, CATALOGUE_URL * 3) for _ in range(5)]
    value = field(await QueuePaginator(queue, None).get_page_embed(), "Up Next").value
    for line in value.splitlines():
        name = line.split("** ", 1)[1]
        assert len(name) >= MIN_TITLE_CHARS


def song_of_line_length(position, length):
    """A song whose rendered queue line comes to exactly `length` characters."""
    url = "https://juicewrldapi.com/juicewrld/files/download/?path=" + "x" * 40
    overhead = len(f"**{position}.** ") + len("[]()") + len(url)
    return song("T" * (length - overhead), url)


@pytest.mark.asyncio
async def test_a_typical_catalogue_page_keeps_every_link():
    """
    A catalogue line averages 198 characters, so five of them come to 994 of the
    1024 available. An even 204 per song would strip links this page can afford.
    """
    queue = [song_of_line_length(position, 198) for position in range(1, 6)]
    value = field(await QueuePaginator(queue, None).get_page_embed(), "Up Next").value
    assert len(value) <= FIELD_VALUE_LIMIT
    assert value.count("](") == 5
    assert "…" not in value


@pytest.mark.asyncio
async def test_the_longest_entries_keep_as_many_links_as_fit():
    """Links are given up one at a time, not all at once, as the page fills."""
    queue = [song(CATALOGUE_TITLE, CATALOGUE_URL * 2) for _ in range(5)]
    value = field(await QueuePaginator(queue, None).get_page_embed(), "Up Next").value
    assert len(value) <= FIELD_VALUE_LIMIT
    assert 0 < value.count("](") < 5
