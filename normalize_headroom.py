#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "mutagen>=1.47.0",
# ]
# ///
"""
Normalize WAV, AIFF/AIF, FLAC, and ALAC (.m4a) files to a target True Peak ceiling
(default -1.0 dBTP) using ffmpeg's ebur128 filter, always outputting 32-bit float
WAV (`pcm_f32le`) with all tags and cover art preserved as an ID3v2 chunk via mutagen.
Verifies each output with macOS afclip and a gain-compensated null test before
trashing the original and moving the WAV into place.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from mutagen.aiff import AIFF
from mutagen.flac import FLAC
from mutagen.id3 import (
    APIC,
    COMM,
    ID3,
    TALB,
    TBPM,
    TCMP,
    TCOM,
    TCON,
    TCOP,
    TDRC,
    TIT1,
    TIT2,
    TPE1,
    TPE2,
    TPOS,
    TRCK,
    USLT,
)
from mutagen.mp4 import MP4, MP4Cover
from mutagen.wave import WAVE

SUPPORTED_EXTS = {".wav", ".aiff", ".aif", ".flac", ".m4a"}
TMP_MARKER = ".headroom_tmp"
OUTPUT_CODEC = "pcm_f32le"


def trash_file(path: Path) -> None:
    """Move a file to macOS Trash using /usr/bin/trash (with Finder AppleScript fallback)."""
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
    """Return ffprobe JSON metadata for a media file."""
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        capture_output=True,
        text=True,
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
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-af",
            "ebur128=peak=true",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    match = re.search(
        r"True peak:\s*\n\s*Peak:\s*([+-]?\d+(?:\.\d+)?)\s*dBFS",
        proc.stderr,
    )
    if not match:
        raise RuntimeError(f"Could not parse True Peak from ffmpeg output for {path}")
    return float(match.group(1))


def build_ffmpeg_cmd(src: Path, dst: Path, gain_db: float) -> list[str]:
    """Build ffmpeg command that attenuates in double precision and writes 32-bit float WAV."""
    vol_filter = f"volume={gain_db:.4f}dB:precision=double"
    return [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(src),
        "-map",
        "0:a:0",
        "-map_metadata",
        "0",
        "-af",
        vol_filter,
        "-c:a",
        OUTPUT_CODEC,
        str(dst),
    ]


def _cleaned_strs(values: object) -> list[str]:
    if not values:
        return []
    if isinstance(values, (list, tuple)):
        return [str(v).strip() for v in values if str(v).strip()]
    text = str(values).strip()
    return [text] if text else []


def _format_pair(num: int, total: int) -> str:
    if num > 0 and total > 0:
        return f"{num}/{total}"
    if num > 0:
        return str(num)
    return ""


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


def copy_tags_to_wav(src_path: Path, wav_path: Path, probe: dict) -> None:
    """Copy metadata tags and cover art from src_path into wav_path as an ID3v2 chunk."""
    ext = src_path.suffix.lower()
    wav = WAVE(wav_path)
    if wav.tags is None:
        wav.add_tags()
    assert wav.tags is not None

    if ext in (".aiff", ".aif", ".wav"):
        src_id3: ID3 | None = None
        try:
            container = AIFF(src_path) if ext in (".aiff", ".aif") else WAVE(src_path)
            if isinstance(container.tags, ID3) and len(container.tags) > 0:
                src_id3 = container.tags
        except Exception:
            src_id3 = None

        if src_id3 is not None:
            for frame in src_id3.values():
                wav.tags.add(frame)
            wav.save()
            return

        # Fallback: WAV without ID3 chunk -> map ffprobe RIFF INFO tags
        raw_tags = {
            str(k).lower(): str(v).strip()
            for k, v in probe.get("format", {}).get("tags", {}).items()
            if str(v).strip()
        }
        riff_map = (
            (("title",), TIT2),
            (("artist",), TPE1),
            (("album_artist", "albumartist"), TPE2),
            (("album",), TALB),
            (("composer",), TCOM),
            (("genre",), TCON),
            (("date", "year"), TDRC),
            (("copyright",), TCOP),
        )
        for keys, frame_cls in riff_map:
            for key in keys:
                if key in raw_tags:
                    wav.tags.add(frame_cls(encoding=3, text=[raw_tags[key]]))
                    break
        if "comment" in raw_tags:
            wav.tags.add(COMM(encoding=3, lang="eng", desc="", text=[raw_tags["comment"]]))
        if "track" in raw_tags:
            wav.tags.add(TRCK(encoding=3, text=[raw_tags["track"]]))
        if "disc" in raw_tags:
            wav.tags.add(TPOS(encoding=3, text=[raw_tags["disc"]]))
        wav.save()
        return

    if ext == ".flac":
        fl = FLAC(src_path)
        flac_text_map = (
            (("title",), TIT2),
            (("artist",), TPE1),
            (("albumartist", "album artist"), TPE2),
            (("album",), TALB),
            (("composer",), TCOM),
            (("genre",), TCON),
            (("date", "year"), TDRC),
            (("copyright",), TCOP),
            (("grouping", "contentgroup"), TIT1),
        )
        for keys, frame_cls in flac_text_map:
            for key in keys:
                vals = _cleaned_strs(fl.get(key))
                if vals:
                    wav.tags.add(frame_cls(encoding=3, text=vals))
                    break

        for key in ("comment", "description"):
            vals = _cleaned_strs(fl.get(key))
            if vals:
                wav.tags.add(COMM(encoding=3, lang="eng", desc="", text=[vals[0]]))
                break

        for key in ("lyrics", "unsyncedlyrics"):
            vals = _cleaned_strs(fl.get(key))
            if vals:
                wav.tags.add(USLT(encoding=3, lang="eng", desc="", text=vals[0]))
                break

        trck_raw = _cleaned_strs(fl.get("tracknumber"))
        t_num = _parse_int_part(trck_raw[0], 0) if trck_raw else 0
        t_tot = _parse_int_part(trck_raw[0], 1) if trck_raw else 0
        if t_tot == 0:
            for k in ("tracktotal", "totaltracks"):
                vals = _cleaned_strs(fl.get(k))
                if vals:
                    t_tot = _parse_int_part(vals[0], 0)
                    if t_tot > 0:
                        break
        trck_str = _format_pair(t_num, t_tot)
        if trck_str:
            wav.tags.add(TRCK(encoding=3, text=[trck_str]))

        disc_raw = _cleaned_strs(fl.get("discnumber"))
        d_num = _parse_int_part(disc_raw[0], 0) if disc_raw else 0
        d_tot = _parse_int_part(disc_raw[0], 1) if disc_raw else 0
        if d_tot == 0:
            for k in ("disctotal", "totaldiscs"):
                vals = _cleaned_strs(fl.get(k))
                if vals:
                    d_tot = _parse_int_part(vals[0], 0)
                    if d_tot > 0:
                        break
        disc_str = _format_pair(d_num, d_tot)
        if disc_str:
            wav.tags.add(TPOS(encoding=3, text=[disc_str]))

        cpil_vals = _cleaned_strs(fl.get("compilation"))
        if cpil_vals:
            raw_cpil = cpil_vals[0].lower()
            if raw_cpil in {"1", "true", "yes"}:
                wav.tags.add(TCMP(encoding=3, text=["1"]))
            elif raw_cpil in {"0", "false", "no"}:
                wav.tags.add(TCMP(encoding=3, text=["0"]))

        for key in ("bpm", "tempo"):
            vals = _cleaned_strs(fl.get(key))
            if vals:
                wav.tags.add(TBPM(encoding=3, text=[vals[0]]))
                break

        for pic in fl.pictures:
            wav.tags.add(
                APIC(
                    encoding=3,
                    mime=pic.mime,
                    type=pic.type,
                    desc=pic.desc or "",
                    data=pic.data,
                )
            )

        wav.save()
        return

    if ext == ".m4a":
        mp4 = MP4(src_path)
        tags = mp4.tags or {}
        mp4_text_map = (
            ("\xa9nam", TIT2),
            ("\xa9ART", TPE1),
            ("aART", TPE2),
            ("\xa9alb", TALB),
            ("\xa9wrt", TCOM),
            ("\xa9gen", TCON),
            ("\xa9day", TDRC),
            ("cprt", TCOP),
            ("\xa9grp", TIT1),
        )
        for key, frame_cls in mp4_text_map:
            vals = _cleaned_strs(tags.get(key))
            if vals:
                wav.tags.add(frame_cls(encoding=3, text=vals))

        cmt_vals = _cleaned_strs(tags.get("\xa9cmt"))
        if cmt_vals:
            wav.tags.add(COMM(encoding=3, lang="eng", desc="", text=[cmt_vals[0]]))

        lyr_vals = _cleaned_strs(tags.get("\xa9lyr"))
        if lyr_vals:
            wav.tags.add(USLT(encoding=3, lang="eng", desc="", text=lyr_vals[0]))

        trkn = tags.get("trkn")
        if trkn and isinstance(trkn[0], tuple):
            trck_str = _format_pair(trkn[0][0], trkn[0][1])
            if trck_str:
                wav.tags.add(TRCK(encoding=3, text=[trck_str]))

        disk = tags.get("disk")
        if disk and isinstance(disk[0], tuple):
            disc_str = _format_pair(disk[0][0], disk[0][1])
            if disc_str:
                wav.tags.add(TPOS(encoding=3, text=[disc_str]))

        cpil = tags.get("cpil")
        if cpil is not None:
            is_cpil = bool(cpil[0]) if isinstance(cpil, (list, tuple)) and cpil else bool(cpil)
            wav.tags.add(TCMP(encoding=3, text=["1" if is_cpil else "0"]))

        tmpo = tags.get("tmpo")
        if tmpo:
            wav.tags.add(TBPM(encoding=3, text=[str(tmpo[0])]))

        covr = tags.get("covr")
        if covr:
            for idx, pic in enumerate(covr):
                mime = "image/png" if getattr(pic, "imageformat", None) == MP4Cover.FORMAT_PNG else "image/jpeg"
                wav.tags.add(
                    APIC(
                        encoding=3,
                        mime=mime,
                        type=3 if idx == 0 else 0,
                        desc="",
                        data=bytes(pic),
                    )
                )

        wav.save()


def check_afclip(path: Path) -> tuple[bool, str]:
    """Run afclip -x on path. Returns (passed, output_text)."""
    proc = subprocess.run(
        ["afclip", "-x", str(path)],
        capture_output=True,
        text=True,
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    passed = (
        proc.returncode == 0
        and "-- no samples clipped --" in combined
        and "CLIPPED SAMPLES:" not in combined
    )
    return passed, combined.strip()


def _parse_astats_db(text: str, label: str) -> float:
    m = re.search(rf"{re.escape(label)}:\s*(-inf|[+-]?\d+(?:\.\d+)?)", text)
    if not m:
        raise RuntimeError(f"Could not parse '{label}' from ffmpeg astats output")
    val = m.group(1)
    return float("-inf") if val == "-inf" else float(val)


def verify_null_test(
    src: Path,
    dst: Path,
    applied_gain_db: float,
    src_audio: dict,
) -> tuple[bool, str]:
    """
    Verify 32-bit float WAV output matches source in sample rate, channel count,
    sample count, and cancels down to float32 precision in a gain-compensated null test.
    """
    dst_probe = probe_file(dst)
    dst_audio = get_audio_stream(dst_probe)
    if not dst_audio:
        return False, "output has no audio stream"

    if dst_audio.get("codec_name") != OUTPUT_CODEC:
        return False, f"unexpected output codec: {dst_audio.get('codec_name')} (expected {OUTPUT_CODEC})"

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
            "-i",
            str(src),
            "-vn",
            "-i",
            str(dst),
            "-filter_complex",
            filter_graph,
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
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


def discover_files(paths: list[str], recursive: bool) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            print(f"Error: path does not exist: {p}", file=sys.stderr)
            sys.exit(1)
        if p.is_file():
            if p.suffix.lower() in SUPPORTED_EXTS and TMP_MARKER not in p.name:
                files.append(p)
        elif p.is_dir():
            iterator = p.rglob("*") if recursive else p.iterdir()
            for child in sorted(iterator):
                if not child.is_file():
                    continue
                if any(part.startswith(".") for part in child.relative_to(p).parts):
                    continue
                if TMP_MARKER in child.name:
                    continue
                if child.suffix.lower() in SUPPORTED_EXTS:
                    files.append(child)
    return files


def process_folder(dir_path: Path, files: list[Path], target_dbtp: float, dry_run: bool) -> None:
    """Measure max True Peak across all eligible files in dir_path and apply one uniform gain."""
    eligible: list[tuple[Path, dict, dict, float]] = []

    for path in files:
        probe = probe_file(path)
        audio_stream = get_audio_stream(probe)
        if not audio_stream:
            print(f"[SKIP] {path} (no audio stream)")
            continue

        ext = path.suffix.lower()
        codec = audio_stream.get("codec_name", "")
        if ext == ".m4a" and codec != "alac":
            print(f"[SKIP] {path} (m4a codec is '{codec}', not alac)")
            continue

        dest_wav = path.with_suffix(".wav")
        if dest_wav != path and dest_wav.exists():
            print(f"[SKIP] {path} (destination already exists: {dest_wav.name})")
            continue

        true_peak = measure_true_peak(path)
        eligible.append((path, probe, audio_stream, true_peak))

    if not eligible:
        return

    max_true_peak = max(item[3] for item in eligible)
    gain_db = target_dbtp - max_true_peak

    if gain_db >= 0.0:
        print(
            f"[OK]   {dir_path} ({len(eligible)} file(s), max True Peak: "
            f"{max_true_peak:+.2f} dBTP <= {target_dbtp:+.2f} dBTP, no change needed)"
        )
        return

    applied_gain_db = round(gain_db, 4)
    print(
        f"[DIR]  {dir_path} ({len(eligible)} file(s), max True Peak: "
        f"{max_true_peak:+.2f} dBTP -> applying uniform {applied_gain_db:+.4f} dB)"
    )

    for path, probe, audio_stream, true_peak in eligible:
        codec = audio_stream.get("codec_name", "")
        dest_wav = path.with_suffix(".wav")
        print(
            f"  [PROC] {path.name} -> {dest_wav.name} "
            f"(codec={codec} -> {OUTPUT_CODEC}, track peak={true_peak:+.2f} dBTP, gain={applied_gain_db:+.4f} dB)"
        )
        if dry_run:
            continue

        tmp_out = path.with_name(f"{path.stem}{TMP_MARKER}.wav")
        cmd = build_ffmpeg_cmd(path, tmp_out, applied_gain_db)

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(f"ffmpeg failed ({proc.returncode}): {proc.stderr.strip()}")

            copy_tags_to_wav(path, tmp_out, probe)

            passed, clip_out = check_afclip(tmp_out)
            if not passed:
                raise RuntimeError(f"afclip check failed on {tmp_out}:\n{clip_out}")

            null_ok, null_info = verify_null_test(path, tmp_out, applied_gain_db, audio_stream)
            if not null_ok:
                raise RuntimeError(f"null-test verification failed on {tmp_out}: {null_info}")

            trash_file(path)
            shutil.move(str(tmp_out), str(dest_wav))
            print(f"  [DONE] {dest_wav.name} (afclip clean; {null_info}; original moved to Trash)")

        except Exception as exc:
            print(f"[FAIL] {path}: {exc}", file=sys.stderr)
            if tmp_out.exists():
                try:
                    trash_file(tmp_out)
                    print(f"[FAIL] Trashed failed output: {tmp_out}", file=sys.stderr)
                except Exception as trash_exc:
                    print(f"[FAIL] Also failed to trash {tmp_out}: {trash_exc}", file=sys.stderr)
            sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Attenuate WAV, AIFF/AIF, FLAC, and ALAC (.m4a) files per folder to a target True Peak "
            "(default -1.0 dBTP), outputting 32-bit float WAV with uniform folder gain and tags preserved."
        )
    )
    parser.add_argument(
        "paths",
        nargs="*",
        default=["."],
        help="Files or directories to process (default: current directory).",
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
        help="Measure and show actions without writing or trashing files.",
    )
    args = parser.parse_args()

    for tool in ("ffmpeg", "ffprobe", "afclip"):
        if not shutil.which(tool):
            print(f"Error: required tool '{tool}' not found in PATH.", file=sys.stderr)
            sys.exit(1)

    files = discover_files(args.paths, recursive=not args.no_recursive)
    if not files:
        print("No matching .wav, .aiff, .aif, .flac, or .m4a files found.")
        return

    files_by_dir: dict[Path, list[Path]] = {}
    for f in files:
        files_by_dir.setdefault(f.parent, []).append(f)

    for dir_path, dir_files in files_by_dir.items():
        process_folder(dir_path, dir_files, target_dbtp=args.target, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
