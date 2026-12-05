#!/usr/bin/env bash
set -euo pipefail

VBRQ=109
for arg in "$@"; do
  case "$arg" in
    --high)
      VBRQ=127
      ;;
    *)
      echo "Usage: $(basename "$0") [--high]" >&2
      exit 1
      ;;
  esac
done

echo "Preprocessing audio (AAC True VBR: vbrq=$VBRQ)"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

python3 "$SCRIPT_DIR/convert_ape_to_flac.py"

python3 "$SCRIPT_DIR/split_cue_flac.py"

uv run "$SCRIPT_DIR/extract_flac_covers.py"
python3 "$SCRIPT_DIR/normalize_cover_images.py"
python3 "$SCRIPT_DIR/optimize_images.py"

uv run "$SCRIPT_DIR/convert_lossless_to_aac.py" --vbrq "$VBRQ"

uv run "$SCRIPT_DIR/embed_and_trash_cover.py"

uv run "$SCRIPT_DIR/verify_m4a_hashes.py"


# uv run "$SCRIPT_DIR/check_albums_in_music.py"
uv run "$SCRIPT_DIR/check_consistent_tags.py"
uv run "$SCRIPT_DIR/check_short_audio.py"
uv run "$SCRIPT_DIR/check_indices.py"
uv run "$SCRIPT_DIR/check_missing_metadata.py"

uv run "$SCRIPT_DIR/find_duplicate_singles.py"

uv run "$SCRIPT_DIR/random_spek_preview.py"