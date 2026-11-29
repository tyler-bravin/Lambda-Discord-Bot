"""
Tests for the read-ahead audio buffer.

The bug it fixes: FFmpeg loses its HTTPS connection mid-track, the 64 KiB stdout
pipe drains in a third of a second, and discord.py's read blocks. Audio stalls and
then races, because the pacing loop sleeps for nothing until it has caught up with
its fixed clock. So two things matter here — the buffer has to be deep enough to
absorb a reconnect, and a read must never block long even when it is dry.
"""
import threading
import time

import discord
import pytest

from cogs import buffered_audio
from cogs.buffered_audio import (FRAME_SECONDS, FRAME_SIZE, SILENCE,
                                 BufferedAudioSource, buffered)


class ScriptedSource(discord.AudioSource):
    """A PCM source handing out numbered frames, which can be made to stall."""

    def __init__(self, count=200):
        # Never byte zero: an all-zero frame is indistinguishable from SILENCE.
        self.frames = [bytes([index % 255 + 1]) * FRAME_SIZE for index in range(count)]
        self.index = 0
        self.flowing = threading.Event()
        self.flowing.set()
        self.cleaned = threading.Event()

    def read(self):
        # A stalled stream blocks the reader, exactly as a blocking pipe read does.
        if not self.flowing.wait(5):
            return b""
        if self.index >= len(self.frames):
            return b""
        frame = self.frames[self.index]
        self.index += 1
        return frame

    def is_opus(self):
        return False

    def cleanup(self):
        self.cleaned.set()
        # Killing FFmpeg releases a reader blocked on the pipe.
        self.flowing.set()


class OpusSource(ScriptedSource):
    def is_opus(self):
        return True


