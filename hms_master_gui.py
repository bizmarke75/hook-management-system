"""
337 West Productions - Hook Management System (HMS) v3.19
Module: hms_master_gui.py
Architecture: PyWebView 337 West Web-DAW + Tkinter Fallback | SoundFile 24-bit Trimmer | Librosa Beat Tracker
Target: DaVinci Resolve Free 24fps FCP 7 XML (xmeml v5) Interchange
Standard: modular-python-builder
"""

import argparse
import fnmatch
import json
import logging
import math
import os
import re
import sys
import tempfile
import threading
import traceback
import urllib.parse
import uuid
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from xml.etree import ElementTree as ET

from hms_metadata import probe_media
from hms_manifest import ManifestStore, StudioPreferencesStore, write_text_atomic
from hms_safety import (
    LEGACY_MASTER_AUDIO_SUFFIX,
    MASTER_AUDIO_SUFFIX,
    OTIO_TIMELINE_SUFFIX,
    RollbackStore,
    SUBTITLE_SUFFIX,
    is_dry_run,
    set_dry_run,
    validate_slug,
)
from hms_v31_patcher import build_argument_parser, dispatch_cli

import librosa
import numpy as np
import soundfile as sf
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

logger = logging.getLogger(__name__)

MAX_ANALYSIS_FILE_MB = 512
DEFAULT_TARGET_BPM = 170.0
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
SUPPORTED_RENDER_EXTENSIONS = VIDEO_EXTENSIONS | IMAGE_EXTENSIONS
UNSUPPORTED_SOUNDFILE_EXTENSIONS = {".m4a", ".aac", ".mp4", ".wma"}


# ==============================================================================
# GLOBAL HELPERS
# ==============================================================================

def _resolve_output_dir(output_dir: str | Path | None = None) -> Path:
    return Path(output_dir).expanduser().resolve() if output_dir else (Path.cwd() / "output").resolve()


def _validate_bpm(bpm_value: float) -> float:
    bpm = float(bpm_value)
    if not 40.0 <= bpm <= 300.0:
        raise ValueError(f"Target BPM must be between 40 and 300 (got {bpm}).")
    return bpm


def _validate_duration(duration_value: float) -> float:
    duration = float(duration_value)
    if duration <= 0:
        raise ValueError("Duration must be positive.")
    if duration > 600:
        raise ValueError("Duration exceeds the maximum supported value (600s).")
    return duration


def _validate_optional_hook_start(hook_start_value: float | str | None) -> float | None:
    """Parse and validate an optional manual hook start timestamp in seconds.

    Returns None when omitted or blank (Auto RMS mode). Raises ValueError for
    non-numeric, non-finite, or negative timestamps.
    """
    if hook_start_value is None:
        return None
    if isinstance(hook_start_value, str):
        cleaned = hook_start_value.strip()
        if not cleaned:
            return None
        hook_start_value = cleaned
    try:
        start_s = float(hook_start_value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Hook start must be a non-negative number in seconds (got {hook_start_value!r}).") from exc
    if not math.isfinite(start_s) or start_s < 0.0:
        raise ValueError(f"Hook start must be a finite non-negative timestamp in seconds (got {start_s}).")
    return round(start_s, 3)


def _clamp_hook_start_to_native_frames(
    hook_start_s: float,
    window_duration: float,
    effective_duration: float,
    samplerate: int,
    total_frames: int,
) -> float:
    """Clamp a hook start timestamp so SoundFile trimming never reads past EOF."""
    max_start_s = math.floor(max(0.0, effective_duration - window_duration) * 1000) / 1000
    clamped = min(max(0.0, round(float(hook_start_s), 3)), max_start_s)
    native_trim_frames = int(window_duration * samplerate)
    while (
        clamped > 0.0
        and int(clamped * samplerate) + native_trim_frames > total_frames
    ):
        clamped = max(0.0, round(clamped - 0.001, 3))
    return clamped


def compute_auto_hook_start_from_rms(
    rms: np.ndarray,
    frames_per_sec: float,
    window_duration: float,
    effective_duration: float,
    samplerate: int,
    total_frames: int,
) -> float:
    """Compute the highest-energy RMS sliding-window hook start clamped to native frames."""
    if rms.size == 0 or frames_per_sec <= 0:
        return 0.0
    window_frames = max(1, min(len(rms), int(window_duration * frames_per_sec)))
    window_kernel = np.ones(window_frames)
    integrated_energy = np.convolve(rms, window_kernel, mode="valid")
    best_frame_idx = int(np.argmax(integrated_energy))
    raw_start_s = float(best_frame_idx / frames_per_sec)
    return _clamp_hook_start_to_native_frames(
        raw_start_s,
        window_duration,
        effective_duration,
        samplerate,
        total_frames,
    )


def _downsample_envelope(values: np.ndarray, num_bins: int) -> list[float]:
    """Downsample a 1D non-negative signal into normalized [0.0, 1.0] display bins."""
    bins = max(16, min(1024, int(num_bins)))
    if values.size == 0:
        return [0.0] * bins
    arr = np.abs(np.asarray(values, dtype=np.float32)).reshape(-1)
    edges = np.linspace(0, arr.size, bins + 1, dtype=int)
    pooled = np.zeros(bins, dtype=np.float32)
    for idx in range(bins):
        start_idx = int(edges[idx])
        end_idx = max(start_idx + 1, int(edges[idx + 1]))
        segment = arr[start_idx : min(end_idx, arr.size)]
        if segment.size > 0:
            pooled[idx] = float(np.max(segment))
    peak_max = float(np.max(pooled))
    if peak_max > 0.0:
        pooled = pooled / peak_max
    return [round(float(val), 3) for val in pooled]


def _validate_audio_analysis_size(audio_file: Path) -> None:
    if not audio_file.is_file():
        raise FileNotFoundError(f"Source audio file not found: {audio_file}")
    if audio_file.suffix.lower() in UNSUPPORTED_SOUNDFILE_EXTENSIONS:
        raise ValueError(
            f"Unsupported audio format '{audio_file.suffix}' for 24-bit SoundFile trimming. "
            "Convert the master audio to WAV, FLAC, MP3, or OGG first."
        )

    file_size_bytes = audio_file.stat().st_size
    if file_size_bytes <= 0:
        raise ValueError(f"Source audio file is empty (0 bytes): {audio_file}")
    file_size_mb = file_size_bytes / (1024 * 1024)
    if file_size_mb > MAX_ANALYSIS_FILE_MB:
        raise ValueError(
            f"Audio file is too large for in-memory analysis ({file_size_mb:.1f} MB > {MAX_ANALYSIS_FILE_MB} MB). "
            "Use a smaller source or a streaming analysis path in a future release."
        )


def _write_wav_atomic(
    target_wav: Path,
    audio_data: np.ndarray,
    samplerate: int,
    channels: int,
    subtype: str = "PCM_24",
) -> Path:
    """Atomically write a WAV file, fsync, verify PCM byte length, and replace."""
    target_wav.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target_wav.parent,
            prefix=f".{target_wav.stem}_",
            suffix=".tmp.wav",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
        sf.write(str(temp_path), audio_data, samplerate=samplerate, subtype=subtype)
        with open(temp_path, "r+b") as sync_handle:
            sync_handle.flush()
            os.fsync(sync_handle.fileno())
        bytes_per_sample = 3 if subtype == "PCM_24" else 2
        expected_pcm_bytes = len(audio_data) * max(1, channels) * bytes_per_sample
        actual_bytes = temp_path.stat().st_size
        if actual_bytes <= 44 or actual_bytes < expected_pcm_bytes:
            raise OSError(
                f"Trimmed WAV file size is invalid ({actual_bytes} bytes; expected at least "
                f"{expected_pcm_bytes} PCM bytes). Possible header corruption."
            )
        os.replace(temp_path, target_wav)
    except Exception:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise
    return target_wav


def estimate_bpm_from_samples(y: np.ndarray, sr: int) -> float:
    """Estimate tempo in BPM from already-loaded mono audio samples."""
    onset_envelope = librosa.onset.onset_strength(y=y, sr=sr, hop_length=512)
    if onset_envelope.size == 0 or float(np.max(onset_envelope)) <= 0:
        raise ValueError("No beat activity was detected in the selected audio.")
    tempos = librosa.feature.tempo(
        onset_envelope=onset_envelope,
        sr=sr,
        hop_length=512,
        aggregate=np.median,
        max_tempo=300.0,
    )
    tempo = float(np.asarray(tempos).reshape(-1)[0])
    return round(_validate_bpm(tempo), 2)


def estimate_audio_bpm(audio_path: str | Path) -> float:
    """Estimate tempo from the selected audio without using a previous track's BPM."""
    audio_file = Path(audio_path).expanduser().resolve()
    _validate_audio_analysis_size(audio_file)
    y, sr = librosa.load(str(audio_file), sr=22050, mono=True)
    return estimate_bpm_from_samples(y, sr)


def analyze_audio_waveform(
    audio_path: str | Path,
    window_duration: float = 40.0,
    num_bins: int = 240,
    include_bpm: bool = False,
    return_rms_state: bool = False,
) -> dict:
    """Analyze audio into display waveform/RMS bins and auto-detected hook bounds.

    Returns a JSON-serializable dictionary suitable for UI rendering (unless
    return_rms_state=True, which attaches an internal '_rms_state' tuple for
    instant hook-length recalculations without reloading audio).
    """
    audio_file = Path(audio_path).expanduser().resolve()
    _validate_audio_analysis_size(audio_file)
    window_duration = _validate_duration(window_duration)

    try:
        audio_info = sf.info(str(audio_file))
    except Exception as exc:
        raise ValueError(
            f"Master audio '{audio_file.name}' cannot be opened by SoundFile for 24-bit trimming: {exc}. "
            "Convert the file to WAV, FLAC, MP3, or OGG."
        ) from exc
    if audio_info.frames <= 0 or audio_info.samplerate <= 0:
        raise ValueError(f"Master audio '{audio_file.name}' contains no readable frames.")

    native_duration = audio_info.frames / audio_info.samplerate
    y, sr = librosa.load(str(audio_file), sr=22050, mono=True)
    total_duration = librosa.get_duration(y=y, sr=sr)
    effective_duration = min(total_duration, native_duration)

    hop_length = 512
    frame_length = 2048
    rms = librosa.feature.rms(y=y, frame_length=frame_length, hop_length=hop_length)[0]
    frames_per_sec = sr / hop_length

    window_exceeds_audio = effective_duration < window_duration
    preview_window = min(window_duration, effective_duration) if effective_duration > 0 else 0.0
    if window_exceeds_audio:
        auto_start_s = 0.0
        max_start_s = 0.0
    else:
        auto_start_s = compute_auto_hook_start_from_rms(
            rms,
            frames_per_sec,
            window_duration,
            effective_duration,
            audio_info.samplerate,
            audio_info.frames,
        )
        max_start_s = _clamp_hook_start_to_native_frames(
            max(0.0, effective_duration - window_duration),
            window_duration,
            effective_duration,
            audio_info.samplerate,
            audio_info.frames,
        )
    auto_end_s = round(min(effective_duration, auto_start_s + preview_window), 3)

    result = {
        "audio_path": str(audio_file),
        "duration": round(float(effective_duration), 3),
        "samplerate": int(audio_info.samplerate),
        "channels": int(audio_info.channels),
        "peaks": _downsample_envelope(y, num_bins),
        "rms": _downsample_envelope(rms, num_bins),
        "auto_hook_start_s": auto_start_s,
        "auto_hook_end_s": auto_end_s,
        "max_hook_start_s": max_start_s,
        "window_duration": round(float(window_duration), 3),
        "window_exceeds_audio": window_exceeds_audio,
    }

    if include_bpm:
        try:
            result["bpm"] = estimate_bpm_from_samples(y, sr)
            result["bpm_error"] = None
        except Exception as exc:
            result["bpm"] = DEFAULT_TARGET_BPM
            result["bpm_error"] = str(exc)

    if return_rms_state:
        result["_rms_state"] = {
            "rms": rms,
            "frames_per_sec": frames_per_sec,
            "effective_duration": effective_duration,
            "samplerate": int(audio_info.samplerate),
            "total_frames": int(audio_info.frames),
        }

    return result


def parse_file_patterns(value: str) -> list[str]:
    return [pattern.strip() for pattern in re.split(r"[,;\n]", value) if pattern.strip()]


def _parse_srt_timestamp(value: str) -> int:
    match = re.fullmatch(r"(\d{2}):([0-5]\d):([0-5]\d)[,.](\d{3})", value.strip())
    if not match:
        raise ValueError(f"Invalid SRT timestamp: {value!r}")
    hours, minutes, seconds, milliseconds = map(int, match.groups())
    return (((hours * 60 + minutes) * 60 + seconds) * 1000) + milliseconds


def _format_srt_timestamp(milliseconds: int) -> str:
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1_000)
    return f"{hours:02}:{minutes:02}:{seconds:02},{milliseconds:03}"


