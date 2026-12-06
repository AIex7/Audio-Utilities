#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "mutagen>=1.47.0",
# ]
# ///
"""
Unified lossless-to-AAC converter with album-level True Peak headroom normalization:
- Supports .flac, .wav, .aiff, .aif, and ALAC .m4a (skips non-ALAC .m4a such as AAC).
- Measures True Peak (ffmpeg ebur128) across each folder and computes one uniform gain
  to keep the folder's max peak <= target_dbtp (default -1.0 dBTP).
- When attenuation is needed, attenuates in 64-bit float into a temporary 32-bit float
  CAF (`pcm_f32le`, no 4 GiB size limit), verifies with `afclip -x` and a gain-compensated
  null test, and feeds the CAF straight to `afconvert` for single-pass AAC True VBR.
- When no attenuation is needed, feeds the original lossless file straight to `afconvert`.
- Verifies every final AAC `.m4a` with `afclip -x`; if any track in the folder clips after
  AAC encoding, re-encodes the folder from the original lossless files with additional
  uniform headroom until all tracks pass `afclip -x`.
- Copies all tags and embedded cover art directly from the original source file to the
  final .m4a via mutagen (joining multi-artist tags using Apple Music's convention:
  'A & B', 'A, B & C'), preserving iTunNORM, iTunSMPB, stik, and ©too.
- Atomically moves the .m4a into place and trashes non-.m4a originals on success.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from mutagen.aiff import AIFF
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.wave import WAVE

SUPPORTED_EXTS = {".flac", ".wav", ".aiff", ".aif", ".m4a"}
CAF_CODEC = "pcm_f32le"
MAX_AAC_CLIP_RETRIES = 8
AAC_CLIP_MARGIN_DB = 0.25
_AFCLIP_ROW_RE = re.compile(
    r"^\s*\d+\.\d+\s+\d+\.\d+\s+\d+\s+[+-]?\d+\.\d+\s+([+-]?\d+\.\d+)\s*$"
)
PROTECTED_MP4_KEYS = {
    "----:com.apple.iTunes:iTunNORM",
    "----:com.apple.iTunes:iTunSMPB",
    "stik",
    "\xa9too",
}
JOINED_ARTIST_MP4_KEYS = {"\xa9ART", "aART"}

FLAC_TEXT_TAG_MAP: tuple[tuple[tuple[str, ...], str], ...] = (
    (("title",), "\xa9nam"),
    (("artist",), "\xa9ART"),
    (("albumartist", "album artist"), "aART"),
    (("album",), "\xa9alb"),
    (("composer",), "\xa9wrt"),
    (("genre",), "\xa9gen"),
    (("date", "year"), "\xa9day"),
    (("comment", "description"), "\xa9cmt"),
    (("copyright",), "cprt"),
    (("grouping", "contentgroup"), "\xa9grp"),
    (("work",), "\xa9wrk"),
    (("movementname",), "\xa9mvn"),
    (("lyrics", "unsyncedlyrics"), "\xa9lyr"),
)


def format_apple_music_artists(values: list[str]) -> str:
    """Join multiple artist values using Apple Music convention ('A & B', 'A, B & C')."""
    unique = list(dict.fromkeys(values))
    if len(unique) == 1:
        return unique[0]
    return f"{', '.join(unique[:-1])} & {unique[-1]}"


def _cleaned_strs(values: object) -> list[str]:
    if not values:
        return []
    if isinstance(values, (list, tuple)):
        return [str(v).strip() for v in values if str(v).strip()]
    text = str(values).strip()
    return [text] if text else []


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


def _read_flac_pair(flac_tags: FLAC, number_key: str, total_keys: tuple[str, ...]) -> tuple[int, int]:
    num = total = 0
    raw_num = flac_tags.get(number_key)
    if raw_num:
        num = _parse_int_part(raw_num[0], 0)
        total = _parse_int_part(raw_num[0], 1)
    if total == 0:
        for key in total_keys:
            raw_total = flac_tags.get(key)
            if raw_total:
                total = _parse_int_part(raw_total[0], 0)
                if total > 0:
                    break
    return num, total


def _id3_text_values(tags: ID3, frame_id: str) -> list[str]:
    vals: list[str] = []
    for frame in tags.getall(frame_id):
        for item in getattr(frame, "text", []):
            text = str(item).strip()
            if text:
                vals.append(text)
    return vals


def trash_file(path: Path) -> None:
    """Move a file to macOS Trash using `trash` (with Finder AppleScript fallback)."""
    if not path.exists():
        return
    trash_bin = shutil.which("trash")
    if trash_bin:
        subprocess.run([trash_bin, str(path)], check=True)
    else:
        abs_path = str(path.resolve()).replace('"', '\\"')
        subprocess.run(
            ["osascript", "-e", f'tell application "Finder" to delete POSIX file "{abs_path}"'],
            check=True,
            stdout=subprocess.DEVNULL,
        )


def probe_file(path: Path) -> dict:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v", "quiet",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return json.loads(proc.stdout)


def get_audio_stream(probe: dict) -> dict | None:
    for stream in probe.get("streams", []):
        if stream.get("codec_type") == "audio":
            return stream
    return None


def measure_true_peak(path: Path) -> float:
    """Measure True Peak (dBTP) using ffmpeg's ebur128 filter."""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-nostats",
            "-vn",
            "-i", str(path),
            "-map", "0:a:0",
            "-af", "ebur128=peak=true",
            "-f", "null",
            "-",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    match = re.search(r"True peak:\s*\n\s*Peak:\s*([+-]?\d+(?:\.\d+)?)\s*dBFS", proc.stderr)
    if not match:
        raise RuntimeError(f"Could not parse True Peak from ffmpeg output for {path}")
    return float(match.group(1))


