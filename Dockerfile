# Static FFmpeg binaries. Installing ffmpeg via apt pulls ~205 packages and
# ~466MB of X11/OpenGL/SDL dependencies we never use for audio-only playback;
# copying a static build instead cuts minutes off the build and shrinks the image.
FROM mwader/static-ffmpeg:7.1 AS ffmpeg

# yt-dlp needs an external JavaScript runtime to solve YouTube's player
# challenges; without one, YouTube extraction returns no playable audio formats.
# Deno is yt-dlp's default runtime and is picked up automatically from PATH.
FROM denoland/deno:bin-2.5.6 AS deno

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data

# discord.py encodes voice audio with libopus, which is a separate shared library
# from the ffmpeg binaries below (ffmpeg decodes the source; libopus encodes what
# gets sent to Discord). Installing ffmpeg via apt used to pull this in implicitly.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libopus0 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/
COPY --from=deno /deno /usr/local/bin/deno

# The bot runs as an unprivileged "app" user (entrypoint.sh drops to it).
# Dependencies live in a venv that user owns, so the runtime yt-dlp self-update
# can still pip install without needing root.
RUN groupadd --system app \
    && useradd --system --gid app --home-dir /home/app --create-home app \
    && python -m venv /opt/venv \
    && chown -R app:app /opt/venv
ENV VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app

# Dependencies are installed before the source is copied so this layer stays
# cached; editing the bot's code then rebuilds in seconds.
COPY --chown=app:app requirements.txt .
RUN su app -s /bin/sh -c "pip install --no-cache-dir -r requirements.txt"

# Source is root-owned and read-only to the bot; only /data and the venv are writable.
COPY . .

RUN mkdir -p /data && chown app:app /data
VOLUME ["/data"]

# Optional TaskBoard web dashboard (only serves traffic when WEB_ENABLED=1).
EXPOSE 8080

# Passes while main.py keeps refreshing its heartbeat file.
HEALTHCHECK --interval=60s --timeout=10s --start-period=120s --retries=3 \
    CMD ["python", "healthcheck.py"]

ENTRYPOINT ["sh", "/app/entrypoint.sh"]
