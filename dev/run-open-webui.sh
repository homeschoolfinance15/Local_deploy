#!/bin/sh
# Run Open WebUI for a dev box, with the env file that box's boxd generated.
#
#   uv run build/bundle.py open-webui        # once: builds build/out/open-webui-*.tar.gz
#   uv run boxd serve --dev                  # writes dev/box1/open-webui/open-webui.env
#   dev/run-open-webui.sh [box1]             # Open WebUI on dev/box1/open-webui/open-webui.sock
#
# Open WebUI listens where the env file says: a unix socket that only the chat gate uses
# (or TCP if that box's TOML sets open_webui_socket = false).
# Then open the dev box's chat gate (http://127.0.0.1:3000 for box1) after logging in to
# the control panel (http://127.0.0.1:8081). Unpacks the newest bundle into
# build/out/open-webui-dev/ the first time (or when the bundle changes).
set -eu
cd "$(dirname "$0")/.."
BOX="${1:-box1}"
ENV_FILE="dev/$BOX/open-webui/open-webui.env"
if [ ! -f "$ENV_FILE" ]; then
    echo "No $ENV_FILE yet: start the dev box first (uv run boxd serve --dev=$BOX)." >&2
    exit 1
fi
BUNDLE="$(ls -t build/out/open-webui-*.tar.gz 2>/dev/null | head -1 || true)"
if [ -z "$BUNDLE" ]; then
    echo "No Open WebUI bundle: run 'uv run build/bundle.py open-webui' first." >&2
    exit 1
fi
DEST=build/out/open-webui-dev
STAMP="$DEST/.from"
if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$BUNDLE" ]; then
    echo "Unpacking $BUNDLE into $DEST …"
    rm -rf "$DEST"
    mkdir -p "$DEST"
    tar -xzf "$BUNDLE" -C "$DEST" --strip-components=1
    echo "$BUNDLE" > "$STAMP"
fi
if grep -q '^OPEN_WEBUI_SOCKET=' "$ENV_FILE" && ! grep -q -- '--uds' "$DEST/bin/open-webui"; then
    echo "$BUNDLE predates unix-socket support: rebuild it (uv run build/bundle.py open-webui)." >&2
    exit 1
fi
exec "$DEST/bin/open-webui" "$PWD/$ENV_FILE"