def _parse_srt_cues(source_path: str | Path) -> list[tuple[int, int, str]]:
    """Validate and parse timed cues from a SubRip .srt file."""
    source = Path(source_path).expanduser().resolve()
    if not source.is_file() or source.suffix.lower() != ".srt":
        raise ValueError(f"Subtitle file must be an existing .srt file: {source}")

    content = source.read_text(encoding="utf-8-sig")
    parsed_cues = []
    for block in re.split(r"\r?\n\s*\r?\n", content.strip()):
        lines = block.splitlines()
        timing_index = next(
            (index for index, line in enumerate(lines) if "-->" in line), None
        )
        if timing_index is None:
            raise ValueError("Invalid SRT file: each subtitle block needs a timing line.")
        timing = re.fullmatch(
            r"\s*(\S+)\s*-->\s*(\S+)(?:\s+.*)?", lines[timing_index]
        )
        if timing is None:
            raise ValueError(f"Invalid SRT timing line: {lines[timing_index]!r}")
        cue_start, cue_end = (
            _parse_srt_timestamp(timing.group(1)),
            _parse_srt_timestamp(timing.group(2)),
        )
        if cue_end <= cue_start:
            raise ValueError("Invalid SRT cue: end time must be after start time.")
        text = "\n".join(lines[timing_index + 1 :]).strip()
        if not text:
            raise ValueError("Invalid SRT cue: subtitle text is empty.")
        parsed_cues.append((cue_start, cue_end, text))
    if not parsed_cues:
        raise ValueError("Invalid SRT file: no subtitle cues were found.")
    return parsed_cues


def _render_srt_sidecar(
    source_path: str | Path,
    start_seconds: float,
    duration_seconds: float,
) -> str:
    """Return SRT cues clipped and retimed to a timeline segment."""
    parsed_cues = _parse_srt_cues(source_path)
    segment_start = max(0, int(round(start_seconds * 1000)))
    segment_end = segment_start + int(round(duration_seconds * 1000))
    cues = []
    for cue_start, cue_end, text in parsed_cues:
        clipped_start = max(cue_start, segment_start)
        clipped_end = min(cue_end, segment_end)
        if clipped_end > clipped_start:
            cues.append(
                (
                    clipped_start - segment_start,
                    clipped_end - segment_start,
                    text,
                )
            )

    if not cues:
        raise ValueError("No SRT subtitle cues overlap the selected timeline duration.")

    blocks = [
        f"{index}\n{_format_srt_timestamp(start)} --> "
        f"{_format_srt_timestamp(end)}\n{text}"
        for index, (start, end, text) in enumerate(cues, start=1)
    ]
    return "\n\n".join(blocks) + "\n"


def write_srt_sidecar(
    source_path: str | Path,
    output_path: str | Path,
    start_seconds: float,
    duration_seconds: float,
) -> Path:
    """Atomically write SRT cues clipped and retimed to a timeline segment."""
    content = _render_srt_sidecar(source_path, start_seconds, duration_seconds)
    return write_text_atomic(output_path, content, encoding="utf-8")


def derive_slug_from_audio(audio_path: str | Path) -> str:
    """Derive a safe filename slug from an audio path, falling back to 'track'."""
    stem = Path(audio_path).stem
    for suffix in ("_master_trimmed", "_master_audio", "_master_mix", "_trimmed", "_master"):
        if stem.casefold().endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    slug = re.sub(r"[^a-zA-Z0-9_]", "_", stem.lower()).strip("_")
    return slug or "track"


def select_render_files(
    renders_dir: str | Path,
    include_patterns: Sequence[str] | None,
    exclude_patterns: Sequence[str] | None = None,
    extensions: set[str] | None = None,
) -> list[Path]:
    render_root = Path(renders_dir).expanduser().resolve()
    if not render_root.is_dir():
        raise NotADirectoryError(f"Renders folder does not exist: {render_root}")

    includes = [pattern.strip() for pattern in (include_patterns or ()) if pattern.strip()]
    excludes = [pattern.strip() for pattern in (exclude_patterns or ()) if pattern.strip()]
    if not includes:
        raise ValueError(
            "Select the intended shot clips with at least one include name or glob "
            "(for example: shot_2a*, shot_2b*). HMS will not rename every video "
            "in the folder by default."
        )
    if any("/" in pattern or "\\" in pattern for pattern in includes + excludes):
        raise ValueError("Clip include/exclude patterns must match file names, not paths.")

    allowed_extensions = extensions or VIDEO_EXTENSIONS
    candidates = [
        path for path in render_root.iterdir()
        if path.is_file() and path.suffix.lower() in allowed_extensions
    ]
    selected = []
    seen = set()
    for pattern in includes:
        matches = sorted(
            (
                path for path in candidates
                if fnmatch.fnmatchcase(path.name.casefold(), pattern.casefold())
                and not any(
                    fnmatch.fnmatchcase(path.name.casefold(), excluded.casefold())
                    for excluded in excludes
                )
            ),
            key=lambda path: (natural_sort_key(path.name), path.name.casefold()),
        )
        for path in matches:
            identity = str(path).casefold()
            if identity not in seen:
                selected.append(path)
                seen.add(identity)
    if not selected:
        raise ValueError(
            f"No render media matched include patterns {includes!r} "
            f"(exclude patterns: {excludes!r}) in {render_root}."
        )
    return selected


def _validate_selected_render_files(
    renders_dir: str | Path,
    selected_files: Sequence[str | Path] | None,
    extensions: set[str] | None = None,
) -> list[Path]:
    if not selected_files:
        raise ValueError("No shot clips were selected. Set include patterns before running this step.")
    render_root = Path(renders_dir).expanduser().resolve()
    allowed_extensions = extensions or SUPPORTED_RENDER_EXTENSIONS
    selected = []
    seen = set()
    for selected_file in selected_files:
        path = Path(selected_file).expanduser().resolve()
        if path.parent != render_root:
            raise ValueError(f"Selected clip must be directly inside the renders folder: {path}")
        if path.suffix.lower() not in allowed_extensions or not path.is_file():
            raise ValueError(f"Selected clip is missing or has an unsupported format: {path}")
        identity = str(path).casefold()
        if identity not in seen:
            selected.append(path)
            seen.add(identity)
    if not selected:
        raise ValueError("No valid shot clips were selected.")
    return selected


def _build_rename_map(renders_dir: str | Path, video_files: Sequence[Path]) -> list[dict]:
    render_root = Path(renders_dir).expanduser().resolve()
    rename_map = [
        {"original": current.name, "new": f"shot{index}{current.suffix.lower()}"}
        for index, current in enumerate(video_files, start=1)
    ]
    source_paths = {path.resolve() for path in video_files}
    collisions = [
        render_root / item["new"]
        for item in rename_map
        if (render_root / item["new"]).exists()
        and (render_root / item["new"]).resolve() not in source_paths
    ]
    if collisions:
        raise FileExistsError(
            "Shot rename blocked; target names already belong to unselected files: "
            + ", ".join(str(path) for path in collisions)
        )
    return rename_map


def _fcpxml_rate(fps_value: str | int | float) -> tuple[int, str, float]:
    """Convert ffprobe's rational frame rate to FCP XML timebase and NTSC flag."""
    try:
        rate = Fraction(str(fps_value))
        value = float(rate)
    except (ValueError, ZeroDivisionError) as error:
        raise ValueError(f"Invalid media frame rate: {fps_value!r}.") from error
    if value <= 0:
        raise ValueError(f"Invalid media frame rate: {fps_value!r}.")

    for nominal, ntsc_rate in ((24, 24000 / 1001), (30, 30000 / 1001), (60, 60000 / 1001)):
        if abs(value - ntsc_rate) < 0.01:
            return nominal, "TRUE", value
    return max(1, int(round(value))), "FALSE", value


def _append_rate(parent: ET.Element, fps: int, ntsc: str = "FALSE") -> None:
    rate = ET.SubElement(parent, "rate")
    ET.SubElement(rate, "timebase").text = str(fps)
    ET.SubElement(rate, "ntsc").text = ntsc


def _append_clip_link(
    clip_item: ET.Element,
    clip_ref: str,
    media_type: str,
    track_index: int,
    clip_index: int,
    group_index: int | None = None,
) -> None:
    link = ET.SubElement(clip_item, "link")
    ET.SubElement(link, "linkclipref").text = clip_ref
    ET.SubElement(link, "mediatype").text = media_type
    ET.SubElement(link, "trackindex").text = str(track_index)
    ET.SubElement(link, "clipindex").text = str(clip_index)
    if group_index is not None:
        ET.SubElement(link, "groupindex").text = str(group_index)


def _append_master_audio_tracks(
    media: ET.Element,
    audio_wav: Path,
    total_frames: int,
    fps: int,
    sample_rate: int,
    channel_count: int,
    audio_depth: int,
) -> None:
    """Append Resolve-native FCP 7 XML master audio track preserving stereo (2.0) or mono (1.0)."""
    effective_channels = 2 if int(channel_count) >= 2 else 1
    audio_el = ET.SubElement(media, "audio")
    ET.SubElement(audio_el, "numOutputChannels").text = str(effective_channels)

    audio_format = ET.SubElement(audio_el, "format")
    audio_sample_chars = ET.SubElement(audio_format, "samplecharacteristics")
    ET.SubElement(audio_sample_chars, "depth").text = str(audio_depth)
    ET.SubElement(audio_sample_chars, "samplerate").text = str(sample_rate)
    ET.SubElement(audio_sample_chars, "channelcount").text = str(effective_channels)

    track_node = ET.SubElement(audio_el, "track")
    ET.SubElement(track_node, "enabled").text = "TRUE"
    ET.SubElement(track_node, "locked").text = "FALSE"
    # Omit <outputchannelindex> on stereo tracks so DaVinci Resolve imports A1 as 2.0 Stereo
    # rather than forcing it to a 1.0 Mono channel-1 track.
    if effective_channels == 1:
        ET.SubElement(track_node, "outputchannelindex").text = "1"

    clip_item = ET.SubElement(track_node, "clipitem", {"id": "master-audio"})
    ET.SubElement(clip_item, "name").text = audio_wav.name
    ET.SubElement(clip_item, "enabled").text = "TRUE"
    ET.SubElement(clip_item, "duration").text = str(total_frames)
    _append_rate(clip_item, fps)
    ET.SubElement(clip_item, "in").text = "0"
    ET.SubElement(clip_item, "out").text = str(total_frames)
    ET.SubElement(clip_item, "start").text = "0"
    ET.SubElement(clip_item, "end").text = str(total_frames)

    audio_file_node = ET.SubElement(clip_item, "file", {"id": "file-master-audio"})
    ET.SubElement(audio_file_node, "name").text = audio_wav.name
    ET.SubElement(audio_file_node, "pathurl").text = _file_path_url(audio_wav)
    _append_rate(audio_file_node, fps)
    ET.SubElement(audio_file_node, "duration").text = str(total_frames)
    audio_media = ET.SubElement(audio_file_node, "media")
    audio_container = ET.SubElement(audio_media, "audio")
    ET.SubElement(audio_container, "channelcount").text = str(effective_channels)
    sample_chars = ET.SubElement(audio_container, "samplecharacteristics")
    ET.SubElement(sample_chars, "depth").text = str(audio_depth)
    ET.SubElement(sample_chars, "samplerate").text = str(sample_rate)
    ET.SubElement(sample_chars, "channelcount").text = str(effective_channels)

    source_track = ET.SubElement(clip_item, "sourcetrack")
    ET.SubElement(source_track, "mediatype").text = "audio"
    ET.SubElement(source_track, "trackindex").text = "1"


def _file_path_url(path: Path) -> str:
    normalized_path = str(path.resolve()).replace("\\", "/")
    if not normalized_path.startswith("/"):
        normalized_path = f"/{normalized_path}"
    return f"file://localhost{urllib.parse.quote(normalized_path, safe='/:')}"


def _file_uri_otio(path: Path) -> str:
    normalized_path = str(path.resolve()).replace("\\", "/")
    if not normalized_path.startswith("/"):
        normalized_path = f"/{normalized_path}"
    return f"file://{urllib.parse.quote(normalized_path, safe='/:')}"


