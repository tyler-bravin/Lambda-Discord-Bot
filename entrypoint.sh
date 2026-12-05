#!/bin/sh
set -e

# Started as root: fix ownership of the data volume, then re-exec this script
# as the unprivileged "app" user. Volumes created by older images (which ran as
# root) are root-owned, so this chown is what lets an existing deployment
# upgrade in place. Nothing else runs as root.
if [ "$(id -u)" = "0" ]; then
    DATA="${DATA_DIR:-/data}"
    mkdir -p "$DATA"
    if [ "$(stat -c %U "$DATA")" != "app" ] || find "$DATA" ! -user app -print -quit | grep -q .; then
        chown -R app:app "$DATA"
    fi
    exec setpriv --reuid=app --regid=app --init-groups env HOME=/home/app sh "$0" "$@"
fi

# yt-dlp breaks whenever YouTube changes their player; always start on the
# latest release. Set YTDLP_AUTO_UPDATE=0 to pin the version baked into the image.
# The bgutil plugin is NOT upgraded here: it's pinned in requirements.txt to
# match the bgutil-provider image tag in docker-compose.yaml.
if [ "${YTDLP_AUTO_UPDATE:-1}" = "1" ]; then
    pip install --no-cache-dir --upgrade yt-dlp \
        || echo "WARNING: yt-dlp upgrade failed; continuing with the installed version"
fi

exec python main.py
