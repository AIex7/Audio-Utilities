#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

python3 "$SCRIPT_DIR/convert_to_flac.py"

python3 "$SCRIPT_DIR/split_cue_flac.py"

python3 "$SCRIPT_DIR/normalize_headroom.py"

find . -type f -iname '*.wav' -print0 | while IFS= read -r -d '' f; do
  out="${f%.*}.m4a"
  afconvert -d aac -f m4af -s 3 -ue vbrq 109 -q 127 -r 127 --src-complexity bats --soundcheck-generate --media-kind Music "$f" "$out" && [ -s "$out" ] && trash "$f"
done

uv run "$SCRIPT_DIR/extract_flac_covers.py"
python3 "$SCRIPT_DIR/normalize_cover_images.py"
python3 "$SCRIPT_DIR/optimize_images.py"


uv run "$SCRIPT_DIR/convert_flac_to_alac.py"
uv run "$SCRIPT_DIR/convert_alac_to_aac.py" -r --vbrq 109

uv run "$SCRIPT_DIR/embed_and_trash_cover.py"


uv run "$SCRIPT_DIR/check_albums_in_music.py"
uv run "$SCRIPT_DIR/check_consistent_tags.py"
uv run "$SCRIPT_DIR/check_short_audio.py"
uv run "$SCRIPT_DIR/check_indices.py"
uv run "$SCRIPT_DIR/check_missing_metadata.py"

uv run "$SCRIPT_DIR/find_duplicate_singles.py"

uv run "$SCRIPT_DIR/random_spek_preview.py"