def build_davinci_otio_timeline(
    slug: str,
    video_entries: Sequence[tuple[Path, dict, int]],
    audio_wav: Path,
    beats: Sequence[float],
    total_frames: int,
    fps: int,
    sample_rate: int,
    channel_count: int,
) -> dict:
    """Build an OpenTimelineIO (Timeline.1) dictionary for DaVinci Resolve v18.5+."""
    rate = float(fps)

    def _rtime(value: float, r: float = rate) -> dict:
        return {"OTIO_SCHEMA": "RationalTime.1", "rate": float(r), "value": float(value)}

    def _trange(start: float, dur: float, r: float = rate) -> dict:
        return {
            "OTIO_SCHEMA": "TimeRange.1",
            "start_time": _rtime(start, r),
            "duration": _rtime(dur, r),
        }

    video_clips = []
    for v_file, video_meta, clip_dur in video_entries:
        if clip_dur <= 0:
            continue
        is_still = v_file.suffix.lower() in IMAGE_EXTENSIONS
        if is_still:
            avail_rate = rate
            avail_frames = float(clip_dur)
        else:
            _, _, actual_source_fps = _fcpxml_rate(video_meta["fps"])
            avail_rate = float(actual_source_fps)
            avail_frames = float(
                max(1, int(round(max(float(video_meta["duration"]), clip_dur / rate) * avail_rate)))
            )
        video_clips.append(
            {
                "OTIO_SCHEMA": "Clip.2",
                "name": v_file.name,
                "source_range": _trange(0, clip_dur, rate),
                "effects": [],
                "markers": [],
                "enabled": True,
                "media_references": {
                    "DEFAULT_MEDIA": {
                        "OTIO_SCHEMA": "ExternalReference.1",
                        "name": v_file.name,
                        "target_url": _file_uri_otio(v_file),
                        "available_range": _trange(0, avail_frames, avail_rate),
                        "metadata": {},
                    }
                },
                "active_media_reference_key": "DEFAULT_MEDIA",
                "metadata": {},
            }
        )

    sr_float = float(sample_rate)
    audio_samples = max(1, int(round((total_frames / rate) * sr_float)))
    audio_clip = {
        "OTIO_SCHEMA": "Clip.2",
        "name": audio_wav.name,
        "source_range": _trange(0, total_frames, rate),
        "effects": [],
        "markers": [],
        "enabled": True,
        "media_references": {
            "DEFAULT_MEDIA": {
                "OTIO_SCHEMA": "ExternalReference.1",
                "name": audio_wav.name,
                "target_url": _file_uri_otio(audio_wav),
                "available_range": _trange(0, audio_samples, sr_float),
                "metadata": {},
            }
        },
        "active_media_reference_key": "DEFAULT_MEDIA",
        "metadata": {},
    }

    otio_markers = []
    for idx, beat_sec in enumerate(beats, start=1):
        marker_frame = int(round(beat_sec * fps))
        if 0 <= marker_frame < total_frames:
            otio_markers.append(
                {
                    "OTIO_SCHEMA": "Marker.2",
                    "name": f"Beat {idx}",
                    "color": "BLUE",
                    "comment": f"Transient {beat_sec:.3f}s",
                    "marked_range": _trange(marker_frame, 1, rate),
                    "metadata": {},
                }
            )

    audio_type = "Stereo" if int(channel_count) >= 2 else "Mono"
    return {
        "OTIO_SCHEMA": "Timeline.1",
        "name": f"{slug}_davinci_timeline",
        "global_start_time": _rtime(0, rate),
        "metadata": {
            "Resolve_OTIO": {
                "Resolve OTIO Meta Version": "1.0",
            }
        },
        "tracks": {
            "OTIO_SCHEMA": "Stack.1",
            "name": "tracks",
            "source_range": None,
            "effects": [],
            "markers": otio_markers,
            "enabled": True,
            "metadata": {},
            "children": [
                {
                    "OTIO_SCHEMA": "Track.1",
                    "name": "Video 1",
                    "kind": "Video",
                    "source_range": None,
                    "effects": [],
                    "markers": [],
                    "enabled": True,
                    "metadata": {},
                    "children": video_clips,
                },
                {
                    "OTIO_SCHEMA": "Track.1",
                    "name": "Audio 1",
                    "kind": "Audio",
                    "source_range": None,
                    "effects": [],
                    "markers": [],
                    "enabled": True,
                    "metadata": {
                        "Resolve_OTIO": {
                            "Audio Type": audio_type,
                        }
                    },
                    "children": [audio_clip],
                },
            ],
        },
    }


def write_davinci_otio(
    output_path: str | Path,
    slug: str,
    video_entries: Sequence[tuple[Path, dict, int]],
    audio_wav: Path,
    beats: Sequence[float],
    total_frames: int,
    fps: int,
    sample_rate: int,
    channel_count: int,
) -> Path:
    """Atomically write an OpenTimelineIO (.otio) timeline for DaVinci Resolve v18.5+."""
    payload = build_davinci_otio_timeline(
        slug=slug,
        video_entries=video_entries,
        audio_wav=audio_wav,
        beats=beats,
        total_frames=total_frames,
        fps=fps,
        sample_rate=sample_rate,
        channel_count=channel_count,
    )
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    return write_text_atomic(output_path, serialized, encoding="utf-8")


def _frame_distribution_by_duration(
    video_files: list[Path],
    total_duration: float,
    fps: int,
    metadata: list[dict] | None = None,
) -> list[int]:
    tracked = [
        max(
            (metadata[idx] if metadata else probe_media(v_file)).get(
                "duration", total_duration / max(len(video_files), 1)
            ),
            0.01,
        )
        for idx, v_file in enumerate(video_files)
    ]

    total_weight = sum(tracked)
    if total_weight <= 0:
        return [int(round((total_duration * fps) / len(video_files))) for _ in video_files]

    target_total = int(round(total_duration * fps))
    raw_alloc = [target_total * (w / total_weight) for w in tracked]
    allocations = [int(math.floor(v)) for v in raw_alloc]
    remainder = target_total - sum(allocations)

    if remainder > 0:
        order = sorted(range(len(allocations)), key=lambda i: raw_alloc[i] - allocations[i], reverse=True)
        for idx in order[:remainder]:
            allocations[idx] += 1

    return allocations


def _full_song_video_frame_distribution(
    total_duration: float,
    fps: int,
    metadata: Sequence[dict],
) -> list[int]:
    target_frames = int(round(total_duration * fps))
    source_frames = [
        max(1, int(math.floor(float(item.get("duration", 0)) * fps + 1e-6)))
        for item in metadata
    ]
    available_frames = sum(source_frames)
    if available_frames < target_frames:
        available_duration = available_frames / fps
        raise ValueError(
            f"Selected video clips provide about {available_duration:.2f}s of footage, "
            f"but the full song needs {total_duration:.2f}s. Add more video shots/files "
            "before running the full-song video workflow."
        )

    allocations = []
    remaining_frames = target_frames
    for clip_frames in source_frames:
        allocation = min(clip_frames, remaining_frames)
        allocations.append(allocation)
        remaining_frames -= allocation
    return allocations


# ==============================================================================
# THREAD-SAFE CONSOLE REDIRECTOR
# ==============================================================================

class SafeLogRedirector:
    """Thread-safe stream redirector capturing stdout/stderr into the Tk console."""

    def __init__(self, text_widget, original_stream):
        self.text_widget = text_widget
        self.original_stream = original_stream

    def write(self, message):
        if self.original_stream is not None:
            self.original_stream.write(message)
            self.original_stream.flush()
        try:
            self.text_widget.after(0, self._append_text, message)
        except tk.TclError:
            return

    def _append_text(self, message):
        try:
            self.text_widget.insert(tk.END, message)
            self.text_widget.see(tk.END)
        except tk.TclError:
            return

    def flush(self):
        if self.original_stream is not None:
            self.original_stream.flush()


# ==============================================================================
# PIPELINE STEP 0: RMS ENERGY SLIDING-WINDOW & RELATIVE BEAT TRACKER
# ==============================================================================


def run_step_0_audio_analysis(
    audio_path: str,
    slug: str,
    target_bpm: float = 170.0,
    window_duration: float = 40.0,
    dry_run: bool = False,
    output_dir: str | Path | None = None,
    full_song: bool = False,
    hook_start_s: float | None = None,
) -> dict:
    """Find a hook window (auto RMS or manual start override), or analyze the full song."""
    dry_run = dry_run or is_dry_run()
    validate_slug(slug)
    print(f"\n[RUN] Step 0: Analyzing audio dynamics and transient beat markers for '{slug}'...")
    audio_file = Path(audio_path).resolve()
    _validate_audio_analysis_size(audio_file)
    bpm = _validate_bpm(target_bpm)
    manual_hook_start = _validate_optional_hook_start(hook_start_s)
    if full_song and manual_hook_start is not None:
        raise ValueError("Manual hook start override cannot be combined with full-song mode.")
    if not full_song:
        window_duration = _validate_duration(window_duration)

    try:
        audio_info = sf.info(str(audio_file))
    except Exception as exc:
        raise ValueError(
            f"Master audio '{audio_file.name}' cannot be opened by SoundFile for 24-bit trimming: {exc}. "
            "Convert the file to WAV, FLAC, MP3, or OGG."
        ) from exc
    if audio_info.frames <= 0 or audio_info.samplerate <= 0:
        raise ValueError(f"Master audio '{audio_file.name}' contains no readable frames.")
    native_duration = audio_info.frames / audio_info.samplerate

    output_dir = _resolve_output_dir(output_dir)

    print(f"[INFO] Reading '{audio_file.name}' for RMS sliding-window analysis...")
    y, sr = librosa.load(str(audio_file), sr=22050, mono=True)
    total_duration = librosa.get_duration(y=y, sr=sr)
    effective_duration = min(total_duration, native_duration)
    print(f"[INFO] Audio loaded: {effective_duration:.2f}s total duration @ {sr} Hz.")

    if not full_song and effective_duration < window_duration:
        raise ValueError(f"Audio duration ({effective_duration:.2f}s) is shorter than target window ({window_duration}s).")

    hop_length = 512
    if full_song:
        window_duration = _validate_duration(math.floor(effective_duration * 1000) / 1000)
        resolved_hook_start_s = 0.0
        hook_mode = "full_song"
        print(f"[INFO] Full-song mode: using the complete {window_duration:.3f}s track.")
    elif manual_hook_start is not None:
        max_start_s = _clamp_hook_start_to_native_frames(
            max(0.0, effective_duration - window_duration),
            window_duration,
            effective_duration,
            audio_info.samplerate,
            audio_info.frames,
        )
        if manual_hook_start > max_start_s + 1e-6:
            raise ValueError(
                f"Manual hook start ({manual_hook_start:.3f}s) exceeds maximum allowed start "
                f"({max_start_s:.3f}s) for a {window_duration:.3f}s hook in "
                f"{effective_duration:.3f}s audio."
            )
        resolved_hook_start_s = _clamp_hook_start_to_native_frames(
            manual_hook_start,
            window_duration,
            effective_duration,
            audio_info.samplerate,
            audio_info.frames,
        )
        hook_mode = "manual"
        print(
            f"[INFO] Using manual hook start override: {resolved_hook_start_s:.3f}s "
            f"(max allowed: {max_start_s:.3f}s)."
        )
    else:
        print(f"[INFO] Computing RMS energy curve across {window_duration}s window...")
        frame_length = 2048
        rms = librosa.feature.rms(y=y, frame_length=frame_length, hop_length=hop_length)[0]
        frames_per_sec = sr / hop_length
        resolved_hook_start_s = compute_auto_hook_start_from_rms(
            rms,
            frames_per_sec,
            window_duration,
            effective_duration,
            audio_info.samplerate,
            audio_info.frames,
        )
        hook_mode = "auto_rms"
    hook_end_s = round(resolved_hook_start_s + window_duration, 3)
    print(f"[SUCCESS] Hook window identified ({hook_mode}): {resolved_hook_start_s:.3f}s -> {hook_end_s:.3f}s ({window_duration:.1f}s window)")

    print(f"[INFO] Tracking beat transients (Target BPM ~{bpm})...")
    hook_sample_start = int(resolved_hook_start_s * sr)
    hook_sample_end = int(hook_end_s * sr)
    y_hook = y[hook_sample_start:hook_sample_end]

    tempo, beat_frames = librosa.beat.beat_track(y=y_hook, sr=sr, hop_length=hop_length, start_bpm=bpm)
    if isinstance(tempo, np.ndarray):
        tempo = float(tempo[0]) if tempo.size > 0 else bpm
    tempo_val = float(tempo)
    print(f"[INFO] Estimated local tempo: {tempo_val:.2f} BPM.")

    beat_times = librosa.frames_to_time(beat_frames, sr=sr, hop_length=hop_length)
    relative_beats = [round(float(b), 3) for b in beat_times if 0.0 <= b <= window_duration]
    print(f"[INFO] Captured {len(relative_beats)} relative transient pins.")

    hook_file = output_dir / f"{slug}_hooktimestamp.txt"
    beats_file = output_dir / f"{slug}_thebeats.txt"

    if dry_run:
        print(f"[DRY-RUN] Would write hook timestamps: {hook_file}")
        print(f"[DRY-RUN] Would write {len(relative_beats)} beat markers: {beats_file}")
    else:
        write_text_atomic(
            hook_file,
            f"{resolved_hook_start_s:.3f}\n{hook_end_s:.3f}\n{window_duration:.3f}\n",
            encoding="utf-8",
        )
        write_text_atomic(
            beats_file,
            "\n".join(f"{b:.3f}" for b in relative_beats) + "\n",
            encoding="utf-8",
        )
        print(f"[SUCCESS] Saved hook timestamps: {hook_file.name}")
        print(f"[SUCCESS] Saved relative beat markers: {beats_file.name}")

    return {
        "slug": slug,
        "hook_start_s": resolved_hook_start_s,
        "hook_end_s": hook_end_s,
        "duration": window_duration,
        "hook_mode": hook_mode,
        "detected_bpm": tempo_val,
        "beats": relative_beats,
    }


# ==============================================================================
# PIPELINE STEP 1: NATURAL SORT SHOT SEQUENCE RENAMER
# ==============================================================================


def natural_sort_key(s):
    """Sorts strings containing numbers in standard human order (shot1, shot2, shot10)."""
    return tuple(
        (1, int(text)) if text.isdigit() else (0, text.casefold())
        for text in re.split(r"(\d+)", str(s))
    )


