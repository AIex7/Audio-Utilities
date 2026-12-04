#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "mutagen>=1.47.0",
# ]
# ///
"""
Recursively convert WAV, AIFF, and AIF files to AAC True VBR (.m4a) using Apple's
`afconvert`, preserving tags and embedded cover art via `mutagen` (joining multiple
artists using Apple Music's convention: 'A & B', 'A, B & C'), and trashing originals
on success.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from mutagen.aiff import AIFF
from mutagen.id3 import ID3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.wave import WAVE

SUPPORTED_EXTENSIONS = {".wav", ".aiff", ".aif"}


def format_apple_music_artists(values: list[str]) -> str:
    """Join multiple artist values using Apple Music convention ('A & B', 'A, B & C')."""
    unique = list(dict.fromkeys(values))
    if len(unique) == 1:
        return unique[0]
    return f"{', '.join(unique[:-1])} & {unique[-1]}"


def _parse_int_part(raw: object, part_index: int = 0) -> int:
    parts = str(raw).split("/", 1)
    if part_index >= len(parts):
        return 0
    text = parts[part_index].strip()
    if not text:
        return 0
    try:
        value = int(text)
    except ValueError:
        return 0
    return value if value > 0 else 0


def _id3_text_values(tags: ID3, frame_id: str) -> list[str]:
    vals: list[str] = []
    for frame in tags.getall(frame_id):
        for item in getattr(frame, "text", []):
            text = str(item).strip()
            if text:
                vals.append(text)
    return vals


def _read_ffprobe_tags(src_path: Path) -> dict[str, str]:
    """Fallback reader for WAV RIFF INFO tags when no ID3 chunk is present."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {}
    res = subprocess.run(
        [ffprobe, "-v", "quiet", "-show_entries", "format_tags", "-of", "json", str(src_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return {}
    try:
        raw_tags = json.loads(res.stdout).get("format", {}).get("tags", {})
    except json.JSONDecodeError:
        return {}
    return {str(k).lower(): str(v).strip() for k, v in raw_tags.items() if str(v).strip()}


def copy_pcm_tags_to_m4a(
    src_path: Path,
    m4a_path: Path,
    encoded_by: str,
) -> None:
    """Copy ID3 (AIFF/WAV) or RIFF INFO (WAV) tags and cover art into m4a_path."""
    ext = src_path.suffix.lower()
    m4a = MP4(m4a_path)
    if m4a.tags is None:
        m4a.add_tags()
    assert m4a.tags is not None

    # Always record afconvert command in ©too (while keeping iTunNORM, iTunSMPB, stik)
    m4a.tags["\xa9too"] = [encoded_by]

    id3_tags: ID3 | None = None
    try:
        container = AIFF(src_path) if ext in {".aiff", ".aif"} else WAVE(src_path)
        if isinstance(container.tags, ID3) and len(container.tags) > 0:
            id3_tags = container.tags
    except Exception:
        id3_tags = None

    if id3_tags is not None:
        simple_text_map = (
            ("TIT2", "\xa9nam"),
            ("TALB", "\xa9alb"),
            ("TCOM", "\xa9wrt"),
            ("TCON", "\xa9gen"),
            ("TCOP", "cprt"),
            ("TIT1", "\xa9grp"),
        )
        for frame_id, mp4_key in simple_text_map:
            vals = _id3_text_values(id3_tags, frame_id)
            if vals:
                m4a.tags[mp4_key] = vals

        for frame_id, mp4_key in (("TPE1", "\xa9ART"), ("TPE2", "aART")):
            vals = _id3_text_values(id3_tags, frame_id)
            if vals:
                m4a.tags[mp4_key] = [format_apple_music_artists(vals)]

        for date_frame in ("TDRC", "TYER"):
            vals = _id3_text_values(id3_tags, date_frame)
            if vals:
                m4a.tags["\xa9day"] = [vals[0]]
                break

        comm_frames = id3_tags.getall("COMM")
        primary_comm = next((f for f in comm_frames if f.desc == ""), None)
        if primary_comm and primary_comm.text:
            cmt_text = str(primary_comm.text[0]).strip()
            if cmt_text:
                m4a.tags["\xa9cmt"] = [cmt_text]

        uslt_frames = id3_tags.getall("USLT")
        if uslt_frames and getattr(uslt_frames[0], "text", ""):
            lyr = str(uslt_frames[0].text).strip()
            if lyr:
                m4a.tags["\xa9lyr"] = [lyr]

        trck_vals = _id3_text_values(id3_tags, "TRCK")
        if trck_vals:
            t_num = _parse_int_part(trck_vals[0], 0)
            t_tot = _parse_int_part(trck_vals[0], 1)
            if t_num > 0 or t_tot > 0:
                m4a.tags["trkn"] = [(t_num, t_tot)]

        tpos_vals = _id3_text_values(id3_tags, "TPOS")
        if tpos_vals:
            d_num = _parse_int_part(tpos_vals[0], 0)
            d_tot = _parse_int_part(tpos_vals[0], 1)
            if d_num > 0 or d_tot > 0:
                m4a.tags["disk"] = [(d_num, d_tot)]

        tcmp_vals = _id3_text_values(id3_tags, "TCMP")
        if tcmp_vals:
            raw_cpil = tcmp_vals[0].lower()
            if raw_cpil in {"1", "true", "yes"}:
                m4a.tags["cpil"] = True
            elif raw_cpil in {"0", "false", "no"}:
                m4a.tags["cpil"] = False

        tbpm_vals = _id3_text_values(id3_tags, "TBPM")
        if tbpm_vals:
            try:
                bpm_int = int(round(float(tbpm_vals[0])))
            except ValueError:
                bpm_int = 0
            if bpm_int > 0:
                m4a.tags["tmpo"] = [bpm_int]

        apic_frames = id3_tags.getall("APIC")
        if apic_frames:
            covers: list[MP4Cover] = []
            sorted_apics = sorted(apic_frames, key=lambda pic: 0 if pic.type == 3 else 1)
            for pic in sorted_apics:
                mime = (pic.mime or "").lower()
                if mime in {"image/jpeg", "image/jpg"}:
                    covers.append(MP4Cover(pic.data, imageformat=MP4Cover.FORMAT_JPEG))
                elif mime == "image/png":
                    covers.append(MP4Cover(pic.data, imageformat=MP4Cover.FORMAT_PNG))
            if covers:
                m4a.tags["covr"] = covers
    else:
        riff_tags = _read_ffprobe_tags(src_path)
        riff_map = (
            (("title",), "\xa9nam"),
            (("artist",), "\xa9ART"),
            (("album_artist", "albumartist"), "aART"),
            (("album",), "\xa9alb"),
            (("composer",), "\xa9wrt"),
            (("genre",), "\xa9gen"),
            (("date", "year"), "\xa9day"),
            (("comment",), "\xa9cmt"),
            (("copyright",), "cprt"),
        )
        for keys, mp4_key in riff_map:
            for key in keys:
                if key in riff_tags:
                    m4a.tags[mp4_key] = [riff_tags[key]]
                    break
        if "track" in riff_tags:
            t_num = _parse_int_part(riff_tags["track"], 0)
            t_tot = _parse_int_part(riff_tags["track"], 1)
            if t_num > 0 or t_tot > 0:
                m4a.tags["trkn"] = [(t_num, t_tot)]
        if "disc" in riff_tags:
            d_num = _parse_int_part(riff_tags["disc"], 0)
            d_tot = _parse_int_part(riff_tags["disc"], 1)
            if d_num > 0 or d_tot > 0:
                m4a.tags["disk"] = [(d_num, d_tot)]

    m4a.save()


def find_sources(root: Path) -> list[Path]:
    sources: list[Path] = []
    for current_dir, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        dir_path = Path(current_dir)
        for filename in sorted(files):
            if filename.startswith("."):
                continue
            file_path = dir_path / filename
            if file_path.suffix.lower() in SUPPORTED_EXTENSIONS:
                sources.append(file_path)
    return sources


def convert_file(
    afconvert: str,
    trash: str,
    source: Path,
    root: Path,
    vbrq: int,
    dry_run: bool = False,
) -> str:
    rel_src = source.relative_to(root)
    dest = source.with_suffix(".m4a")
    rel_dst = dest.relative_to(root)

    if dest.exists():
        print(f"[SKIP] Output already exists: {rel_dst}")
        return "skipped"

    if dry_run:
        print(f"[DRY RUN] Would convert {rel_src} -> {rel_dst} (AAC vbrq={vbrq}) and trash original")
        return "converted"

    print(f"[CONVERT] {rel_src} -> {rel_dst}")
    base_cmd = [
        "afconvert",
        "-d", "aac",
        "-f", "m4af",
        "-s", "3",
        "-ue", "vbrq", str(vbrq),
        "-q", "127",
        "-r", "127",
        "--src-complexity", "bats",
        "--soundcheck-generate",
        "--media-kind", "Music",
    ]

    with tempfile.TemporaryDirectory(dir=source.parent) as temp_dir:
        temp_out = Path(temp_dir) / dest.name
        cmd = [afconvert, *base_cmd[1:], str(source), str(temp_out)]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0 or not temp_out.exists() or temp_out.stat().st_size == 0:
            err = res.stderr.strip() or f"afconvert exited with {res.returncode}"
            print(f"[ERROR] afconvert failed for {rel_src}: {err}", file=sys.stderr)
            return "error"

        try:
            copy_pcm_tags_to_m4a(source, temp_out, encoded_by=" ".join(base_cmd))
        except Exception as exc:
            print(f"[ERROR] Failed copying tags for {rel_src}: {exc}", file=sys.stderr)
            return "error"

        temp_out.replace(dest)

    trash_res = subprocess.run([trash, str(source)], capture_output=True, text=True, check=False)
    if trash_res.returncode != 0:
        err = trash_res.stderr.strip() or f"trash exited with {trash_res.returncode}"
        print(f"[ERROR] Converted {rel_dst}, but failed trashing {rel_src}: {err}", file=sys.stderr)
        return "error"

    print(f"[DONE] {rel_dst}; trashed {rel_src}")
    return "converted"


def main() -> int:
    afconvert = shutil.which("afconvert")
    trash = shutil.which("trash")
    missing = [name for name, path in (("afconvert", afconvert), ("trash", trash)) if not path]
    if missing:
        print(f"Error: Missing required tool(s) in PATH: {', '.join(missing)}", file=sys.stderr)
        return 1
    assert afconvert is not None and trash is not None

    parser = argparse.ArgumentParser(
        description="Recursively convert WAV/AIFF/AIF files to AAC (.m4a) via afconvert, preserving tags and trashing originals."
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=".",
        help="Root directory to recursively scan (default: current directory)",
    )
    parser.add_argument(
        "--vbrq",
        type=int,
        default=109,
        help="True VBR quality setting 0-127 (default: 109)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview conversions without modifying any files",
    )
    args = parser.parse_args()

    root = Path(args.directory).resolve()
    if not root.is_dir():
        print(f"Error: Directory does not exist: {root}", file=sys.stderr)
        return 1

    sources = find_sources(root)
    if not sources:
        print("No WAV, AIFF, or AIF files found.")
        return 0

    converted = skipped = errors = 0
    for src in sources:
        status = convert_file(afconvert, trash, src, root, vbrq=args.vbrq, dry_run=args.dry_run)
        if status == "converted":
            converted += 1
        elif status == "skipped":
            skipped += 1
        else:
            errors += 1

    print("=" * 60)
    print(f"Done. Converted: {converted} | Skipped: {skipped} | Errors: {errors}")
    return 1 if errors > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
