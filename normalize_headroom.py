#!/usr/bin/env python3
"""
Normalize WAV, AIFF/AIF, FLAC, and ALAC (.m4a) files to a target True Peak ceiling (default -1.0 dBTP)
using ffmpeg's ebur128 filter, preserving format, bit depth, tags, and cover art.
Verifies each output with macOS afclip before trashing the original and replacing it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SUPPORTED_EXTS = {".wav", ".aiff", ".aif", ".flac", ".m4a"}
TMP_MARKER = ".headroom_tmp"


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


def has_video_stream(probe: dict) -> bool:
    return any(s.get("codec_type") == "video" for s in probe.get("streams", []))


def measure_true_peak(path: Path) -> float:
    """Measure True Peak (dBTP) using ffmpeg's ebur128 filter."""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-nostats",
            "-i",
            str(path),
            "-filter_complex",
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


def build_ffmpeg_cmd(src: Path, dst: Path, gain_db: float, probe: dict, audio_stream: dict) -> list[str]:
    """Build ffmpeg command that preserves format, bit depth, tags, and cover art."""
    ext = src.suffix.lower()
    codec = audio_stream.get("codec_name", "")
    sample_fmt = audio_stream.get("sample_fmt", "")
    bits_raw = str(audio_stream.get("bits_per_raw_sample", "") or "")
    has_pic = has_video_stream(probe)

    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src)]
    vol_filter = f"volume={gain_db:.4f}dB:precision=double"

    if ext == ".wav":
        cmd += ["-map", "0:a:0", "-map_metadata", "0"]
        cmd += ["-af", vol_filter]
        cmd += ["-c:a", codec or "pcm_s24le"]
    elif ext in (".aiff", ".aif"):
        cmd += ["-map", "0", "-map_metadata", "0"]
        cmd += ["-af", vol_filter]
        cmd += ["-c:a", codec or "pcm_s24be"]
        if has_pic:
            cmd += ["-c:v", "copy"]
        cmd += ["-write_id3v2", "1"]
    elif ext == ".flac":
        cmd += ["-map", "0", "-map_metadata", "0"]
        cmd += ["-af", vol_filter]
        cmd += ["-c:a", "flac"]
        if sample_fmt == "s16" or bits_raw == "16":
            cmd += ["-sample_fmt", "s16"]
        elif sample_fmt:
            cmd += ["-sample_fmt", "s32"]
        if has_pic:
            cmd += ["-c:v", "copy"]
    elif ext == ".m4a":
        cmd += ["-map", "0", "-map_metadata", "0"]
        cmd += ["-af", vol_filter]
        cmd += ["-c:a", "alac"]
        if sample_fmt == "s16p" or bits_raw == "16":
            cmd += ["-sample_fmt", "s16p"]
        else:
            cmd += ["-sample_fmt", "s32p"]
        if has_pic:
            cmd += ["-c:v", "copy"]
        cmd += ["-movflags", "+faststart"]
    else:
        raise ValueError(f"Unsupported extension: {ext}")

    cmd.append(str(dst))
    return cmd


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


def is_16bit_stream(audio_stream: dict) -> bool:
    codec = audio_stream.get("codec_name", "")
    sample_fmt = audio_stream.get("sample_fmt", "")
    bits_raw = str(audio_stream.get("bits_per_raw_sample", "") or "")
    return (
        sample_fmt in ("s16", "s16p")
        or bits_raw == "16"
        or codec in ("pcm_s16le", "pcm_s16be")
    )


def verify_null_test(
    src: Path,
    dst: Path,
    applied_gain_db: float,
    src_audio: dict,
) -> tuple[bool, str]:
    """
    Verify output matches source in codec, sample rate, channel count, sample count,
    and cancels down to quantization noise in a gain-compensated null test.
    """
    dst_probe = probe_file(dst)
    dst_audio = get_audio_stream(dst_probe)
    if not dst_audio:
        return False, "output has no audio stream"

    for field in ("codec_name", "sample_rate", "channels"):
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
            "-i",
            str(src),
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
    if is_16bit_stream(src_audio):
        max_peak_db = min(-80.0 + atten, -55.0)
        max_rms_db = min(-85.0 + atten, -60.0)
    else:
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


def process_file(path: Path, target_dbtp: float, dry_run: bool) -> None:
    probe = probe_file(path)
    audio_stream = get_audio_stream(probe)
    if not audio_stream:
        print(f"[SKIP] {path} (no audio stream)")
        return

    ext = path.suffix.lower()
    codec = audio_stream.get("codec_name", "")

    if ext == ".m4a" and codec != "alac":
        print(f"[SKIP] {path} (m4a codec is '{codec}', not alac)")
        return

    true_peak = measure_true_peak(path)
    gain_db = target_dbtp - true_peak

    if gain_db >= 0.0:
        print(f"[OK]   {path} (True Peak: {true_peak:+.2f} dBTP <= {target_dbtp:+.2f} dBTP, no change needed)")
        return

    applied_gain_db = round(gain_db, 4)
    print(f"[PROC] {path} (codec={codec}, True Peak={true_peak:+.2f} dBTP -> applying {applied_gain_db:+.4f} dB)")

    if dry_run:
        return

    tmp_out = path.with_name(f"{path.stem}{TMP_MARKER}{path.suffix}")
    cmd = build_ffmpeg_cmd(path, tmp_out, applied_gain_db, probe, audio_stream)

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg failed ({proc.returncode}): {proc.stderr.strip()}")

        passed, clip_out = check_afclip(tmp_out)
        if not passed:
            raise RuntimeError(f"afclip check failed on {tmp_out}:\n{clip_out}")

        null_ok, null_info = verify_null_test(path, tmp_out, applied_gain_db, audio_stream)
        if not null_ok:
            raise RuntimeError(f"null-test verification failed on {tmp_out}: {null_info}")

        trash_file(path)
        shutil.move(str(tmp_out), str(path))
        print(f"[DONE] {path} (afclip clean; {null_info}; original moved to Trash)")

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
        description="Attenuate WAV, AIFF/AIF, FLAC, and ALAC (.m4a) files to a target True Peak (default -1.0 dBTP) and verify with afclip."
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

    for f in files:
        process_file(f, target_dbtp=args.target, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