def wait_for(predicate, timeout=3.0):
    """Polls until `predicate` holds, so tests don't race the reader thread."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def make_buffer():
    """Builds buffers and guarantees their threads are shut down afterwards."""
    built = []

    def build(source, *, seconds=1.0, prebuffer=0.0):
        buffer = BufferedAudioSource(source, buffer_seconds=seconds,
                                     prebuffer_seconds=prebuffer)
        built.append(buffer)
        return buffer

    yield build
    for buffer in built:
        buffer.cleanup()


# --- Passing audio through ---

def test_frames_come_back_in_order_unchanged(make_buffer):
    source = ScriptedSource(count=5)
    buffer = make_buffer(source, seconds=1.0, prebuffer=0.1)
    buffer.wait_until_primed()
    assert [buffer.read() for _ in range(5)] == source.frames


def test_the_end_of_the_stream_is_reported(make_buffer):
    source = ScriptedSource(count=3)
    buffer = make_buffer(source, seconds=1.0, prebuffer=0.06)
    buffer.wait_until_primed()
    assert wait_for(lambda: buffer._exhausted)
    for _ in range(3):
        assert buffer.read() != b""
    assert buffer.read() == b""


def test_reading_ahead_is_capped(make_buffer):
    """The buffer is a cushion, not a download: memory has to stay bounded."""
    source = ScriptedSource(count=500)
    buffer = make_buffer(source, seconds=20 * FRAME_SECONDS)
    assert wait_for(lambda: len(buffer._frames) == buffer.max_frames)
    time.sleep(0.05)
    # One more may be in the reader's hand, waiting for room.
    assert source.index <= buffer.max_frames + 1


def test_the_buffer_depth_is_reported(make_buffer):
    buffer = make_buffer(ScriptedSource(), seconds=10 * FRAME_SECONDS)
    assert wait_for(lambda: buffer.buffered_seconds == pytest.approx(0.2))


# --- Underruns ---

def test_a_dry_buffer_returns_silence_rather_than_blocking(make_buffer):
    """
    A blocking read is what makes discord.py fall behind its pacing clock, which
    it then works off by firing packets back to back — the speed-up.
    """
    source = ScriptedSource(count=200)
    source.flowing.clear()
    buffer = make_buffer(source, seconds=1.0)

    started = time.monotonic()
    frame = buffer.read()
    elapsed = time.monotonic() - started

    assert frame == SILENCE
    assert elapsed < 0.5, "a dry read must return promptly or the audio speeds up"


def test_audio_resumes_after_a_stall_with_nothing_lost(make_buffer):
    """Late audio still plays; the stall shows up as silence, not as missing music."""
    source = ScriptedSource(count=6)
    source.flowing.clear()
    buffer = make_buffer(source, seconds=1.0)

    assert buffer.read() == SILENCE
    source.flowing.set()
    assert wait_for(lambda: buffer._exhausted)

    played = []
    while True:
        frame = buffer.read()
        if frame == b"":
            break
        if frame != SILENCE:
            played.append(frame)
    assert played == source.frames


def test_an_underrun_is_counted_once_per_episode(make_buffer):
    """Per-frame counting would report 50 underruns a second and mean nothing."""
    source = ScriptedSource(count=200)
    source.flowing.clear()
    buffer = make_buffer(source, seconds=1.0)

    for _ in range(5):
        assert buffer.read() == SILENCE
    assert buffer.underruns == 1
    assert buffer.silence_frames == 5

    source.flowing.set()
    assert wait_for(lambda: len(buffer._frames) > 0)
    assert buffer.read() != SILENCE
    source.flowing.clear()
    assert wait_for(lambda: buffer.read() == SILENCE)
    assert buffer.underruns == 2


def test_a_deep_buffer_absorbs_a_stall_entirely(make_buffer):
    """The reconnects in the log last around a second; eight seconds covers them."""
    source = ScriptedSource(count=500)
    buffer = make_buffer(source, seconds=8.0, prebuffer=0.4)
    buffer.wait_until_primed()
    assert wait_for(lambda: buffer.buffered_seconds >= 1.5)

    source.flowing.clear()  # the stall
    for _ in range(50):     # a second of playback
        assert buffer.read() != SILENCE
    assert buffer.underruns == 0


# --- Priming ---

def test_priming_waits_for_the_prebuffer(make_buffer):
    source = ScriptedSource(count=500)
    buffer = make_buffer(source, seconds=8.0, prebuffer=0.4)
    buffer.wait_until_primed()
    assert len(buffer._frames) >= buffer.prebuffer_frames


def test_priming_gives_up_rather_than_holding_up_playback(make_buffer):
    """A stalled stream must not stop the track from starting at all."""
    source = ScriptedSource(count=500)
    source.flowing.clear()
    buffer = make_buffer(source, seconds=8.0, prebuffer=0.5)
    buffer.prime_timeout = 0.2

    started = time.monotonic()
    buffer.wait_until_primed()
    assert time.monotonic() - started < 2.0


def test_priming_returns_early_on_a_short_stream(make_buffer):
    """A clip shorter than the prebuffer would otherwise wait out the timeout."""
    buffer = make_buffer(ScriptedSource(count=2), seconds=8.0, prebuffer=5.0)
    buffer.prime_timeout = 10.0

    started = time.monotonic()
    buffer.wait_until_primed()
    assert time.monotonic() - started < 2.0


# --- Lifecycle ---

def test_cleanup_stops_the_thread_and_the_source():
    source = ScriptedSource(count=500)
    buffer = BufferedAudioSource(source, buffer_seconds=1.0)
    buffer.cleanup()
    assert source.cleaned.is_set()
    assert not buffer._thread.is_alive()


def test_reads_after_cleanup_end_the_stream():
    buffer = BufferedAudioSource(ScriptedSource(count=500), buffer_seconds=1.0)
    buffer.cleanup()
    assert buffer.read() == b""


def test_a_source_error_ends_the_stream_cleanly(make_buffer):
    """cleanup() closing the pipe under a blocked read raises; that is the end."""
    class BrokenSource(ScriptedSource):
        def read(self):
            raise ValueError("I/O operation on closed file")

    buffer = make_buffer(BrokenSource(), seconds=1.0)
    assert wait_for(lambda: buffer._exhausted)
    assert buffer.read() == b""


def test_an_opus_source_is_refused():
    """The silence handed back on an underrun is PCM and invalid in an Opus stream."""
    with pytest.raises(ValueError):
        BufferedAudioSource(OpusSource(), buffer_seconds=1.0)


def test_the_buffer_is_not_opus(make_buffer):
    assert make_buffer(ScriptedSource(), seconds=1.0).is_opus() is False


# --- The wrapper the player calls ---

@pytest.mark.asyncio
async def test_wrapping_primes_before_playback_starts(monkeypatch):
    monkeypatch.setattr(buffered_audio, "BUFFER_SECONDS", 8.0)
    monkeypatch.setattr(buffered_audio, "PREBUFFER_SECONDS", 0.4)
    source = ScriptedSource(count=500)
    wrapped = await buffered(source)
    try:
        assert isinstance(wrapped, BufferedAudioSource)
        assert len(wrapped._frames) >= wrapped.prebuffer_frames
    finally:
        wrapped.cleanup()


@pytest.mark.asyncio
async def test_the_buffer_can_be_turned_off(monkeypatch):
    """An escape hatch, so this can be ruled out on a live host without a deploy."""
    monkeypatch.setattr(buffered_audio, "BUFFER_SECONDS", 0.0)
    source = ScriptedSource(count=5)
    assert await buffered(source) is source
