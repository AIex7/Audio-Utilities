#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "mutagen>=1.47.0",
# ]
# ///
"""
Recursively scan .m4a files:
- If `----:com.apple.iTunes:iTunHASH` is missing, compute the 20-byte SHA-1 hash
  of the compressed audio packets via `ffmpeg -c:a copy -hash sha160 -f hash -`
  and write it to `iTunHASH` (AtomDataType.UTF8, matching Apple's afhash format).
- If `iTunHASH` is already present, recompute the packet SHA-1 and verify whether
  it matches the stored hash.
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

from mutagen.mp4 import AtomDataType, MP4, MP4FreeForm

ITUN_HASH_KEY = "----:com.apple.iTunes:iTunHASH"
ANSI_GREEN = "\033[32m"
ANSI_RED = "\033[31m"
ANSI_RESET = "\033[0m"


def find_m4a_files(root: Path) -> list[Path]:
    """Recursively find .m4a files under root, skipping hidden files/folders."""
    m4a_files: list[Path] = []
    for current_dir, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        dir_path = Path(current_dir)
        for filename in sorted(files):
            if filename.startswith("."):
                continue
            file_path = dir_path / filename
            if file_path.suffix.lower() == ".m4a":
                m4a_files.append(file_path)
    return m4a_files


def compute_packet_sha1(ffmpeg: str, audio_path: Path) -> bytes:
    """Return the 20-byte SHA-1 digest of raw compressed audio packets via ffmpeg."""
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
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"ffmpeg exited with {res.returncode}")
    out = res.stdout.strip()
    if "=" not in out:
        raise RuntimeError(f"Unexpected ffmpeg hash output: {out!r}")
    hex_digest = out.split("=", 1)[1].strip()
    raw = bytes.fromhex(hex_digest)
    if len(raw) != 20:
        raise RuntimeError(f"Expected 20-byte SHA-1 digest, got {len(raw)} bytes")
    return raw


def process_file(ffmpeg: str, audio_path: Path, dry_run: bool) -> tuple[str, Path, str | None]:
    """
    Inspect or write iTunHASH on audio_path.
    Returns (status, path, error_detail) where status is one of:
    'written', 'equal', 'mismatch', 'error'.
    """
    try:
        mp4 = MP4(audio_path)
        existing = mp4.tags.get(ITUN_HASH_KEY) if mp4.tags else None
        current_hash = compute_packet_sha1(ffmpeg, audio_path)

        if not existing:
            if not dry_run:
                if mp4.tags is None:
                    mp4.add_tags()
                assert mp4.tags is not None
                mp4.tags[ITUN_HASH_KEY] = [
                    MP4FreeForm(current_hash, dataformat=AtomDataType.UTF8)
                ]
                mp4.save()
            return "written", audio_path, None

        stored_hash = bytes(existing[0])
        if current_hash == stored_hash:
            return "equal", audio_path, None
        return "mismatch", audio_path, None
    except Exception as exc:
        return "error", audio_path, str(exc)


def main() -> int:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        print("Error: Missing required tool 'ffmpeg' in PATH.", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser(
        description=(
            "Recursively write missing iTunHASH (20-byte packet SHA-1 via ffmpeg) to .m4a files, "
            "and verify existing iTunHASH tags."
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

    m4a_files = find_m4a_files(root)
    if not m4a_files:
        print("No .m4a files found.")
        return 0

    with ThreadPoolExecutor() as pool:
        results = list(pool.map(lambda p: process_file(ffmpeg, p, args.dry_run), m4a_files))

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