def run_step_1_shot_renamer(
    renders_dir: str,
    slug: str,
    dry_run: bool = False,
    rename_map_callback=None,
    selected_files: Sequence[str | Path] | None = None,
) -> list:
    """Renames render clips into a safe, zero-collision shot sequence."""
    dry_run = dry_run or is_dry_run()
    print(f"\n[RUN] Step 1: Auditing and standardizing render clips in '{renders_dir}'...")
    r_path = Path(renders_dir).resolve()
    video_files = _validate_selected_render_files(
        r_path, selected_files, VIDEO_EXTENSIONS
    )
    print(f"[INFO] Selected {len(video_files)} shot clip(s); other files will be left untouched.")

    rename_map = _build_rename_map(r_path, video_files)
    target_files = [r_path / item["new"] for item in rename_map]
    if dry_run:
        for item in rename_map:
            print(f"[DRY-RUN] Rename {item['original']} -> {item['new']}")
        return [r_path / item["new"] for item in rename_map]
    if rename_map_callback:
        rename_map_callback(rename_map, "planned")

    temp_files = [
        r_path / f"__hms_tmp_{slug}_{index}_{uuid.uuid4().hex[:8]}.tmp"
        for index in range(len(video_files))
    ]
    finalized_indexes = set()
    try:
        for current, temp_path in zip(video_files, temp_files):
            current.rename(temp_path)
        for index, (temp_path, target_path) in enumerate(zip(temp_files, target_files)):
            temp_path.rename(target_path)
            finalized_indexes.add(index)
    except Exception:
        staged_for_recovery = []
        try:
            for index, (original, temp_path, target_path) in enumerate(
                zip(video_files, temp_files, target_files)
            ):
                current = (
                    target_path
                    if index in finalized_indexes
                    else temp_path if temp_path.exists() else original
                )
                if not current.exists():
                    raise RuntimeError(f"Cannot recover renamed render; missing {current}")
                recovery_path = r_path / f"__hms_recover_{uuid.uuid4().hex}.tmp"
                current.rename(recovery_path)
                staged_for_recovery.append((recovery_path, original))
            for recovery_path, original in staged_for_recovery:
                recovery_path.rename(original)
            if rename_map_callback:
                rename_map_callback(rename_map, "restored")
        except Exception as recovery_error:
            raise RuntimeError(
                "Shot renaming failed and automatic recovery was incomplete; "
                f"recovery files may remain in {r_path}: {recovery_error}"
            ) from recovery_error
        raise

    if rename_map_callback:
        rename_map_callback(rename_map, "completed")
    renamed_files = target_files

    print(f"[SUCCESS] Confirmed {len(renamed_files)} sequential shot clips.")
    return renamed_files


# ==============================================================================
# PIPELINE STEP 2: SUB-SECOND 24-BIT PCM STEREO WAV TRIMMER (SOUNDFILE)
# ==============================================================================