def check_afclip(path: Path) -> tuple[bool, str, float | None]:
    """Run `afclip -x` and return (passed, summary, max_clip_db)."""
    proc = subprocess.run(
        ["afclip", "-x", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        raise RuntimeError(f"afclip exited with {proc.returncode} on {path}: {combined.strip()}")

    if "-- no samples clipped --" in combined and "CLIPPED SAMPLES:" not in combined:
        return True, "clean", None

    max_db: float | None = None
    total_lines: list[str] = []
    for line in combined.splitlines():
        m = _AFCLIP_ROW_RE.match(line)
        if m:
            db = float(m.group(1))
            if max_db is None or db > max_db:
                max_db = db
        elif "total clipped samples" in line:
            total_lines.append(" ".join(line.split()))

    parts: list[str] = []
    if max_db is not None:
        parts.append(f"max +{max_db:.2f} dB")
    parts.extend(total_lines)
    summary = "; ".join(parts) if parts else combined.strip()[:200]
    return False, summary, max_db


def _parse_astats_db(text: str, label: str) -> float:
    m = re.search(rf"{re.escape(label)}:\s*(-inf|[+-]?\d+(?:\.\d+)?)", text)
    if not m:
        raise RuntimeError(f"Could not parse '{label}' from ffmpeg astats output")
    val = m.group(1)
    return float("-inf") if val == "-inf" else float(val)


def verify_null_test(
    src: Path,
    caf_path: Path,
    applied_gain_db: float,
    src_audio: dict,
) -> tuple[bool, str]:
    """Verify 32-bit float CAF matches source rate/channels/samples and nulls cleanly."""
    dst_probe = probe_file(caf_path)
    dst_audio = get_audio_stream(dst_probe)
    if not dst_audio:
        return False, "CAF output has no audio stream"

    if dst_audio.get("codec_name") != CAF_CODEC:
        return False, f"unexpected CAF codec: {dst_audio.get('codec_name')} (expected {CAF_CODEC})"

    for field in ("sample_rate", "channels"):
        if str(src_audio.get(field)) != str(dst_audio.get(field)):
            return False, f"stream mismatch on {field}: src={src_audio.get(field)} vs dst={dst_audio.get(field)}"

    src_dur_ts = src_audio.get("duration_ts")
    dst_dur_ts = dst_audio.get("duration_ts")
    if src_dur_ts is not None and dst_dur_ts is not None and int(src_dur_ts) != int(dst_dur_ts):
        return False, f"sample count mismatch: src={src_dur_ts} vs dst={dst_dur_ts}"

    inv_linear = -(10.0 ** (-applied_gain_db / 20.0))
    filter_graph = (
        f"[1:a]volume={inv_linear:.12f}:precision=double[inv];"
        f"[0:a][inv]amix=inputs=2:normalize=0:duration=longest,astats=measure_perchannel=0"
    )
    proc = subprocess.run(
        [
            "ffmpeg",
            "-nostats",
            "-vn",
            "-i", str(src),
            "-vn",
            "-i", str(caf_path),
            "-filter_complex", filter_graph,
            "-f", "null",
            "-",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return False, f"ffmpeg null-test failed ({proc.returncode}): {proc.stderr.strip()}"

    peak_db = _parse_astats_db(proc.stderr, "Peak level dB")
    rms_db = _parse_astats_db(proc.stderr, "RMS level dB")

    atten = abs(applied_gain_db)
    max_peak_db = min(-115.0 + atten, -85.0)
    max_rms_db = min(-120.0 + atten, -90.0)

    summary = f"null peak={peak_db:.2f} dBFS (limit {max_peak_db:.1f}), rms={rms_db:.2f} dBFS (limit {max_rms_db:.1f})"
    if peak_db > max_peak_db or rms_db > max_rms_db:
        return False, f"null test exceeded tolerance: {summary}"
    return True, summary


def copy_source_tags_to_m4a(
    src_path: Path,
    dst_m4a: Path,
    probe: dict,
    encoded_by: str,
) -> None:
    """Copy tags and cover art directly from src_path (.flac/.m4a/.aiff/.aif/.wav) to dst_m4a."""
    ext = src_path.suffix.lower()
    dst = MP4(dst_m4a)
    if dst.tags is None:
        dst.add_tags()
    assert dst.tags is not None

    preserved = {k: dst.tags[k] for k in PROTECTED_MP4_KEYS if k in dst.tags}
    preserved["\xa9too"] = [encoded_by]

    if ext == ".flac":
        fl = FLAC(src_path)
        for flac_keys, mp4_key in FLAC_TEXT_TAG_MAP:
            for key in flac_keys:
                cleaned = _cleaned_strs(fl.get(key))
                if cleaned:
                    if mp4_key in JOINED_ARTIST_MP4_KEYS:
                        dst.tags[mp4_key] = [format_apple_music_artists(cleaned)]
                    else:
                        dst.tags[mp4_key] = cleaned
                    break

        t_num, t_tot = _read_flac_pair(fl, "tracknumber", ("tracktotal", "totaltracks"))
        if t_num > 0 or t_tot > 0:
            dst.tags["trkn"] = [(t_num, t_tot)]

        d_num, d_tot = _read_flac_pair(fl, "discnumber", ("disctotal", "totaldiscs"))
        if d_num > 0 or d_tot > 0:
            dst.tags["disk"] = [(d_num, d_tot)]

        m_num, m_tot = _read_flac_pair(fl, "movement", ("movementtotal",))
        if m_num == 0:
            m_num, _ = _read_flac_pair(fl, "movementnumber", ())
        if m_num > 0:
            dst.tags["\xa9mvi"] = [m_num]
        if m_tot > 0:
            dst.tags["\xa9mvc"] = [m_tot]

        cpil_vals = _cleaned_strs(fl.get("compilation"))
        if cpil_vals:
            raw_cpil = cpil_vals[0].lower()
            if raw_cpil in {"1", "true", "yes"}:
                dst.tags["cpil"] = True
            elif raw_cpil in {"0", "false", "no"}:
                dst.tags["cpil"] = False

        for bpm_key in ("bpm", "tempo"):
            bpm_vals = _cleaned_strs(fl.get(bpm_key))
            if bpm_vals:
                try:
                    bpm_int = int(round(float(bpm_vals[0])))
                except ValueError:
                    bpm_int = 0
                if bpm_int > 0:
                    dst.tags["tmpo"] = [bpm_int]
                    break

        if fl.pictures:
            covers: list[MP4Cover] = []
            for pic in sorted(fl.pictures, key=lambda p: 0 if p.type == 3 else 1):
                mime = (pic.mime or "").lower()
                if mime in {"image/jpeg", "image/jpg"}:
                    covers.append(MP4Cover(pic.data, imageformat=MP4Cover.FORMAT_JPEG))
                elif mime == "image/png":
                    covers.append(MP4Cover(pic.data, imageformat=MP4Cover.FORMAT_PNG))
            if covers:
                dst.tags["covr"] = covers

    elif ext == ".m4a":
        src = MP4(src_path)
        if src.tags:
            for key, val in src.tags.items():
                if key in PROTECTED_MP4_KEYS:
                    continue
                if key in JOINED_ARTIST_MP4_KEYS:
                    cleaned = _cleaned_strs(val)
                    if cleaned:
                        dst.tags[key] = [format_apple_music_artists(cleaned)]
                else:
                    dst.tags[key] = val

    elif ext in {".wav", ".aiff", ".aif"}:
        id3_tags: ID3 | None = None
        try:
            container = AIFF(src_path) if ext in {".aiff", ".aif"} else WAVE(src_path)
            if isinstance(container.tags, ID3) and len(container.tags) > 0:
                id3_tags = container.tags
        except Exception:
            id3_tags = None

        if id3_tags is not None:
            for frame_id, mp4_key in (
                ("TIT2", "\xa9nam"),
                ("TALB", "\xa9alb"),
                ("TCOM", "\xa9wrt"),
                ("TCON", "\xa9gen"),
                ("TCOP", "cprt"),
                ("TIT1", "\xa9grp"),
            ):
                vals = _id3_text_values(id3_tags, frame_id)
                if vals:
                    dst.tags[mp4_key] = vals

            for frame_id, mp4_key in (("TPE1", "\xa9ART"), ("TPE2", "aART")):
                vals = _id3_text_values(id3_tags, frame_id)
                if vals:
                    dst.tags[mp4_key] = [format_apple_music_artists(vals)]

            for date_frame in ("TDRC", "TYER"):
                vals = _id3_text_values(id3_tags, date_frame)
                if vals:
                    dst.tags["\xa9day"] = [vals[0]]
                    break

            comm_frames = id3_tags.getall("COMM")
            primary_comm = next((f for f in comm_frames if f.desc == ""), None)
            if primary_comm and primary_comm.text:
                cmt = str(primary_comm.text[0]).strip()
                if cmt:
                    dst.tags["\xa9cmt"] = [cmt]

            uslt_frames = id3_tags.getall("USLT")
            if uslt_frames and getattr(uslt_frames[0], "text", ""):
                lyr = str(uslt_frames[0].text).strip()
                if lyr:
                    dst.tags["\xa9lyr"] = [lyr]

            trck_vals = _id3_text_values(id3_tags, "TRCK")
            if trck_vals:
                t_num, t_tot = _parse_int_part(trck_vals[0], 0), _parse_int_part(trck_vals[0], 1)
                if t_num > 0 or t_tot > 0:
                    dst.tags["trkn"] = [(t_num, t_tot)]

            tpos_vals = _id3_text_values(id3_tags, "TPOS")
            if tpos_vals:
                d_num, d_tot = _parse_int_part(tpos_vals[0], 0), _parse_int_part(tpos_vals[0], 1)
                if d_num > 0 or d_tot > 0:
                    dst.tags["disk"] = [(d_num, d_tot)]

            tcmp_vals = _id3_text_values(id3_tags, "TCMP")
            if tcmp_vals:
                raw_cpil = tcmp_vals[0].lower()
                if raw_cpil in {"1", "true", "yes"}:
                    dst.tags["cpil"] = True
                elif raw_cpil in {"0", "false", "no"}:
                    dst.tags["cpil"] = False

            tbpm_vals = _id3_text_values(id3_tags, "TBPM")
            if tbpm_vals:
                try:
                    bpm_int = int(round(float(tbpm_vals[0])))
                except ValueError:
                    bpm_int = 0
                if bpm_int > 0:
                    dst.tags["tmpo"] = [bpm_int]

            apic_frames = id3_tags.getall("APIC")
            if apic_frames:
                covers = []
                for pic in sorted(apic_frames, key=lambda p: 0 if p.type == 3 else 1):
                    mime = (pic.mime or "").lower()
                    if mime in {"image/jpeg", "image/jpg"}:
                        covers.append(MP4Cover(pic.data, imageformat=MP4Cover.FORMAT_JPEG))
                    elif mime == "image/png":
                        covers.append(MP4Cover(pic.data, imageformat=MP4Cover.FORMAT_PNG))
                if covers:
                    dst.tags["covr"] = covers
        else:
            raw_tags = {
                str(k).lower(): str(v).strip()
                for k, v in probe.get("format", {}).get("tags", {}).items()
                if str(v).strip()
            }
            for keys, mp4_key in (
                (("title",), "\xa9nam"),
                (("artist",), "\xa9ART"),
                (("album_artist", "albumartist"), "aART"),
                (("album",), "\xa9alb"),
                (("composer",), "\xa9wrt"),
                (("genre",), "\xa9gen"),
                (("date", "year"), "\xa9day"),
                (("comment",), "\xa9cmt"),
                (("copyright",), "cprt"),
            ):
                for key in keys:
                    if key in raw_tags:
                        dst.tags[mp4_key] = [raw_tags[key]]
                        break
            if "track" in raw_tags:
                t_num, t_tot = _parse_int_part(raw_tags["track"], 0), _parse_int_part(raw_tags["track"], 1)
                if t_num > 0 or t_tot > 0:
                    dst.tags["trkn"] = [(t_num, t_tot)]
            if "disc" in raw_tags:
                d_num, d_tot = _parse_int_part(raw_tags["disc"], 0), _parse_int_part(raw_tags["disc"], 1)
                if d_num > 0 or d_tot > 0:
                    dst.tags["disk"] = [(d_num, d_tot)]

    for key, val in preserved.items():
        dst.tags[key] = val

    dst.save()


def discover_files(paths: list[str], recursive: bool) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            print(f"Error: path does not exist: {p}", file=sys.stderr)
            sys.exit(1)
        if p.is_file():
            if p.suffix.lower() in SUPPORTED_EXTS:
                files.append(p)
        elif p.is_dir():
            iterator = p.rglob("*") if recursive else p.iterdir()
            for child in sorted(iterator):
                if not child.is_file():
                    continue
                if any(part.startswith(".") for part in child.relative_to(p).parts):
                    continue
                if child.suffix.lower() in SUPPORTED_EXTS:
                    files.append(child)
    return files


def process_folder(
    dir_path: Path,
    files: list[Path],
    vbrq: int,
    target_dbtp: float,
    dry_run: bool,
) -> tuple[int, int]:
    """Normalize headroom per folder (via temp 32-bit float CAF) and encode directly to AAC."""
    eligible: list[tuple[Path, dict, dict, float]] = []
    skipped = 0

    for path in files:
        probe = probe_file(path)
        audio_stream = get_audio_stream(probe)
        if not audio_stream:
            print(f"[SKIP] {path} (no audio stream)")
            skipped += 1
            continue

        ext = path.suffix.lower()
        codec = audio_stream.get("codec_name", "")
        if ext == ".m4a" and codec != "alac":
            print(f"[SKIP] {path} (m4a codec is '{codec}', not alac)")
            skipped += 1
            continue

        dest_m4a = path.with_suffix(".m4a")
        if dest_m4a != path and dest_m4a.exists():
            print(f"[SKIP] {path} (destination already exists: {dest_m4a.name})")
            skipped += 1
            continue

        true_peak = measure_true_peak(path)
        eligible.append((path, probe, audio_stream, true_peak))

    if not eligible:
        return 0, skipped

    max_true_peak = max(item[3] for item in eligible)
    gain_db = target_dbtp - max_true_peak
    applied_gain_db = round(gain_db, 4) if gain_db < 0.0 else 0.0

    if applied_gain_db < 0.0:
        print(
            f"[DIR]  {dir_path} ({len(eligible)} file(s), max True Peak: "
            f"{max_true_peak:+.2f} dBTP -> uniform {applied_gain_db:+.4f} dB via 32-bit float CAF -> AAC vbrq={vbrq})"
        )
    else:
        print(
            f"[DIR]  {dir_path} ({len(eligible)} file(s), max True Peak: "
            f"{max_true_peak:+.2f} dBTP <= {target_dbtp:+.2f} dBTP -> direct AAC vbrq={vbrq})"
        )

    base_afconvert = [
        "afconvert",
        "-d", "aac",
        "-f", "m4af",
        "-s", "3",
        "-ue", "vbrq", str(vbrq),
        "-q", "127",
        "-r", "127",
        "--src-complexity", "bats",
        "--soundcheck-generate",
    ]
    encoded_by = " ".join(base_afconvert)

    if dry_run:
        for path, _probe, _audio_stream, true_peak in eligible:
            dest_m4a = path.with_suffix(".m4a")
            gain_note = f"gain={applied_gain_db:+.4f} dB" if applied_gain_db < 0.0 else "no attenuation"
            print(f"  [PROC] {path.name} -> {dest_m4a.name} (peak={true_peak:+.2f} dBTP, {gain_note})")
        return len(eligible), skipped

    converted = 0
    with tempfile.TemporaryDirectory(dir=dir_path, prefix=".aac_tmp_") as tmp_dir:
        tmp_root = Path(tmp_dir)

        try:
            for attempt in range(MAX_AAC_CLIP_RETRIES + 1):
                attempt_dir = tmp_root / f"attempt_{attempt}"
                attempt_dir.mkdir()

                staged: list[tuple[Path, dict, Path, Path, str]] = []
                clipped_tracks: list[tuple[Path, float | None, str]] = []

                for path, probe, audio_stream, true_peak in eligible:
                    dest_m4a = path.with_suffix(".m4a")
                    tmp_m4a = attempt_dir / dest_m4a.name
                    gain_note = (
                        f"gain={applied_gain_db:+.4f} dB"
                        if applied_gain_db < 0.0
                        else "no attenuation"
                    )
                    retry_tag = f", retry {attempt}" if attempt > 0 else ""
                    print(
                        f"  [PROC] {path.name} -> {dest_m4a.name} "
                        f"(peak={true_peak:+.2f} dBTP, {gain_note}{retry_tag})"
                    )

                    encode_input = path
                    tmp_caf: Path | None = None
                    verify_note = "direct"

                    if applied_gain_db < 0.0:
                        tmp_caf = attempt_dir / f"{path.stem}.caf"
                        vol_filter = f"volume={applied_gain_db:.4f}dB:precision=double"
                        ff_res = subprocess.run(
                            [
                                "ffmpeg",
                                "-y", "-v", "error",
                                "-i", str(path),
                                "-map", "0:a:0",
                                "-af", vol_filter,
                                "-c:a", CAF_CODEC,
                                str(tmp_caf),
                            ],
                            capture_output=True,
                            text=True,
        encoding="utf-8",
        errors="replace",
                        )
                        if ff_res.returncode != 0 or not tmp_caf.exists():
                            raise RuntimeError(f"ffmpeg CAF failed on {path}: {ff_res.stderr.strip()}")

                        caf_passed, caf_clip_out, caf_max_clip_db = check_afclip(tmp_caf)
                        if not caf_passed:
                            print(f"  [CLIP] {tmp_caf.name} clipped after attenuation ({caf_clip_out})")
                            tmp_caf.unlink(missing_ok=True)
                            clipped_tracks.append((path, caf_max_clip_db, caf_clip_out))
                            continue

                        null_ok, null_info = verify_null_test(path, tmp_caf, applied_gain_db, audio_stream)
                        if not null_ok:
                            raise RuntimeError(f"null-test failed on {path}: {null_info}")

                        encode_input = tmp_caf
                        verify_note = f"CAF afclip clean; {null_info}"

                    af_res = subprocess.run(
                        [*base_afconvert, str(encode_input), str(tmp_m4a)],
                        capture_output=True,
                        text=True,
        encoding="utf-8",
        errors="replace",
                    )
                    if tmp_caf is not None:
                        tmp_caf.unlink(missing_ok=True)

                    if af_res.returncode != 0 or not tmp_m4a.exists() or tmp_m4a.stat().st_size == 0:
                        err = af_res.stderr.strip() or f"afconvert exited with {af_res.returncode}"
                        raise RuntimeError(f"afconvert failed on {path}: {err}")

                    aac_passed, aac_clip_summary, aac_max_clip_db = check_afclip(tmp_m4a)
                    if not aac_passed:
                        print(f"  [CLIP] {dest_m4a.name} clipped after AAC encode ({aac_clip_summary})")
                        clipped_tracks.append((path, aac_max_clip_db, aac_clip_summary))
                    else:
                        staged.append(
                            (path, probe, dest_m4a, tmp_m4a, f"{verify_note}; AAC afclip clean")
                        )

                if not clipped_tracks:
                    for path, probe, dest_m4a, tmp_m4a, verify_note in staged:
                        copy_source_tags_to_m4a(path, tmp_m4a, probe, encoded_by=encoded_by)
                        if dest_m4a == path:
                            os.replace(tmp_m4a, dest_m4a)
                            print(f"  [DONE] {dest_m4a.name} ({verify_note}; replaced ALAC in-place)")
                        else:
                            tmp_m4a.replace(dest_m4a)
                            trash_file(path)
                            print(f"  [DONE] {dest_m4a.name} ({verify_note}; trashed {path.name})")
                        converted += 1
                    break

                shutil.rmtree(attempt_dir, ignore_errors=True)
                if attempt == MAX_AAC_CLIP_RETRIES:
                    details = "; ".join(f"{p.name} ({s})" for p, _, s in clipped_tracks)
                    raise RuntimeError(
                        f"AAC output still clipped after {MAX_AAC_CLIP_RETRIES} retries "
                        f"(final gain={applied_gain_db:+.4f} dB): {details}"
                    )

                worst_clip_db = max(
                    (db for _, db, _ in clipped_tracks if db is not None),
                    default=0.0,
                )
                extra_cut = round(max(worst_clip_db + AAC_CLIP_MARGIN_DB, AAC_CLIP_MARGIN_DB), 4)
                applied_gain_db = round(applied_gain_db - extra_cut, 4)
                print(
                    f"[RETRY] {dir_path} ({len(clipped_tracks)} file(s) clipped after AAC, "
                    f"max +{worst_clip_db:.2f} dB -> re-encoding folder from originals with "
                    f"{applied_gain_db:+.4f} dB [retry {attempt + 1}/{MAX_AAC_CLIP_RETRIES}])"
                )

        except Exception as exc:
            print(f"[FAIL] {dir_path}: {exc}", file=sys.stderr)
            sys.exit(1)

    return converted, skipped


def main() -> int:
    for tool in ("ffmpeg", "ffprobe", "afclip", "afconvert"):
        if not shutil.which(tool):
            print(f"Error: required tool '{tool}' not found in PATH.", file=sys.stderr)
            return 1

    parser = argparse.ArgumentParser(
        description=(
            "Uniformly normalize True Peak headroom per folder (via temp 32-bit float CAF) "
            "and convert lossless audio (.flac/.wav/.aiff/.aif/ALAC .m4a) directly to AAC .m4a."
        )
    )
    parser.add_argument(
        "paths",
        nargs="*",
        default=["."],
        help="Files or directories to process (default: current directory).",
    )
    parser.add_argument(
        "--vbrq",
        type=int,
        default=109,
        help="AAC True VBR quality 0-127 (default: 109).",
    )
    parser.add_argument(
        "--target",
        type=float,
        default=-1.0,
        help="Target True Peak ceiling in dBTP (default: -1.0).",
    )
    parser.add_argument(
        "--no-recursive",
        action="store_true",
        help="Do not recurse into subdirectories.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Measure peaks and preview actions without modifying files.",
    )
    args = parser.parse_args()

    files = discover_files(args.paths, recursive=not args.no_recursive)
    if not files:
        print("No matching lossless files found.")
        return 0

    files_by_dir: dict[Path, list[Path]] = {}
    for f in files:
        files_by_dir.setdefault(f.parent, []).append(f)

    total_converted = 0
    total_skipped = 0
    for dir_path, dir_files in files_by_dir.items():
        conv, skip = process_folder(
            dir_path,
            dir_files,
            vbrq=args.vbrq,
            target_dbtp=args.target,
            dry_run=args.dry_run,
        )
        total_converted += conv
        total_skipped += skip

    print("=" * 60)
    print(f"Done. Converted: {total_converted} | Skipped: {total_skipped}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
