#!/usr/bin/env bash
set -euo pipefail

VBRQ=127
MUSIC_DIR="${MUSIC_DIR:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --high)
      VBRQ=127
      shift
      ;;
    --music-dir|-m)
      if [[ $# -lt 2 ]]; then
        echo "Error: $1 requires a path argument." >&2
        exit 1
      fi
      MUSIC_DIR="$2"
      shift 2
      ;;
    --music-dir=*)
      MUSIC_DIR="${1#*=}"
      shift
      ;;
    *)
      echo "Usage: $(basename "$0") [--high] [--music-dir <path>]" >&2
      exit 1
      ;;
  esac
done

if [[ -n "$MUSIC_DIR" ]]; then
  export MUSIC_DIR
fi

# echo "Preprocessing audio (AAC True VBR: vbrq=$VBRQ, MUSIC_DIR=${MUSIC_DIR:-~/Music})"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

python3 "$SCRIPT_DIR/convert_ape_to_flac.py"

python3 "$SCRIPT_DIR/split_cue_flac.py"

uv run "$SCRIPT_DIR/extract_flac_covers.py"
python3 "$SCRIPT_DIR/normalize_cover_images.py"
python3 "$SCRIPT_DIR/optimize_images.py" --max-dim 2160 --min-jpg-kib 1000

# uv run "$SCRIPT_DIR/convert_lossless_to_aac.py" --vbrq "$VBRQ"

uv run "$SCRIPT_DIR/convert_lossless_to_alac_and_aiff.py"

uv run "$SCRIPT_DIR/embed_and_trash_cover.py"

uv run "$SCRIPT_DIR/verify_m4a_hashes.py"


uv run "$SCRIPT_DIR/check_albums_in_music.py"
uv run "$SCRIPT_DIR/check_consistent_tags.py"
uv run "$SCRIPT_DIR/check_short_audio.py"
uv run "$SCRIPT_DIR/check_indices.py"
uv run "$SCRIPT_DIR/check_missing_metadata.py"

uv run "$SCRIPT_DIR/find_duplicate_singles.py"

uv run "$SCRIPT_DIR/random_spek_preview.py"

python3 "$SCRIPT_DIR/tag_dir_green.py"