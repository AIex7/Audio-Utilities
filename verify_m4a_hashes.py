#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "mutagen>=1.47.0",
# ]
# ///
"""
Recursively scan .m4a, .mp3, and .aiff/.aif files:
- Computes the 40-char hex SHA-1 hash of the audio packets via
  `ffmpeg -c:a copy -hash sha160 -f hash -`.
- For .m4a: reads/writes `----:com.apple.iTunes:lib_packet_sha1` (UTF-8 hex string).
- For .mp3 and .aiff/.aif: reads/writes ID3 `TXXX:lib_packet_sha1` (UTF-8 hex string).
- If the hash tag is missing, writes it; if already present, verifies it.
- Prints equal count in green and mismatched count + paths in red at the end.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import os
import shutil
import subprocess
import sys
from pathlib import Path

from mutagen.aiff import AIFF
from mutagen.id3 import ID3, ID3NoHeaderError, TXXX
from mutagen.mp4 import AtomDataType, MP4, MP4FreeForm

AUDIO_EXTENSIONS = {".m4a", ".mp3", ".aiff", ".aif"}
MP4_HASH_KEY = "----:com.apple.iTunes:lib_packet_sha1"
ID3_HASH_DESC = "lib_packet_sha1"
ID3_HASH_FRAME_KEY = f"TXXX:{ID3_HASH_DESC}"
ANSI_GREEN = "\033[32m"
ANSI_RED = "\033[31m"
ANSI_RESET = "\033[0m"


def find_audio_files(root: Path) -> list[Path]:
    """Recursively find .m4a, .mp3, and .aiff/.aif files under root, skipping hidden files/folders."""
    audio_files: list[Path] = []
    for current_dir, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        dir_path = Path(current_dir)
        for filename in sorted(files):
            if filename.startswith("."):
                continue
            file_path = dir_path / filename
            if file_path.suffix.lower() in AUDIO_EXTENSIONS:
                audio_files.append(file_path)
    return audio_files


def compute_packet_sha1_hex(ffmpeg: str, audio_path: Path) -> str:
    """Return the 40-char lowercase hex SHA-1 digest of raw compressed audio packets via ffmpeg."""
    res = subprocess.run(
        [
            ffmpeg,
            "-v", "error",
            "-i", str(audio_path),
            "-map", "0:a:0",
            "-c:a", "copy",
            "-hash", "sha160",
            "-f", "hash",
            "-",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"ffmpeg exited with {res.returncode}")
    out = res.stdout.strip()
    if "=" not in out:
        raise RuntimeError(f"Unexpected ffmpeg hash output: {out!r}")
    hex_digest = out.split("=", 1)[1].strip().lower()
    raw = bytes.fromhex(hex_digest)
    if len(raw) != 20:
        raise RuntimeError(f"Expected 20-byte SHA-1 digest, got {len(raw)} bytes")
    return hex_digest


def process_file(ffmpeg: str, audio_path: Path, dry_run: bool) -> tuple[str, Path, str | None]:
    """
    Inspect or write lib_packet_sha1 on an .m4a, .mp3, or .aiff/.aif file.
    Returns (status, path, error_detail) where status is one of:
    'written', 'equal', 'mismatch', 'error'.
    """
    ext = audio_path.suffix.lower()
    try:
        current_hex = compute_packet_sha1_hex(ffmpeg, audio_path)

        if ext == ".m4a":
            mp4 = MP4(audio_path)
            existing = mp4.tags.get(MP4_HASH_KEY) if mp4.tags else None
            stored_hex = bytes(existing[0]).decode("utf-8", errors="replace").strip().lower() if existing else ""
            if not stored_hex:
                if not dry_run:
                    if mp4.tags is None:
                        mp4.add_tags()
                    assert mp4.tags is not None
                    mp4.tags[MP4_HASH_KEY] = [
                        MP4FreeForm(current_hex.encode("utf-8"), dataformat=AtomDataType.UTF8)
                    ]
                    mp4.save()
                return "written", audio_path, None

            return ("equal" if current_hex == stored_hex else "mismatch"), audio_path, None

        if ext == ".mp3":
            try:
                tags = ID3(audio_path)
            except ID3NoHeaderError:
                tags = ID3()

            existing_frame = tags.get(ID3_HASH_FRAME_KEY)
            stored_hex = (
                str(existing_frame.text[0]).strip().lower()
                if existing_frame is not None and getattr(existing_frame, "text", None)
                else ""
            )

            if not stored_hex:
                if not dry_run:
                    tags.add(TXXX(encoding=3, desc=ID3_HASH_DESC, text=[current_hex]))
                    tags.save(audio_path)
                return "written", audio_path, None

            return ("equal" if current_hex == stored_hex else "mismatch"), audio_path, None

        if ext in {".aiff", ".aif"}:
            aiff = AIFF(audio_path)
            existing_frame = aiff.tags.get(ID3_HASH_FRAME_KEY) if aiff.tags else None
            stored_hex = (
                str(existing_frame.text[0]).strip().lower()
                if existing_frame is not None and getattr(existing_frame, "text", None)
                else ""
            )

            if not stored_hex:
                if not dry_run:
                    if aiff.tags is None:
                        aiff.add_tags()
                    assert aiff.tags is not None
                    aiff.tags.add(TXXX(encoding=3, desc=ID3_HASH_DESC, text=[current_hex]))
                    aiff.save()
                return "written", audio_path, None

            return ("equal" if current_hex == stored_hex else "mismatch"), audio_path, None

        return "error", audio_path, f"Unsupported extension: {ext}"
    except Exception as exc:
        return "error", audio_path, str(exc)


def main() -> int:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        print("Error: Missing required tool 'ffmpeg' in PATH.", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser(
        description=(
            "Recursively write missing lib_packet_sha1 packet SHA-1 tags (.m4a: lib_packet_sha1, "
            ".mp3/.aiff/.aif: TXXX:lib_packet_sha1) via ffmpeg, and verify existing hash tags."
        )
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=".",
        help="Root directory to recursively scan (default: current directory)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check existing hashes and preview missing writes without modifying files",
    )
    args = parser.parse_args()

    root = Path(args.directory).resolve()
    if not root.is_dir():
        print(f"Error: Directory does not exist: {root}", file=sys.stderr)
        return 1

    audio_files = find_audio_files(root)
    if not audio_files:
        print("No .m4a, .mp3, or .aiff/.aif files found.")
        return 0

    with ThreadPoolExecutor() as pool:
        results = list(pool.map(lambda p: process_file(ffmpeg, p, args.dry_run), audio_files))

    written = 0
    equal = 0
    mismatched_paths: list[Path] = []
    errors = 0

    for status, path, detail in results:
        rel = path.relative_to(root)
        if status == "written":
            written += 1
            prefix = "[DRY RUN] Would write hash:" if args.dry_run else "[WRITTEN]"
            print(f"{prefix} {rel}")
        elif status == "equal":
            equal += 1
        elif status == "mismatch":
            mismatched_paths.append(rel)
        else:
            errors += 1
            print(f"[ERROR] {rel}: {detail}", file=sys.stderr)

    if mismatched_paths:
        print()
        for rel in mismatched_paths:
            print(f"{ANSI_RED}[MISMATCH] {rel}{ANSI_RESET}")

    print("=" * 60)
    written_label = "Would write" if args.dry_run else "Written"
    print(
        f"{written_label}: {written} | "
        f"{ANSI_GREEN}Equal: {equal}{ANSI_RESET} | "
        f"{ANSI_RED}Not equal: {len(mismatched_paths)}{ANSI_RESET} | "
        f"Errors: {errors}"
    )
    return 1 if (mismatched_paths or errors > 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
