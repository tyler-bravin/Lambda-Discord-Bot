# cogs/buffered_audio.py
"""
A read-ahead buffer between FFmpeg and discord.py.

``FFmpegPCMAudio.read()`` reads 20ms of PCM straight off FFmpeg's stdout pipe, so
the OS pipe — 64 KiB on Linux, about 0.34s of 48kHz stereo PCM — is the only
cushion playback has. When FFmpeg loses its HTTPS connection mid-track and
reconnects, as googlevideo regularly makes it::

    [tls] IO error: Connection reset by peer
    [https] Will reconnect at 1916928 in 0 second(s), error=Connection reset by peer.

that cushion drains in a third of a second and the read blocks. Audio stalls, and
then it speeds up: discord.py paces packets against a fixed clock::

    play_audio(data); self.loops += 1
    next_time = self._start + DELAY * self.loops
    delay = max(0, DELAY + (next_time - time.perf_counter()))

so after a stall the loop is behind that clock and sleeps for nothing until it
catches up, firing packets back to back. Replaying that arithmetic against a 1.2s
stall gives 0.30x playback followed by 2.68x — the slow-down then speed-up.

This module fixes both halves:

* a reader thread keeps seconds of audio ready, so a reconnect is absorbed rather
  than heard;
* if the buffer does run dry, ``read`` hands back a frame of silence instead of
  blocking, which keeps the pacing clock honest. A short silence is audible but
  stays in time, and the audio that arrives late still plays — nothing is dropped.

This is a plain helper, not a cog: it has no setup() and the extension loader
skips it.
"""
import asyncio
import logging
import os
import threading
import time
from collections import deque

import discord

log = logging.getLogger(__name__)

# 20ms of 48kHz 16-bit stereo PCM, the unit discord.py reads and sends.
FRAME_SIZE = discord.opus.Encoder.FRAME_SIZE
FRAME_SECONDS = discord.opus.Encoder.FRAME_LENGTH / 1000.0
SILENCE = b"\x00" * FRAME_SIZE

# How far ahead to read. Eight seconds covers the reconnects seen in practice at
# about 1.5 MiB of memory per stream. Zero disables the buffer entirely, which
# restores the old behaviour if this ever needs ruling out on a live host.
BUFFER_SECONDS = float(os.getenv("AUDIO_BUFFER_SECONDS", "8"))
# How much to have in hand before playback starts. Without this the buffer begins
# empty and the first seconds play as silence; it also covers FFmpeg's own startup,
# which today makes every track open with a small catch-up burst.
PREBUFFER_SECONDS = float(os.getenv("AUDIO_PREBUFFER_SECONDS", "2"))


class BufferedAudioSource(discord.AudioSource):
    """
    Reads ahead from a PCM source on its own thread.

    PCM only: the silence handed back on an underrun is PCM, which would be
    invalid in an Opus stream.
    """

    # discord.AudioSource.__del__ calls cleanup(), so these have to exist even if
    # __init__ raises before setting them up.
    source = None
    _lock = None
    _thread = None

    def __init__(self, source: discord.AudioSource, *, buffer_seconds: float,
                 prebuffer_seconds: float = 0.0):
        if source.is_opus():
            raise ValueError("BufferedAudioSource needs a PCM source, not Opus")
        self.source = source
        self.max_frames = max(1, round(buffer_seconds / FRAME_SECONDS))
        self.prebuffer_frames = min(self.max_frames,
                                    max(0, round(prebuffer_seconds / FRAME_SECONDS)))
        # How long to wait for that prebuffer. Generous enough for a slow start,
        # short enough that a stalled stream doesn't hold up playback: starting
        # with a thin buffer is better than not starting.
        self.prime_timeout = max(2.0, prebuffer_seconds * 2)

        self._frames: deque = deque()
        self._lock = threading.Lock()
        # Both wait on the same lock: the reader for room, the player for frames.
        self._space = threading.Condition(self._lock)
        self._filled = threading.Condition(self._lock)
        self._exhausted = False
        self._closed = False
        self._starved = False

        # Diagnostics, read back by the music cog when a track misbehaves.
        self.underruns = 0
        self.silence_frames = 0

        self._thread = threading.Thread(
            target=self._fill, daemon=True, name=f"audio-buffer:{id(self):#x}")
        self._thread.start()

    # --- Reader thread ---

    def _fill(self):
        """Pulls frames from the wrapped source until it ends or we're closed."""
        while True:
            with self._lock:
                while len(self._frames) >= self.max_frames and not self._closed:
                    self._space.wait()
                if self._closed:
                    return
            try:
                frame = self.source.read()
            except Exception:
                # cleanup() closing the pipe under a blocked read lands here, as
                # does any FFmpeg failure. Either way the stream is over.
                log.debug("Read-ahead buffer stopped by a source error", exc_info=True)
                frame = b""
            with self._lock:
                if self._closed:
                    return
                if frame:
                    self._frames.append(frame)
                else:
                    self._exhausted = True
                self._filled.notify_all()
                if not frame:
                    return

    def wait_until_primed(self):
        """
        Blocks until the prebuffer is in hand, the stream ends, or time runs out.

        Called off the event loop before playback starts, so the buffer is already
        deep when discord.py takes its first frame.
        """
        deadline = time.monotonic() + self.prime_timeout
        with self._lock:
            while (len(self._frames) < self.prebuffer_frames
                   and not self._exhausted and not self._closed):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.debug("Starting playback with %.1fs buffered (wanted %.1fs)",
                              len(self._frames) * FRAME_SECONDS,
                              self.prebuffer_frames * FRAME_SECONDS)
                    return
                self._filled.wait(remaining)

    # --- AudioSource interface ---

    def read(self) -> bytes:
        with self._lock:
            if self._frames:
                if self._starved:
                    self._starved = False
                    log.debug("Read-ahead buffer recovered after %d silent frames",
                              self.silence_frames)
                frame = self._frames.popleft()
                self._space.notify()
                return frame
            if self._exhausted or self._closed:
                return b""
            # Dry, but the stream is still live. Returning silence rather than
            # blocking is what keeps discord.py's pacing clock from falling behind
            # and then racing to catch up.
            if not self._starved:
                self._starved = True
                self.underruns += 1
            self.silence_frames += 1
            return SILENCE

    def is_opus(self) -> bool:
        return False

    def cleanup(self):
        if self._lock is None:  # construction failed; nothing was started
            return
        with self._lock:
            self._closed = True
            self._frames.clear()
            self._space.notify_all()
            self._filled.notify_all()
        # Kills FFmpeg, which also unblocks the reader if it's waiting on the pipe.
        self.source.cleanup()
        self._thread.join(timeout=1.0)

    @property
    def buffered_seconds(self) -> float:
        with self._lock:
            return len(self._frames) * FRAME_SECONDS


async def buffered(source: discord.AudioSource, *, loop=None) -> discord.AudioSource:
    """
    Wraps `source` in a primed read-ahead buffer, or returns it as-is if disabled.

    Priming blocks, so it runs in an executor rather than on the event loop.
    """
    if BUFFER_SECONDS <= 0:
        return source
    buffer = BufferedAudioSource(source, buffer_seconds=BUFFER_SECONDS,
                                 prebuffer_seconds=PREBUFFER_SECONDS)
    loop = loop or asyncio.get_running_loop()
    await loop.run_in_executor(None, buffer.wait_until_primed)
    return buffer
