#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
DST="/Applications/Lampa.app/Contents/Resources/smart-watch-backend"

python3 -m py_compile "$DIR/serve.py" "$DIR/adapters.py" "$DIR/torr_hls.py"
node --check "$DIR/localapp/smart-watch/lampa.mjs" "$DIR/localapp/smart-watch/sources.mjs" "$DIR/localapp/smart-watch/quality.mjs"

mkdir -p "$DST/localapp/smart-watch"
cp "$DIR/serve.py" "$DIR/adapters.py" "$DIR/torr_hls.py" "$DST/"
cp "$DIR/localapp/smart-watch/lampa.mjs" \
   "$DIR/localapp/smart-watch/sources.mjs" \
   "$DIR/localapp/smart-watch/quality.mjs" \
   "$DIR/localapp/smart-watch/player.css" \
   "$DIR/localapp/smart-watch/plugin.js" \
   "$DIR/localapp/smart-watch/providers.json" \
   "$DST/localapp/smart-watch/"

echo "Synced smart-watch to $DST"
