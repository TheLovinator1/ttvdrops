#!/bin/sh
# Convert nginx's boxart-fallback.map into a Caddy snippet.
# Usage: ./convert-boxart-map.sh [tools/nginx/boxart-fallback.map] [tools/caddy/boxart-fallback.caddy]
set -eu

IN="${1:-tools/nginx/boxart-fallback.map}"
OUT="${2:-tools/caddy/boxart-fallback.caddy}"
TMP="$(mktemp)"

{
	echo "# Extract the game ID from any box-art filename:"
	echo "#   /media/games/box_art/229772247_oRRcc9f.jpg -> 229772247"
	echo "map {http.request.orig_uri.path} {box_art_game_id} {"
	printf '\t~(?i)^/media/games/box_art/([0-9]+)(?:_[^/]+)?\\.(?:jpe?g|png|webp|avif)$ "${1}"\n'
	echo '	default ""'
	echo "}"
	echo ""
	echo "# Resolve that game ID to its current local box-art path."
	echo "map {box_art_game_id} {box_art_fallback} {"
	# Lines look like:   "743" /media/games/box_art/743_sYOlPtv.jpg;
	sed -n -E 's|^[[:space:]]*"([0-9]+)"[[:space:]]+([^[:space:];]+);.*$|\t"\1" "\2"|p' "$IN"
	echo '	default ""'
	echo "}"
} > "$TMP"

# Refuse to install an empty map
if ! grep -q '^	"[0-9]' "$TMP"; then
	echo "No entries found in $IN" >&2
	rm -f "$TMP"
	exit 1
fi

install -m 644 "$TMP" "$OUT"
rm -f "$TMP"
echo "Wrote $(grep -c '^	"[0-9]' "$OUT") entries to $OUT"