def run_step_2_audio_trimmer(
    audio_path: str,
    slug: str,
    dry_run: bool = False,
    output_dir: str | Path | None = None,
) -> Path:
    """Trims master audio exactly to the configured hook window using SoundFile."""
    dry_run = dry_run or is_dry_run()
    print(f"\n[RUN] Step 2: Extracting 24-bit PCM master audio slice using SoundFile backend...")
    output_dir = _resolve_output_dir(output_dir)
    hook_file = output_dir / f"{slug}_hooktimestamp.txt"

    if not hook_file.exists():
        raise FileNotFoundError(f"Hook timestamps not found at {hook_file}. Execute Step 0 first.")

    lines = [line.strip() for line in hook_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    hook_start_s = float(lines[0])
    duration_s = float(lines[2]) if len(lines) > 2 else 40.0

    print(f"[INFO] Trimming audio: start = {hook_start_s:.3f}s, duration = {duration_s:.3f}s")
    target_wav = output_dir / f"{slug}{MASTER_AUDIO_SUFFIX}"
    if dry_run:
        print(f"[DRY-RUN] Would create {target_wav}")
        return target_wav

    with sf.SoundFile(str(audio_path), "r") as reader:
        sr = reader.samplerate
        channels = reader.channels
        start_frame = int(hook_start_s * sr)
        total_frames = int(duration_s * sr)

        reader.seek(start_frame)
        audio_data = reader.read(frames=total_frames, dtype="float32")

    if len(audio_data) != total_frames:
        raise ValueError(
            f"Expected {total_frames} frames, got {len(audio_data)} while trimming '{audio_path}'."
        )

    _write_wav_atomic(
        target_wav,
        audio_data,
        samplerate=sr,
        channels=channels,
        subtype="PCM_24",
    )

    file_size_mb = target_wav.stat().st_size / (1024 * 1024)
    print(f"[SUCCESS] Exported 24-bit master audio: {target_wav.name} ({file_size_mb:.2f} MB, {sr} Hz, {channels} ch).")
    return target_wav


# ==============================================================================
# PIPELINE STEP 3: METADATA & STATE SYNCHRONIZATION
# ==============================================================================


def run_step_3_sync_metadata(
    slug: str, output_dir: str | Path | None = None
) -> dict:
    """Validates output assets and reads cached beat transient timestamps."""
    print(f"\n[RUN] Step 3: Verifying pipeline state and metadata for '{slug}'...")
    output_dir = _resolve_output_dir(output_dir)
    hook_file = output_dir / f"{slug}_hooktimestamp.txt"
    beats_file = output_dir / f"{slug}_thebeats.txt"
    audio_wav = output_dir / f"{slug}{MASTER_AUDIO_SUFFIX}"

    if not hook_file.exists():
        raise FileNotFoundError(f"Missing hook timestamps: {hook_file.name}")
    if not beats_file.exists():
        raise FileNotFoundError(f"Missing beat markers: {beats_file.name}")
    if not audio_wav.exists():
        raise FileNotFoundError(f"Missing master audio WAV: {audio_wav.name}")

    beats = [float(b.strip()) for b in beats_file.read_text(encoding="utf-8").splitlines() if b.strip()]
    print(f"[INFO] State synchronized: {len(beats)} transient beat markers loaded.")
    return {"slug": slug, "audio_wav": str(audio_wav), "beats": beats}


# ==============================================================================
# PIPELINE STEP 4: DAVINCI RESOLVE FCP 7 XML (xmeml v5) GENERATOR
# ==============================================================================


def run_step_4_generate_davinci_xml(
    slug: str,
    renders_dir: str,
    fps: int = 24,
    total_duration: float = 40.0,
    dry_run: bool = False,
    output_dir: str | Path | None = None,
    selected_files: Sequence[str | Path] | None = None,
    full_song_video: bool = False,
) -> Path:
    """Generates a valid FCP7-compatible XML timeline using real media metadata."""
    dry_run = dry_run or is_dry_run()
    print(f"\n[RUN] Step 4: Assembling Apple FCP 7 XML timeline for '{slug}'...")
    total_duration = _validate_duration(total_duration)

    output_dir = _resolve_output_dir(output_dir)
    audio_wav = output_dir / f"{slug}{MASTER_AUDIO_SUFFIX}"
    beats_file = output_dir / f"{slug}_thebeats.txt"

    if not audio_wav.exists() or not beats_file.exists():
        raise FileNotFoundError("Missing master audio or beats file in output/. Run Steps 0-3 first.")

    audio_meta = probe_media(audio_wav)
    if not audio_meta["has_audio"]:
        raise ValueError(f"ffprobe did not find an audio stream in the master WAV: {audio_wav.name}")
    if audio_meta["duration"] <= 0:
        raise ValueError(f"ffprobe did not report the master WAV duration: {audio_wav.name}")
    sample_rate = audio_meta["samplerate"]
    channel_count = audio_meta["channels"]
    audio_depth = audio_meta["depth"]

    total_frames = int(round(total_duration * fps))
    print(f"[INFO] Timeline duration: {total_duration:.3f}s | FPS: {fps} | Total Frames: {total_frames}")

    r_path = Path(renders_dir).resolve()
    video_files = _validate_selected_render_files(
        r_path, selected_files, SUPPORTED_RENDER_EXTENSIONS
    )

    video_metadata = [probe_media(video_file) for video_file in video_files]
    for video_file, metadata in zip(video_files, video_metadata):
        if not metadata["has_video"]:
            raise ValueError(f"Render does not contain a video stream: {video_file.name}")
        is_still = video_file.suffix.lower() in IMAGE_EXTENSIONS
        if metadata["duration"] <= 0 and not is_still:
            raise ValueError(f"ffprobe did not report the video duration: {video_file.name}")
        if is_still:
            metadata["fps"] = str(fps)
            metadata["duration"] = 0.01

    if full_song_video:
        frame_alloc = _full_song_video_frame_distribution(
            total_duration, fps, video_metadata
        )
    else:
        frame_alloc = _frame_distribution_by_duration(
            video_files, total_duration, fps, video_metadata
        )
    print(f"[INFO] Clip frame distribution: {frame_alloc}")

    root = ET.Element("xmeml", version="5")
    sequence_id = str(uuid.uuid4())
    sequence = ET.SubElement(root, "sequence", {"id": sequence_id})
    ET.SubElement(sequence, "name").text = f"{slug}_davinci_timeline"
    ET.SubElement(sequence, "duration").text = str(total_frames)
    _append_rate(sequence, fps)
    timecode = ET.SubElement(sequence, "timecode")
    _append_rate(timecode, fps)
    ET.SubElement(timecode, "string").text = "00:00:00:00"
    ET.SubElement(timecode, "frame").text = "0"
    ET.SubElement(timecode, "displayformat").text = "NDF"

    beats = [float(b.strip()) for b in beats_file.read_text(encoding="utf-8").splitlines() if b.strip()]
    for idx, beat_sec in enumerate(beats, start=1):
        marker_frame = int(round(beat_sec * fps))
        if 0 <= marker_frame < total_frames:
            marker = ET.SubElement(sequence, "marker")
            ET.SubElement(marker, "name").text = f"Beat {idx}"
            ET.SubElement(marker, "comment").text = f"Transient {beat_sec:.3f}s"
            ET.SubElement(marker, "color").text = "Blue"
            ET.SubElement(marker, "in").text = str(marker_frame)
            ET.SubElement(marker, "out").text = "-1"

    media = ET.SubElement(sequence, "media")
    video_media = ET.SubElement(media, "video")
    format_el = ET.SubElement(video_media, "format")
    sample_chars = ET.SubElement(format_el, "samplecharacteristics")
    sequence_metadata = max(video_metadata, key=lambda item: item["width"] * item["height"])
    ET.SubElement(sample_chars, "width").text = str(sequence_metadata["width"])
    ET.SubElement(sample_chars, "height").text = str(sequence_metadata["height"])
    ET.SubElement(sample_chars, "pixelaspectratio").text = "square"
    _append_rate(sample_chars, fps)

    track = ET.SubElement(video_media, "track")
    ET.SubElement(track, "enabled").text = "TRUE"
    ET.SubElement(track, "locked").text = "FALSE"
    current_frame = 0

    clip_index = 0
    for idx, (v_file, video_meta) in enumerate(zip(video_files, video_metadata)):
        clip_dur = frame_alloc[idx]
        if clip_dur <= 0:
            print(f"[INFO] Skipping {v_file.name}; the full-song timeline already ends.")
            continue
        clip_index += 1
        start_frame = current_frame
        end_frame = current_frame + clip_dur
        current_frame = end_frame

        is_still = v_file.suffix.lower() in IMAGE_EXTENSIONS
        source_fps, source_ntsc, actual_source_fps = _fcpxml_rate(
            fps if is_still else video_meta["fps"]
        )
        source_duration = clip_dur / fps if is_still else video_meta["duration"]
        source_frames = max(1, int(round(source_duration * actual_source_fps)))
        file_url = _file_path_url(v_file)
        video_clip_id = f"video-{clip_index}"
        file_id = f"file-shot-{clip_index}"

        clip_item = ET.SubElement(track, "clipitem", {"id": video_clip_id})
        ET.SubElement(clip_item, "name").text = v_file.name
        ET.SubElement(clip_item, "enabled").text = "TRUE"
        ET.SubElement(clip_item, "duration").text = str(clip_dur)
        _append_rate(clip_item, fps)
        ET.SubElement(clip_item, "in").text = "0"
        ET.SubElement(clip_item, "out").text = str(clip_dur)
        ET.SubElement(clip_item, "start").text = str(start_frame)
        ET.SubElement(clip_item, "end").text = str(end_frame)

        reel = ET.SubElement(clip_item, "reel")
        ET.SubElement(reel, "name").text = v_file.stem

        file_node = ET.SubElement(clip_item, "file", {"id": file_id})
        ET.SubElement(file_node, "name").text = v_file.name
        ET.SubElement(file_node, "pathurl").text = file_url
        _append_rate(file_node, source_fps, source_ntsc)
        ET.SubElement(file_node, "duration").text = str(source_frames)
        media_node = ET.SubElement(file_node, "media")
        video_node = ET.SubElement(media_node, "video")
        sample_chars = ET.SubElement(video_node, "samplecharacteristics")
        ET.SubElement(sample_chars, "width").text = str(video_meta["width"])
        ET.SubElement(sample_chars, "height").text = str(video_meta["height"])
        _append_rate(sample_chars, source_fps, source_ntsc)
        if video_meta["has_audio"]:
            source_audio_node = ET.SubElement(media_node, "audio")
            source_sample_chars = ET.SubElement(source_audio_node, "samplecharacteristics")
            ET.SubElement(source_sample_chars, "depth").text = str(video_meta["depth"])
            ET.SubElement(source_sample_chars, "samplerate").text = str(video_meta["samplerate"])
            ET.SubElement(source_sample_chars, "channelcount").text = str(video_meta["channels"])
        source_track = ET.SubElement(clip_item, "sourcetrack")
        ET.SubElement(source_track, "mediatype").text = "video"
        ET.SubElement(source_track, "trackindex").text = "1"
        _append_clip_link(clip_item, video_clip_id, "video", 1, clip_index)
        print(
            f"[INFO] {v_file.name}: {video_meta['width']}x{video_meta['height']} "
            f"@ {video_meta['fps']} fps; embedded audio: "
            f"{'muted' if video_meta['has_audio'] else 'none'}."
        )

    _append_master_audio_tracks(
        media,
        audio_wav=audio_wav,
        total_frames=total_frames,
        fps=fps,
        sample_rate=sample_rate,
        channel_count=channel_count,
        audio_depth=audio_depth,
    )

    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    xml_content = xml_bytes.decode("utf-8")
    ET.fromstring(xml_content)

    timeline_xml = output_dir / f"{slug}_davinci_timeline.xml"
    timeline_otio = output_dir / f"{slug}{OTIO_TIMELINE_SUFFIX}"
    otio_video_entries = [
        (v_file, video_meta, frame_alloc[idx])
        for idx, (v_file, video_meta) in enumerate(zip(video_files, video_metadata))
        if frame_alloc[idx] > 0
    ]
    if dry_run:
        print(f"[DRY-RUN] Would write {timeline_otio}")
        print(f"[DRY-RUN] Would write {timeline_xml}")
        return timeline_xml
    write_davinci_otio(
        timeline_otio,
        slug=slug,
        video_entries=otio_video_entries,
        audio_wav=audio_wav,
        beats=beats,
        total_frames=total_frames,
        fps=fps,
        sample_rate=sample_rate,
        channel_count=channel_count,
    )
    write_text_atomic(timeline_xml, xml_content, encoding="utf-8")
    print(f"[SUCCESS] Timeline OTIO (Resolve v18.5+ Stereo + Ruler Markers): {timeline_otio.name}")
    print(f"[SUCCESS] Timeline XML (FCP 7 v5 fallback): {timeline_xml.name}")
    return timeline_xml


def dry_run_pipeline(
    audio_path: str,
    renders_dir: str,
    slug: str,
    target_bpm: float = 170.0,
    duration: float = 40.0,
    output_dir: str | Path | None = None,
    include_patterns: Sequence[str] | None = None,
    exclude_patterns: Sequence[str] | None = None,
    image_only: bool = False,
    full_song: bool = False,
    subtitle_path: str | Path | None = None,
    hook_start_s: float | None = None,
) -> None:
    """Validate and print a pipeline plan without changing source or output files."""
    audio_file = Path(audio_path).resolve()
    render_root = Path(renders_dir).resolve()
    _validate_audio_analysis_size(audio_file)
    _validate_bpm(target_bpm)
    duration = _validate_duration(duration)
    manual_hook_start = _validate_optional_hook_start(hook_start_s)
    if full_song and manual_hook_start is not None:
        raise ValueError("Manual hook start override cannot be combined with full-song mode.")
    extensions = IMAGE_EXTENSIONS if image_only else VIDEO_EXTENSIONS
    video_files = select_render_files(
        render_root, include_patterns, exclude_patterns, extensions
    )
    rename_map = [] if image_only else _build_rename_map(render_root, video_files)

    audio_metadata = probe_media(audio_file)
    if not audio_metadata["has_audio"]:
        raise ValueError(f"No audio stream found in master audio: {audio_file}")
    if full_song:
        duration = _validate_duration(audio_metadata["duration"])
        duration = math.floor(duration * 1000) / 1000
    elif manual_hook_start is not None and audio_metadata.get("duration", 0) > 0:
        max_start = max(0.0, float(audio_metadata["duration"]) - duration)
        if manual_hook_start > max_start + 1e-3:
            raise ValueError(
                f"Manual hook start ({manual_hook_start:.3f}s) exceeds maximum allowed start "
                f"({max_start:.3f}s) for a {duration:.3f}s hook in "
                f"{float(audio_metadata['duration']):.3f}s audio."
            )
    media_metadata = [probe_media(video_file) for video_file in video_files]
    if full_song and not image_only:
        for video_file, metadata in zip(video_files, media_metadata):
            if not metadata["has_video"] or metadata.get("duration", 0) <= 0:
                raise ValueError(
                    f"Full-song video mode requires valid video footage: {video_file.name}"
                )
        _full_song_video_frame_distribution(duration, 24, media_metadata)
    if subtitle_path:
        subtitle_file = Path(subtitle_path).expanduser().resolve()
        if not subtitle_file.is_file() or subtitle_file.suffix.lower() != ".srt":
            raise ValueError(f"Subtitle file must be an existing .srt file: {subtitle_file}")
        _render_srt_sidecar(subtitle_file, 0.0, audio_metadata["duration"])

    output_dir = _resolve_output_dir(output_dir)
    pipeline_mode = (
        "image-only full-song" if full_song and image_only
        else "full-song video" if full_song
        else "image-only hook" if image_only
        else "standard hook video"
    )
    print(f"[DRY-RUN] Mode: {pipeline_mode}.")
    print(f"[DRY-RUN] Track: {slug}; target BPM: {target_bpm:g}; duration: {duration:g}s.")
    if not full_song:
        if manual_hook_start is not None:
            print(
                f"[DRY-RUN] Hook start: {manual_hook_start:.3f}s -> "
                f"{manual_hook_start + duration:.3f}s (manual override)."
            )
        else:
            print("[DRY-RUN] Hook start: auto (RMS energy peak window).")
    print(f"[DRY-RUN] Master audio: {audio_file.name}.")
    print(f"[DRY-RUN] Found {len(video_files)} source media file(s):")
    for index, (video_file, metadata) in enumerate(
        zip(video_files, media_metadata), start=1
    ):
        if not metadata["has_video"]:
            raise ValueError(f"Render does not contain a video stream: {video_file.name}")
        is_still = video_file.suffix.lower() in IMAGE_EXTENSIONS
        if not is_still and metadata.get("duration", 0) <= 0:
            raise ValueError(f"ffprobe did not report the video duration: {video_file.name}")
        target_name = (
            video_file.name if image_only else rename_map[index - 1]["new"]
        )
        print(
            f"[DRY-RUN] {'Use still' if is_still else 'Use video'} {target_name}; "
            f"{metadata['width']}x{metadata['height']}; "
            f"embedded audio: {'muted' if metadata['has_audio'] else 'none'}."
        )
    for suffix in RollbackStore.OUTPUT_SUFFIXES:
        if suffix == SUBTITLE_SUFFIX and not subtitle_path:
            continue
        destination = output_dir / f"{slug}{suffix}"
        action = "backup and replace" if destination.exists() else "create"
        print(f"[DRY-RUN] Would {action} {destination}")
    print("[DRY-RUN] No files were changed.")


def execute_pipeline(
    audio_path: str,
    renders_path: str,
    slug: str,
    bpm: float = 170.0,
    duration: float = 40.0,
    dry_run: bool = False,
    output_dir: str | Path | None = None,
    include_patterns: Sequence[str] | None = None,
    exclude_patterns: Sequence[str] | None = None,
    image_only: bool = False,
    full_song: bool = False,
    subtitle_path: str | Path | None = None,
    hook_start_s: float | None = None,
) -> Path | None:
    output_path = _resolve_output_dir(output_dir)
    validate_slug(slug)
    dry_run = dry_run or is_dry_run()
    manual_hook_start = _validate_optional_hook_start(hook_start_s)
    if full_song and manual_hook_start is not None:
        raise ValueError("Manual hook start override cannot be combined with full-song mode.")
    if full_song:
        _validate_audio_analysis_size(Path(audio_path).expanduser().resolve())
        audio_metadata = probe_media(audio_path)
        if not audio_metadata["has_audio"]:
            raise ValueError(f"No audio stream found in master audio: {audio_path}")
        duration = math.floor(_validate_duration(audio_metadata["duration"]) * 1000) / 1000

    extensions = IMAGE_EXTENSIONS if image_only else VIDEO_EXTENSIONS
    if dry_run:
        dry_run_pipeline(
            audio_path,
            renders_path,
            slug,
            bpm,
            duration,
            output_path,
            include_patterns,
            exclude_patterns,
            image_only,
            full_song,
            subtitle_path,
            hook_start_s=manual_hook_start,
        )
        return None

    if manual_hook_start is not None:
        audio_file = Path(audio_path).expanduser().resolve()
        _validate_audio_analysis_size(audio_file)
        duration = _validate_duration(duration)
        try:
            audio_info = sf.info(str(audio_file))
        except Exception as exc:
            raise ValueError(
                f"Master audio '{audio_file.name}' cannot be opened by SoundFile for 24-bit trimming: {exc}. "
                "Convert the file to WAV, FLAC, MP3, or OGG."
            ) from exc
        native_duration = audio_info.frames / audio_info.samplerate if audio_info.samplerate > 0 else 0.0
        if native_duration < duration:
            raise ValueError(
                f"Audio duration ({native_duration:.2f}s) is shorter than target window ({duration}s)."
            )
        max_start_s = _clamp_hook_start_to_native_frames(
            max(0.0, native_duration - duration),
            duration,
            native_duration,
            audio_info.samplerate,
            audio_info.frames,
        )
        if manual_hook_start > max_start_s + 1e-6:
            raise ValueError(
                f"Manual hook start ({manual_hook_start:.3f}s) exceeds maximum allowed start "
                f"({max_start_s:.3f}s) for a {duration:.3f}s hook in {native_duration:.3f}s audio."
            )

    if subtitle_path:
        if full_song:
            _render_srt_sidecar(subtitle_path, 0.0, duration)
        else:
            _parse_srt_cues(subtitle_path)

    selected_files = select_render_files(
        renders_path, include_patterns, exclude_patterns, extensions
    )
    if full_song and not image_only:
        video_metadata = [probe_media(video_file) for video_file in selected_files]
        for video_file, metadata in zip(selected_files, video_metadata):
            if not metadata["has_video"] or metadata.get("duration", 0) <= 0:
                raise ValueError(
                    f"Full-song video mode requires valid video footage: {video_file.name}"
                )
        _full_song_video_frame_distribution(duration, 24, video_metadata)
    if not image_only:
        _build_rename_map(renders_path, selected_files)
    store = RollbackStore()
    run_id = store.begin_run(slug, audio_path, renders_path, output_path)
    print(f"[INFO] Generated files will be saved in: {output_path}")
    print(f"[INFO] Recovery manifest created: rollback/{run_id}/manifest.json")
    try:
        print(f"\nSTARTING HMS MASTER PIPELINE: {slug.upper()} ({run_id})")
        analysis_result = run_step_0_audio_analysis(
            audio_path,
            slug,
            target_bpm=bpm,
            window_duration=duration,
            output_dir=output_path,
            full_song=full_song,
            hook_start_s=manual_hook_start,
        )
        if full_song and analysis_result:
            duration = analysis_result["duration"]
        if subtitle_path:
            hook_start = 0.0
            if not full_song:
                hook_file = output_path / f"{slug}_hooktimestamp.txt"
                hook_start = float(
                    hook_file.read_text(encoding="utf-8").splitlines()[0]
                )
            write_srt_sidecar(
                subtitle_path,
                output_path / f"{slug}_subtitles.srt",
                hook_start,
                duration,
            )
        if image_only:
            timeline_files = selected_files
        else:
            timeline_files = run_step_1_shot_renamer(
                renders_path,
                slug,
                rename_map_callback=lambda mapping, state: store.set_rename_map(
                    run_id, mapping, state
                ),
                selected_files=selected_files,
            )
        run_step_2_audio_trimmer(audio_path, slug, output_dir=output_path)
        run_step_3_sync_metadata(slug, output_path)
        xml_path = run_step_4_generate_davinci_xml(
            slug,
            renders_path,
            fps=24,
            total_duration=duration,
            output_dir=output_path,
            selected_files=timeline_files,
            full_song_video=full_song and not image_only,
        )
        beats_file = output_path / f"{slug}_thebeats.txt"
        marker_count = sum(bool(line.strip()) for line in beats_file.read_text(encoding="utf-8").splitlines())
        store.finish_run(run_id, "completed", marker_count=marker_count)
        otio_path = output_path / f"{slug}{OTIO_TIMELINE_SUFFIX}"
        print(f"[SUCCESS] COMPLETE PIPELINE FINISHED FOR: {slug}")
        print(f"[SUCCESS] Run {run_id} recorded; recovery data is in rollback/{run_id}.")
        print(f"Target OTIO (Recommended for Resolve v18.5+): {otio_path}")
        print(f"Target XML (Legacy FCP 7 fallback): {xml_path}")
        return xml_path
    except Exception as error:
        store.finish_run(run_id, "failed", error=str(error))
        print(f"[ERROR] Run {run_id} failed and is available for rollback.")
        raise


def verify_pipeline_outputs(
    slug: str,
    renders_dir: str | None = None,
    duration: float | None = None,
    output_dir: str | Path | None = None,
    image_only: bool = False,
    include_subtitles: bool = False,
) -> bool:
    """Check generated files and validate the existing XML without modifying them."""
    validate_slug(slug)
    if duration is not None:
        duration = _validate_duration(duration)
    output_dir = _resolve_output_dir(output_dir)
    master_wav = output_dir / f"{slug}{MASTER_AUDIO_SUFFIX}"
    if not master_wav.is_file():
        legacy_master_wav = output_dir / f"{slug}{LEGACY_MASTER_AUDIO_SUFFIX}"
        if legacy_master_wav.is_file():
            master_wav = legacy_master_wav
    hook_file = output_dir / f"{slug}_hooktimestamp.txt"
    required = [
        hook_file,
        output_dir / f"{slug}_thebeats.txt",
        master_wav,
        output_dir / f"{slug}_davinci_timeline.xml",
    ]
    subtitle_file = output_dir / f"{slug}_subtitles.srt"
    if include_subtitles:
        required.append(subtitle_file)
    missing = [path for path in required if not path.is_file()]
    if missing:
        raise FileNotFoundError(
            "Verify-only failed; required outputs are missing: "
            + ", ".join(str(path) for path in missing)
        )
    if renders_dir:
        renders_path = Path(renders_dir).resolve()
        if not renders_path.is_dir():
            raise NotADirectoryError(f"Renders folder does not exist: {renders_path}")
        expected_extensions = IMAGE_EXTENSIONS if image_only else VIDEO_EXTENSIONS
        if not any(
            path.is_file()
            and path.suffix.lower() in expected_extensions
            and (image_only or path.name.casefold().startswith("shot"))
            for path in renders_path.iterdir()
        ):
            media_type = "image" if image_only else "sequenced shot clips"
            raise FileNotFoundError(f"No {media_type} media found in {renders_path}")

    from hms_v31_patcher import verify_davinci_otio, verify_davinci_xml

    xml_path = output_dir / f"{slug}_davinci_timeline.xml"
    if not verify_davinci_xml(str(xml_path)):
        raise RuntimeError(f"Timeline verification failed: {xml_path}")

    otio_path = output_dir / f"{slug}{OTIO_TIMELINE_SUFFIX}"
    if otio_path.is_file():
        if not verify_davinci_otio(str(otio_path)):
            raise RuntimeError(f"OTIO timeline verification failed: {otio_path}")

    hook_lines = [
        line.strip()
        for line in hook_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(hook_lines) >= 3:
        expected_duration = _validate_duration(float(hook_lines[2]))
        xml_root = ET.parse(xml_path).getroot()
        xml_frames = int(xml_root.findtext("./sequence/duration", "0").strip())
        expected_frames = int(round(expected_duration * 24))
        if abs(xml_frames - expected_frames) > 1:
            raise RuntimeError(
                f"Timeline duration mismatch against {hook_file.name}: "
                f"expected ~{expected_frames} frames ({expected_duration:.3f}s), "
                f"found {xml_frames} frames."
            )

    if include_subtitles and not subtitle_file.is_file():
        raise FileNotFoundError(f"Missing generated subtitle sidecar: {subtitle_file}")
    print(f"[SUCCESS] Existing pipeline outputs verified: {slug}")
    return True


def parse_cli() -> argparse.Namespace:
    """Parse the command-line options shared by HMS launchers."""
    return build_argument_parser().parse_args()


def cli_bootstrap() -> argparse.Namespace:
    """Handle CLI actions before launching the GUI."""
    parser = build_argument_parser()
    args = parser.parse_args()
    if args.dry_run:
        print("[INFO] HMS DRY-RUN mode enabled.")
    try:
        handled = dispatch_cli(
            args,
            gui_factory=HMSMasterGUI,
            selftest_runner=run_selftest,
        )
    except Exception as error:
        parser.error(str(error))
    if handled:
        raise SystemExit(0)
    return args


# ==============================================================================
# TKINTER MASTER GUI
# ==============================================================================

class HMSMasterGUI(tk.Tk):
    def __init__(
        self,
        dry_run: bool = False,
        output_dir: str | Path | None = None,
        preferences_store: StudioPreferencesStore | None = None,
    ):
        super().__init__()
        self._prefs_store = preferences_store or StudioPreferencesStore()
        saved_prefs = self._prefs_store.load()
        self.initial_dry_run = dry_run
        if output_dir is not None:
            self.initial_output_dir = _resolve_output_dir(output_dir)
        elif saved_prefs.get("output_dir"):
            self.initial_output_dir = Path(saved_prefs["output_dir"])
        else:
            self.initial_output_dir = _resolve_output_dir(None)
        self.initial_renders_dir = (
            saved_prefs["renders_dir"]
            if saved_prefs.get("renders_dir")
            else str(Path("C:/renders").resolve())
        )
        self.initial_duration = str(saved_prefs.get("duration") or "40.0")
        self.initial_exclude_patterns = str(saved_prefs.get("exclude_patterns") or "")
        self._audio_selection_generation = 0
        self._bpm_estimation_pending = False
        self._pipeline_running = False
        self.title("HMS v3.19 - 337 West Productions")
        self.geometry("960x740")
        self.minsize(800, 580)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        icon_candidate = Path(__file__).resolve().parent / "337west_icon.ico"
        if icon_candidate.is_file():
            try:
                self.iconbitmap(default=str(icon_candidate))
            except tk.TclError:
                pass

        self.bg_color = "#1e1e1e"
        self.panel_color = "#252526"
        self.fg_color = "#d4d4d4"
        self.accent_color = "#007acc"
        self.btn_bg = "#333333"

        self.configure(bg=self.bg_color)
        self._setup_styles()
        self._create_widgets()

        if os.environ.get("HMS_DISABLE_GUI_REDIRECT") != "1":
            sys.stdout = SafeLogRedirector(self.console_text, sys.__stdout__)
            sys.stderr = SafeLogRedirector(self.console_text, sys.__stderr__)

        print("[INFO] HMS v3.19 Hook Video Console ready (24.0 fps | OTIO + FCP 7 XML | 24-bit PCM).")

    def _setup_styles(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TLabel", background=self.bg_color, foreground=self.fg_color, font=("Consolas", 10))
        style.configure("TButton", font=("Consolas", 10, "bold"), padding=4)
        style.configure("Header.TLabel", font=("Consolas", 12, "bold"), foreground=self.accent_color)

    def _create_widgets(self):
        header = ttk.Label(self, text="HMS v3.19 :: HOOK VIDEO CONSOLE", style="Header.TLabel")
        header.pack(pady=(12, 6))

        param_frame = tk.LabelFrame(self, text=" Project Configuration ", bg=self.bg_color, fg=self.accent_color, font=("Consolas", 10, "bold"))
        param_frame.pack(fill="x", padx=15, pady=6)

        tk.Label(param_frame, text="Master Audio:", bg=self.bg_color, fg=self.fg_color, font=("Consolas", 9)).grid(row=0, column=0, sticky="w", padx=8, pady=4)
        self.audio_var = tk.StringVar(value="")
        self.audio_entry = tk.Entry(param_frame, textvariable=self.audio_var, width=65, bg=self.panel_color, fg=self.fg_color, insertbackground=self.fg_color)
        self.audio_entry.grid(row=0, column=1, padx=4, pady=4)
        tk.Button(param_frame, text="Browse Audio", command=self._browse_audio, bg=self.btn_bg, fg=self.fg_color).grid(row=0, column=2, padx=6, pady=4)

        tk.Label(param_frame, text="Renders Dir:", bg=self.bg_color, fg=self.fg_color, font=("Consolas", 9)).grid(row=1, column=0, sticky="w", padx=8, pady=4)
        self.renders_var = tk.StringVar(value=self.initial_renders_dir)
        self.renders_entry = tk.Entry(param_frame, textvariable=self.renders_var, width=65, bg=self.panel_color, fg=self.fg_color, insertbackground=self.fg_color)
        self.renders_entry.grid(row=1, column=1, padx=4, pady=4)
        tk.Button(param_frame, text="Browse Folder", command=self._browse_renders, bg=self.btn_bg, fg=self.fg_color).grid(row=1, column=2, padx=6, pady=4)

        tk.Label(param_frame, text="Output Dir:", bg=self.bg_color, fg=self.fg_color, font=("Consolas", 9)).grid(row=2, column=0, sticky="w", padx=8, pady=4)
        self.output_var = tk.StringVar(value=str(self.initial_output_dir))
        self.output_entry = tk.Entry(param_frame, textvariable=self.output_var, width=65, bg=self.panel_color, fg=self.fg_color, insertbackground=self.fg_color)
        self.output_entry.grid(row=2, column=1, padx=4, pady=4)
        tk.Button(param_frame, text="Browse Folder", command=self._browse_output, bg=self.btn_bg, fg=self.fg_color).grid(row=2, column=2, padx=6, pady=4)

        tk.Label(
            param_frame,
            text="Include Clips:",
            bg=self.bg_color,
            fg=self.fg_color,
            font=("Consolas", 9),
        ).grid(row=3, column=0, sticky="w", padx=8, pady=4)
        self.include_var = tk.StringVar(value="")
        tk.Entry(
            param_frame,
            textvariable=self.include_var,
            width=65,
            bg=self.panel_color,
            fg=self.fg_color,
            insertbackground=self.fg_color,
        ).grid(row=3, column=1, padx=4, pady=4)
        tk.Button(
            param_frame,
            text="Choose Files",
            bg=self.btn_bg,
            fg=self.fg_color,
            command=self._choose_render_clips,
        ).grid(row=3, column=2, sticky="w", padx=6, pady=4)

        tk.Label(
            param_frame,
            text="Exclude Clips:",
            bg=self.bg_color,
            fg=self.fg_color,
            font=("Consolas", 9),
        ).grid(row=4, column=0, sticky="w", padx=8, pady=4)
        self.exclude_var = tk.StringVar(value=self.initial_exclude_patterns)
        tk.Entry(
            param_frame,
            textvariable=self.exclude_var,
            width=65,
            bg=self.panel_color,
            fg=self.fg_color,
            insertbackground=self.fg_color,
        ).grid(row=4, column=1, padx=4, pady=4)
        tk.Label(
            param_frame,
            text="Optional; excluded files are never renamed",
            bg=self.bg_color,
            fg="#aaaaaa",
            font=("Consolas", 8),
        ).grid(row=4, column=2, sticky="w", padx=6, pady=4)

        self.media_mode_var = tk.StringVar(value="Standard Hook Video")
        self.image_duration_var = tk.StringVar(value="Hook")
        self.subtitles_var = tk.BooleanVar(value=False)
        self.subtitle_var = tk.StringVar(value="")

        meta_subframe = tk.Frame(param_frame, bg=self.bg_color)
        meta_subframe.grid(row=5, column=0, columnspan=3, sticky="w", padx=8, pady=6)

        tk.Label(meta_subframe, text="Track Slug:", bg=self.bg_color, fg=self.fg_color, font=("Consolas", 9)).pack(side="left")
        self.slug_var = tk.StringVar(value="paper_dolls")
        tk.Entry(meta_subframe, textvariable=self.slug_var, width=18, bg=self.panel_color, fg=self.fg_color).pack(side="left", padx=(4, 16))

        tk.Label(meta_subframe, text="Target BPM:", bg=self.bg_color, fg=self.fg_color, font=("Consolas", 9)).pack(side="left")
        self.bpm_var = tk.StringVar(value="170.0")
        self.bpm_entry = tk.Entry(
            meta_subframe,
            textvariable=self.bpm_var,
            width=8,
            bg=self.panel_color,
            fg=self.fg_color,
        )
        self.bpm_entry.pack(side="left", padx=(4, 16))

        tk.Label(meta_subframe, text="Duration (s):", bg=self.bg_color, fg=self.fg_color, font=("Consolas", 9)).pack(side="left")
        self.duration_var = tk.StringVar(value=self.initial_duration)
        tk.Entry(meta_subframe, textvariable=self.duration_var, width=8, bg=self.panel_color, fg=self.fg_color).pack(side="left", padx=(4, 16))

        tk.Label(meta_subframe, text="Hook Start (s):", bg=self.bg_color, fg=self.fg_color, font=("Consolas", 9)).pack(side="left")
        self.hook_start_var = tk.StringVar(value="")
        tk.Entry(meta_subframe, textvariable=self.hook_start_var, width=8, bg=self.panel_color, fg=self.fg_color).pack(side="left", padx=(4, 4))
        tk.Label(meta_subframe, text="(blank=Auto)", bg=self.bg_color, fg="#aaaaaa", font=("Consolas", 8)).pack(side="left")

        ctrl_frame = tk.LabelFrame(self, text=" Pipeline Execution ", bg=self.bg_color, fg=self.accent_color, font=("Consolas", 10, "bold"))
        ctrl_frame.pack(fill="x", padx=15, pady=6)

        self.run_all_btn = tk.Button(ctrl_frame, text="RUN COMPLETE PIPELINE (Steps 0 -> 4)", bg=self.accent_color, fg="white", font=("Consolas", 11, "bold"), command=self._start_complete_pipeline)
        self.run_all_btn.pack(fill="x", padx=8, pady=6)

        step_row = tk.Frame(ctrl_frame, bg=self.bg_color)
        step_row.pack(fill="x", padx=8, pady=(0, 6))

        self.step_0_btn = tk.Button(
            step_row,
            text="Step 0 (RMS/Beats)",
            bg=self.btn_bg,
            fg=self.fg_color,
            command=lambda: self._run_step_async(0),
        )
        self.step_0_btn.pack(side="left", expand=True, fill="x", padx=2)
        self.step_1_btn = tk.Button(step_row, text="Step 1 (Renamer)", bg=self.btn_bg, fg=self.fg_color, command=lambda: self._run_step_async(1))
        self.step_1_btn.pack(side="left", expand=True, fill="x", padx=2)
        self.step_2_btn = tk.Button(step_row, text="Step 2 (Trimmer)", bg=self.btn_bg, fg=self.fg_color, command=lambda: self._run_step_async(2))
        self.step_2_btn.pack(side="left", expand=True, fill="x", padx=2)
        self.step_3_btn = tk.Button(step_row, text="Step 3 (Sync)", bg=self.btn_bg, fg=self.fg_color, command=lambda: self._run_step_async(3))
        self.step_3_btn.pack(side="left", expand=True, fill="x", padx=2)
        self.step_4_btn = tk.Button(step_row, text="Step 4 (FCP7 XML)", bg=self.btn_bg, fg=self.fg_color, command=lambda: self._run_step_async(4))
        self.step_4_btn.pack(side="left", expand=True, fill="x", padx=2)

        safety_row = tk.Frame(ctrl_frame, bg=self.bg_color)
        safety_row.pack(fill="x", padx=8, pady=(0, 6))

        self.dry_run_var = tk.BooleanVar(value=self.initial_dry_run)
        tk.Checkbutton(
            safety_row,
            text="DRY RUN",
            variable=self.dry_run_var,
            bg=self.bg_color,
            fg=self.fg_color,
            selectcolor=self.panel_color,
            activebackground=self.bg_color,
            activeforeground=self.fg_color,
        ).pack(side="left", padx=4)
        tk.Button(
            safety_row,
            text="LIST RUNS",
            bg=self.btn_bg,
            fg=self.fg_color,
            command=self._list_runs_gui,
        ).pack(side="left", padx=4)
        self.rollback_btn = tk.Button(
            safety_row,
            text="ROLLBACK LAST RUN",
            bg="#9c2b2e",
            fg="white",
            command=self._rollback_last_run_gui,
        )
        self.rollback_btn.pack(side="left", padx=4)
        self.restore_btn = tk.Button(
            safety_row,
            text="RESTORE RUN",
            bg="#715500",
            fg="white",
            command=self._restore_run_gui,
        )
        self.restore_btn.pack(side="left", padx=4)

        verify_row = tk.Frame(ctrl_frame, bg=self.bg_color)
        verify_row.pack(fill="x", padx=8, pady=(0, 6))
        self.verify_btn = tk.Button(
            verify_row,
            text="VERIFY ONLY",
            bg=self.btn_bg,
            fg=self.fg_color,
            command=self._verify_only_async,
        )
        self.verify_btn.pack(side="left", expand=True, fill="x", padx=2)

        self._action_buttons = [
            self.step_1_btn,
            self.step_2_btn,
            self.step_3_btn,
            self.step_4_btn,
            self.rollback_btn,
            self.restore_btn,
            self.verify_btn,
        ]

        console_frame = tk.LabelFrame(self, text=" Diagnostic Stream (SafeLogRedirector) ", bg=self.bg_color, fg=self.accent_color, font=("Consolas", 10, "bold"))
        console_frame.pack(fill="both", expand=True, padx=15, pady=(6, 12))

        self.console_text = scrolledtext.ScrolledText(console_frame, bg="#121212", fg="#00ff66", insertbackground="#00ff66", font=("Consolas", 9))
        self.console_text.pack(fill="both", expand=True, padx=6, pady=6)

    def _browse_audio(self):
        file_path = filedialog.askopenfilename(filetypes=[("Audio Files", "*.wav;*.flac;*.mp3;*.ogg"), ("All Files", "*.*")])
        if file_path:
            self.audio_var.set(file_path)
            derived_slug = derive_slug_from_audio(file_path)
            self.slug_var.set(derived_slug)
            print(f"[INFO] Audio source selected: {Path(file_path).name} (Derived slug: '{derived_slug}')")
            self._audio_selection_generation += 1
            generation = self._audio_selection_generation
            self._bpm_estimation_pending = True
            self.bpm_var.set(f"{DEFAULT_TARGET_BPM:.1f}")
            self.bpm_entry.configure(state="disabled")
            self._refresh_bpm_dependent_controls()
            print("[INFO] Estimating BPM for the newly selected audio...")
            threading.Thread(
                target=self._estimate_bpm_worker,
                args=(file_path, generation),
                daemon=True,
            ).start()

    def _browse_subtitles(self) -> None:
        file_path = filedialog.askopenfilename(
            title="Select timed subtitle file",
            filetypes=[("SubRip subtitles", "*.srt"), ("All Files", "*.*")],
        )
        if file_path:
            self.subtitle_var.set(file_path)
            self.subtitles_var.set(True)
            print(f"[INFO] SRT subtitles selected: {Path(file_path).name}")

    def _estimate_bpm_worker(self, audio_path: str, generation: int) -> None:
        try:
            tempo = estimate_audio_bpm(audio_path)
            error_message = None
        except Exception as error:
            tempo = DEFAULT_TARGET_BPM
            error_message = str(error)
        try:
            self.after(
                0,
                self._apply_bpm_estimate,
                audio_path,
                generation,
                tempo,
                error_message,
            )
        except tk.TclError:
            return

    def _apply_bpm_estimate(
        self,
        audio_path: str,
        generation: int,
        tempo: float,
        error_message: str | None,
    ) -> None:
        if generation != self._audio_selection_generation:
            return
        if Path(self.audio_var.get()).expanduser().resolve() != Path(audio_path).expanduser().resolve():
            return
        self.bpm_var.set(f"{tempo:.2f}")
        self.bpm_entry.configure(state="normal")
        self._bpm_estimation_pending = False
        self._refresh_bpm_dependent_controls()
        if error_message:
            print(
                f"[WARN] BPM estimation failed for {Path(audio_path).name}: "
                f"{error_message}. Using default {DEFAULT_TARGET_BPM:.1f} BPM; "
                "please verify or edit the Target BPM."
            )
        else:
            print(f"[SUCCESS] Estimated Target BPM for this audio: {tempo:.2f}.")

    def _refresh_bpm_dependent_controls(self) -> None:
        estimating = self.__dict__.get("_bpm_estimation_pending", False)
        running = self.__dict__.get("_pipeline_running", False)
        run_all_btn = self.__dict__.get("run_all_btn")
        step_0_btn = self.__dict__.get("step_0_btn")
        if run_all_btn is not None:
            run_all_btn.config(
                state="disabled" if estimating or running else "normal"
            )
        if step_0_btn is not None:
            step_0_btn.config(
                state="disabled" if estimating or running else "normal"
            )
        for button in self.__dict__.get("_action_buttons", ()):
            button.config(state="disabled" if running else "normal")

    def _snapshot_form_state(self) -> dict:
        """Read all Tkinter form variables on the main thread before spawning workers."""
        media_mode_var = self.__dict__.get("media_mode_var")
        duration_mode_var = self.__dict__.get("image_duration_var")
        subtitles_var = self.__dict__.get("subtitles_var")
        subtitle_var = self.__dict__.get("subtitle_var")
        dry_run_var = self.__dict__.get("dry_run_var")
        output_var = self.__dict__.get("output_var")
        include_var = self.__dict__.get("include_var")
        exclude_var = self.__dict__.get("exclude_var")
        hook_start_var = self.__dict__.get("hook_start_var")
        return {
            "audio_path": self.audio_var.get().strip(),
            "renders_path": self.renders_var.get().strip(),
            "output_dir": output_var.get().strip() if output_var is not None else "",
            "slug": self.slug_var.get().strip(),
            "bpm": self.bpm_var.get().strip(),
            "duration": self.duration_var.get().strip(),
            "hook_start": hook_start_var.get().strip() if hook_start_var is not None else "",
            "dry_run": bool(dry_run_var.get()) if dry_run_var is not None else False,
            "include_patterns": parse_file_patterns(include_var.get()) if include_var is not None else [],
            "exclude_patterns": parse_file_patterns(exclude_var.get()) if exclude_var is not None else [],
            "image_only": (
                media_mode_var is not None
                and media_mode_var.get() == "Image-only Lyric Video"
            ),
            "full_song": (
                duration_mode_var is not None
                and duration_mode_var.get() == "Full song"
            ),
            "include_subtitles": bool(subtitles_var.get()) if subtitles_var is not None else False,
            "subtitle_path": subtitle_var.get().strip() if subtitle_var is not None else "",
        }

    def _persist_preferences(self) -> None:
        store = self.__dict__.get("_prefs_store")
        if store is None:
            return
        try:
            store.save(
                {
                    "renders_dir": self.renders_var.get().strip(),
                    "output_dir": self.output_var.get().strip(),
                    "duration": self.duration_var.get().strip(),
                    "exclude_patterns": self.exclude_var.get().strip(),
                }
            )
        except Exception as exc:
            logger.warning("Unable to persist Tkinter preferences: %s", exc)

    def _on_close(self) -> None:
        self._persist_preferences()
        self.destroy()

    def _browse_renders(self):
        folder_path = filedialog.askdirectory(
            initialdir=self.renders_var.get() or str(Path.cwd())
        )
        if folder_path:
            render_root = Path(folder_path).expanduser().resolve()
            self.renders_var.set(str(render_root))
            self.include_var.set("")
            self._persist_preferences()
            print(f"[INFO] Renders directory selected: {render_root}")
            self._choose_render_clips(render_root)

    def _choose_render_clips(self, renders_dir: str | Path | None = None) -> None:
        render_root = Path(
            renders_dir or self.renders_var.get().strip()
        ).expanduser().resolve()
        if not render_root.is_dir():
            print(f"[ERROR] Renders folder does not exist: {render_root}")
            return
        mode_var = self.__dict__.get("media_mode_var")
        image_mode = mode_var is not None and mode_var.get() == "Image-only Lyric Video"
        selected_paths = filedialog.askopenfilenames(
            title="Select still images to include" if image_mode else "Select video clips to include",
            initialdir=str(render_root),
            filetypes=[
                ("Still images", "*.jpg *.jpeg *.png")
                if image_mode
                else ("Video clips", "*.mp4 *.mov *.mkv"),
                ("All files", "*.*"),
            ],
        )
        if not selected_paths:
            return

        selected_files = [Path(path).expanduser().resolve() for path in selected_paths]
        invalid_files = [
            path
            for path in selected_files
            if path.parent != render_root
            or path.suffix.lower()
            not in (IMAGE_EXTENSIONS if image_mode else VIDEO_EXTENSIONS)
            or not path.is_file()
        ]
        if invalid_files:
            print(
                "[ERROR] Select only supported media files directly inside the chosen renders folder: "
                + ", ".join(str(path) for path in invalid_files)
            )
            return

        self.include_var.set(", ".join(path.name for path in selected_files))
        print(
            f"[INFO] Selected {len(selected_files)} render file(s) for inclusion: "
            + ", ".join(path.name for path in selected_files)
        )

    def _browse_output(self):
        folder_path = filedialog.askdirectory(
            initialdir=self.output_var.get() or str(Path.cwd())
        )
        if folder_path:
            self.output_var.set(folder_path)
            self._persist_preferences()
            print(f"[INFO] Output directory selected: {folder_path}")

    def _start_complete_pipeline(self):
        if self.__dict__.get("_bpm_estimation_pending", False):
            print("[WARN] Wait for BPM estimation to finish before starting the pipeline.")
            return
        if self.__dict__.get("_pipeline_running", False):
            print("[WARN] Another HMS operation is already running.")
            return
        self._pipeline_running = True
        self._refresh_bpm_dependent_controls()
        snapshot = self._snapshot_form_state()
        threading.Thread(
            target=self._execute_pipeline_worker,
            args=(
                snapshot["dry_run"],
                snapshot["output_dir"],
                snapshot["include_patterns"],
                snapshot["exclude_patterns"],
                snapshot,
            ),
            daemon=True,
        ).start()

    def _execute_pipeline_worker(
        self,
        dry_run: bool = False,
        output_dir: str | None = None,
        include_patterns: Sequence[str] | None = None,
        exclude_patterns: Sequence[str] | None = None,
        config: dict | None = None,
    ):
        set_dry_run(dry_run)
        try:
            if self.__dict__.get("_bpm_estimation_pending", False):
                print("[WARN] Pipeline cancelled because BPM estimation is still in progress.")
                return
            state = config if config is not None else self._snapshot_form_state()
            audio_path = state["audio_path"]
            renders_path = state["renders_path"]
            slug = state["slug"]
            bpm = _validate_bpm(state["bpm"])
            image_only = state["image_only"]
            full_song = state["full_song"]
            duration = (
                40.0
                if full_song
                else _validate_duration(state["duration"])
            )
            hook_start_s = _validate_optional_hook_start(state.get("hook_start"))

            if not audio_path:
                print("[ERROR] Please select a master audio file.")
                return

            subtitle_path = None
            if state["include_subtitles"]:
                if not state["subtitle_path"]:
                    raise ValueError(
                        "Choose an SRT subtitle file or turn off Include SRT subtitles."
                    )
                subtitle_path = state["subtitle_path"]

            xml_path = execute_pipeline(
                audio_path,
                renders_path,
                slug,
                bpm,
                duration,
                dry_run=dry_run,
                output_dir=output_dir,
                include_patterns=include_patterns,
                exclude_patterns=exclude_patterns,
                image_only=image_only,
                full_song=full_song,
                subtitle_path=subtitle_path,
                hook_start_s=hook_start_s,
            )
            if xml_path:
                otio_hint = Path(xml_path).with_suffix(".otio").name
                print(
                    f"Ready for DaVinci Resolve import (Ctrl + Shift + I): "
                    f"import {otio_hint} for native 2.0 Stereo A1 + ruler markers "
                    f"(or {Path(xml_path).name} for legacy FCP 7 XML)."
                )
                if subtitle_path:
                    print(
                        "Import the generated _subtitles.srt as a separate subtitle "
                        "track in Resolve; subtitles are not embedded in FCP 7 XML."
                    )

        except Exception as e:
            print(f"[ERROR] Pipeline failed: {str(e)}")
            print(traceback.format_exc())
        finally:
            run_all_btn = self.__dict__.get("run_all_btn")
            if run_all_btn is not None:
                try:
                    run_all_btn.after(0, self._complete_pipeline_ui)
                except tk.TclError:
                    pass

    def _complete_pipeline_ui(self) -> None:
        self._pipeline_running = False
        self._refresh_bpm_dependent_controls()

    def _run_step_async(self, step_idx):
        if step_idx == 0 and self.__dict__.get("_bpm_estimation_pending", False):
            print("[WARN] Wait for BPM estimation to finish before running Step 0.")
            return
        if self.__dict__.get("_pipeline_running", False):
            print("[WARN] Another HMS operation is already running.")
            return
        self._pipeline_running = True
        self._refresh_bpm_dependent_controls()
        snapshot = self._snapshot_form_state()
        threading.Thread(
            target=self._step_worker,
            args=(
                step_idx,
                snapshot["dry_run"],
                snapshot["output_dir"],
                snapshot["include_patterns"],
                snapshot["exclude_patterns"],
                snapshot,
            ),
            daemon=True,
        ).start()

    def _step_worker(
        self,
        step_idx,
        dry_run: bool = False,
        output_dir: str | None = None,
        include_patterns: Sequence[str] | None = None,
        exclude_patterns: Sequence[str] | None = None,
        config: dict | None = None,
    ):
        try:
            if step_idx == 0 and self.__dict__.get("_bpm_estimation_pending", False):
                print("[WARN] Step 0 cancelled because BPM estimation is still in progress.")
                return
            set_dry_run(dry_run)
            state = config if config is not None else self._snapshot_form_state()
            audio_path = state["audio_path"]
            renders_path = state["renders_path"]
            slug = state["slug"]
            image_only = state["image_only"]
            full_song = state["full_song"]
            if step_idx == 0:
                if not audio_path:
                    raise ValueError("Please select a master audio file.")
                bpm = _validate_bpm(state["bpm"])
                duration = (
                    math.floor(_validate_duration(probe_media(audio_path)["duration"]) * 1000) / 1000
                    if full_song
                    else _validate_duration(state["duration"])
                )
                run_step_0_audio_analysis(
                    audio_path,
                    slug,
                    target_bpm=bpm,
                    window_duration=duration,
                    dry_run=dry_run,
                    output_dir=output_dir,
                    full_song=full_song,
                    hook_start_s=_validate_optional_hook_start(state.get("hook_start")),
                )
            elif step_idx == 1:
                if image_only:
                    raise ValueError(
                        "Image-only mode preserves source image filenames; use the complete pipeline."
                    )
                selected_files = select_render_files(
                    renders_path, include_patterns, exclude_patterns
                )
                run_step_1_shot_renamer(
                    renders_path,
                    slug,
                    dry_run=dry_run,
                    selected_files=selected_files,
                )
            elif step_idx == 2:
                if not audio_path:
                    raise ValueError("Please select a master audio file.")
                run_step_2_audio_trimmer(audio_path, slug, dry_run=dry_run, output_dir=output_dir)
            elif step_idx == 3:
                run_step_3_sync_metadata(slug, output_dir)
            elif step_idx == 4:
                extensions = IMAGE_EXTENSIONS if image_only else VIDEO_EXTENSIONS
                selected_files = select_render_files(
                    renders_path, include_patterns, exclude_patterns, extensions
                )
                if full_song:
                    hook_file = _resolve_output_dir(output_dir) / f"{slug}_hooktimestamp.txt"
                    duration = _validate_duration(
                        float(hook_file.read_text(encoding="utf-8").splitlines()[2])
                    )
                else:
                    duration = _validate_duration(state["duration"])
                run_step_4_generate_davinci_xml(
                    slug,
                    renders_path,
                    fps=24,
                    total_duration=duration,
                    dry_run=dry_run,
                    output_dir=output_dir,
                    selected_files=selected_files,
                    full_song_video=full_song and not image_only,
                )
        except Exception as e:
            print(f"[ERROR] Step {step_idx} execution error: {str(e)}")
            print(traceback.format_exc())
        finally:
            run_all_btn = self.__dict__.get("run_all_btn")
            if run_all_btn is not None:
                try:
                    run_all_btn.after(0, self._complete_pipeline_ui)
                except tk.TclError:
                    pass

    def _verify_only_async(self):
        if self.__dict__.get("_pipeline_running", False):
            print("[WARN] Another HMS operation is already running.")
            return
        self._pipeline_running = True
        self._refresh_bpm_dependent_controls()
        snapshot = self._snapshot_form_state()
        threading.Thread(
            target=self._verify_only_worker,
            args=(
                snapshot["slug"],
                snapshot["renders_path"],
                "" if snapshot["full_song"] else snapshot["duration"],
                snapshot["output_dir"],
                snapshot["image_only"],
                snapshot["include_subtitles"],
            ),
            daemon=True,
        ).start()

    def _verify_only_worker(
        self,
        slug: str,
        renders_dir: str,
        duration: str,
        output_dir: str,
        image_only: bool = False,
        include_subtitles: bool = False,
    ):
        try:
            parsed_duration = float(duration) if duration else None
            verify_pipeline_outputs(
                slug,
                renders_dir,
                parsed_duration,
                output_dir,
                image_only,
                include_subtitles,
            )
        except Exception as error:
            print(f"[ERROR] Verify-only failed: {error}")
            print(traceback.format_exc())
        finally:
            run_all_btn = self.__dict__.get("run_all_btn")
            if run_all_btn is not None:
                try:
                    run_all_btn.after(0, self._complete_pipeline_ui)
                except tk.TclError:
                    pass

    def _list_runs_gui(self):
        try:
            runs = ManifestStore().list_runs()
            if not runs:
                messagebox.showinfo("HMS", "No snapshots found.", parent=self)
                return
            report = [
                f"{run['run_id']}  |  {run.get('slug', '')}  |  "
                f"{run.get('timestamp', '')}  |  {run.get('status', '')}"
                for run in runs
            ]
            messagebox.showinfo(
                "Snapshot History", "\n".join(report), parent=self
            )
        except Exception as error:
            messagebox.showerror("Error", str(error), parent=self)

    def _rollback_last_run_gui(self):
        if self.__dict__.get("_pipeline_running", False):
            print("[WARN] Wait for the current HMS operation to finish before rolling back.")
            return
        if not messagebox.askyesno("Rollback last run", "Restore the most recent completed or failed run?"):
            return
        self._pipeline_running = True
        self._refresh_bpm_dependent_controls()
        threading.Thread(target=self._recovery_worker, args=(None,), daemon=True).start()

    def _restore_run_gui(self):
        if self.__dict__.get("_pipeline_running", False):
            print("[WARN] Wait for the current HMS operation to finish before restoring.")
            return
        run_id = simpledialog.askstring(
            "Restore run",
            "Enter a run ID (for example, run_003):",
            parent=self,
        )
        if not run_id:
            return
        if not messagebox.askyesno("Restore run", f"Restore {run_id} and undo its renames and outputs?"):
            return
        self._pipeline_running = True
        self._refresh_bpm_dependent_controls()
        threading.Thread(target=self._recovery_worker, args=(run_id,), daemon=True).start()

    def _recovery_worker(self, run_id):
        try:
            store = RollbackStore()
            manifest = store.rollback_last_run() if run_id is None else store.restore_run(run_id)
            print(f"[SUCCESS] Restored run {manifest['run_id']}.")
        except Exception as error:
            print(f"[ERROR] Restore failed: {error}")
            print(traceback.format_exc())
        finally:
            run_all_btn = self.__dict__.get("run_all_btn")
            if run_all_btn is not None:
                try:
                    run_all_btn.after(0, self._complete_pipeline_ui)
                except tk.TclError:
                    pass


def run_selftest() -> bool:
    """Run isolated self-tests for HMS core pipeline steps, clamping, and XML/OTIO output."""
    from unittest.mock import patch
    from hms_v31_patcher import verify_davinci_otio, verify_davinci_xml

    try:
        assert derive_slug_from_audio("C:\\audio\\Project_Master.wav") == "project"
        assert derive_slug_from_audio("C:\\audio\\_master.wav") == "track"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            out_dir = root / "output"
            renders = root / "renders"
            out_dir.mkdir()
            renders.mkdir()

            # 1. Verify end-of-track RMS window clamps cleanly and Step 2 trims without short-read.
            sr = 22050
            audio_len_s = 10.0
            samples = np.zeros((int(audio_len_s * sr), 2), dtype=np.float32)
            # Place highest energy in the final 4 seconds.
            t = np.linspace(0, 4.0, int(4.0 * sr), endpoint=False, dtype=np.float32)
            tone = 0.5 * np.sin(2.0 * np.pi * 220.0 * t)
            samples[-len(tone) :, 0] = tone
            samples[-len(tone) :, 1] = tone
            audio_wav = root / "end_heavy.wav"
            sf.write(str(audio_wav), samples, samplerate=sr, subtype="PCM_24")

            analysis = run_step_0_audio_analysis(
                str(audio_wav),
                "demo",
                target_bpm=120.0,
                window_duration=4.0,
                output_dir=out_dir,
            )
            assert analysis["hook_start_s"] + 4.0 <= audio_len_s + 1e-6
            assert analysis["hook_mode"] == "auto_rms"
            trimmed = run_step_2_audio_trimmer(str(audio_wav), "demo", output_dir=out_dir)
            assert trimmed.is_file() and trimmed.stat().st_size > 44

            # 1b. Verify waveform analysis & manual hook start override + bounds rejection.
            waveform = analyze_audio_waveform(str(audio_wav), window_duration=4.0, num_bins=64)
            assert len(waveform["peaks"]) == 64 and len(waveform["rms"]) == 64
            assert abs(waveform["auto_hook_start_s"] - analysis["hook_start_s"]) <= 0.002
            manual = run_step_0_audio_analysis(
                str(audio_wav),
                "demo_manual",
                target_bpm=120.0,
                window_duration=4.0,
                output_dir=out_dir,
                hook_start_s=1.25,
            )
            assert manual["hook_mode"] == "manual" and abs(manual["hook_start_s"] - 1.25) < 1e-6
            try:
                run_step_0_audio_analysis(
                    str(audio_wav),
                    "demo_oob",
                    target_bpm=120.0,
                    window_duration=4.0,
                    output_dir=out_dir,
                    hook_start_s=8.5,
                )
                raise AssertionError("Expected out-of-bounds manual hook start to fail")
            except ValueError:
                pass

            # 2. Verify unsupported .m4a extension is rejected before any mutation.
            fake_m4a = root / "song.m4a"
            fake_m4a.write_bytes(b"not-a-wav")
            try:
                _validate_audio_analysis_size(fake_m4a)
                raise AssertionError("Expected .m4a to be rejected")
            except ValueError:
                pass

            # 3. Verify 60fps clip emits 24fps clipitem <out> matching clip duration.
            clip = renders / "shot1.mp4"
            clip.write_bytes(b"video")
            with patch(
                f"{__name__}.probe_media",
                side_effect=[
                    {
                        "has_audio": True,
                        "duration": 4.0,
                        "samplerate": sr,
                        "channels": 2,
                        "depth": 24,
                    },
                    {
                        "has_video": True,
                        "has_audio": False,
                        "duration": 4.0,
                        "width": 1920,
                        "height": 1080,
                        "fps": "60",
                        "samplerate": 48000,
                        "channels": 2,
                        "depth": 24,
                    },
                ],
            ):
                xml_path = run_step_4_generate_davinci_xml(
                    "demo",
                    str(renders),
                    fps=24,
                    total_duration=4.0,
                    output_dir=out_dir,
                    selected_files=[clip],
                )
            xml_root = ET.parse(xml_path).getroot()
            clip_el = xml_root.find("./sequence/media/video/track/clipitem")
            assert clip_el is not None
            assert clip_el.findtext("out") == "96"
            assert clip_el.findtext("./file/duration") == "240"
            assert verify_davinci_xml(str(xml_path)) is True
            otio_path = out_dir / f"demo{OTIO_TIMELINE_SUFFIX}"
            assert otio_path.is_file() and verify_davinci_otio(str(otio_path)) is True

        print("[SELFTEST] hms_master_gui: PASS")
        return True
    except Exception as exc:
        logger.exception("hms_master_gui selftest failed: %s", exc)
        print(f"[SELFTEST] hms_master_gui: FAIL ({exc})")
        return False


def main():
    arguments = cli_bootstrap()
    if not getattr(arguments, "tk", False):
        try:
            from hms_web_gui import launch_web_gui

            launch_web_gui(
                dry_run=arguments.dry_run,
                output_dir=arguments.output_dir,
            )
            return
        except (ImportError, FileNotFoundError) as exc:
            logger.warning("Web-DAW GUI unavailable (%s); falling back to Tkinter GUI.", exc)
            print(f"[WARN] Web-DAW GUI unavailable ({exc}); launching classic Tkinter GUI.")
    app = HMSMasterGUI(
        dry_run=arguments.dry_run,
        output_dir=arguments.output_dir,
    )
    app.mainloop()


if __name__ == "__main__":
    main()
