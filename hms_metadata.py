"""Strict ffprobe-based media metadata utilities for HMS."""

import json
import logging
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

logger = logging.getLogger(__name__)
FFPROBE_TIMEOUT_SECONDS = 30.0


def probe_media(path: str | Path, timeout: float = FFPROBE_TIMEOUT_SECONDS) -> dict:
    """Return validated stream metadata, raising errors for invalid or unreadable media."""
    media_path = Path(path)
    if not media_path.is_file():
        raise FileNotFoundError(f"Media file not found: {media_path}")
    if media_path.stat().st_size <= 0:
        raise ValueError(f"Media file is empty (0 bytes): {media_path}")

    command = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(media_path),
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            "ffprobe executable was not found on PATH. Install FFmpeg/ffprobe and ensure it is available on PATH."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(
            f"ffprobe timed out after {timeout:.0f}s while probing {media_path}."
        ) from exc
    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)

    def as_float(value, default):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def as_int(value, default):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    duration = as_float(data.get("format", {}).get("duration"), 0.0)
    if duration <= 0 and video:
        duration = as_float(video.get("duration"), 0.0)
    if duration <= 0 and audio:
        duration = as_float(audio.get("duration"), 0.0)

    width = as_int(video.get("width"), 0) if video else 0
    height = as_int(video.get("height"), 0) if video else 0
    video_fps = None
    if video:
        if width <= 0 or height <= 0:
            raise ValueError(f"ffprobe did not report valid video dimensions for {media_path}.")
        for candidate in (video.get("avg_frame_rate"), video.get("r_frame_rate")):
            if not candidate:
                continue
            try:
                if Fraction(str(candidate)) > 0:
                    video_fps = str(candidate)
                    break
            except (ValueError, ZeroDivisionError):
                continue
        if video_fps is None and media_path.suffix.lower() in {
            ".jpg",
            ".jpeg",
            ".png",
        }:
            video_fps = "24/1"
        if video_fps is None:
            raise ValueError(f"ffprobe did not report a valid video frame rate for {media_path}.")

    raw_samplerate = as_int(audio.get("sample_rate"), 44100) if audio else 44100
    samplerate = raw_samplerate if raw_samplerate > 0 else 44100
    raw_channels = as_int(audio.get("channels"), 2) if audio else 2
    channels = raw_channels if raw_channels > 0 else 2
    raw_depth = as_int(
        (audio or {}).get("bits_per_raw_sample")
        or (audio or {}).get("bits_per_sample"),
        24,
    )
    depth = raw_depth if raw_depth > 0 else 24

    return {
        "width": width,
        "height": height,
        "fps": video_fps,
        "has_video": video is not None,
        "has_audio": audio is not None,
        "samplerate": samplerate,
        "sample_rate": samplerate,
        "channels": channels,
        "depth": depth,
        "duration": duration if duration > 0 else 0.0,
        "audio_duration": (
            as_float(audio.get("duration"), duration) if audio else 0.0
        ),
    }


def safe_probe(path: str | Path) -> dict:
    """Log probe errors and return an empty, consistently shaped metadata record."""
    try:
        return probe_media(path)
    except Exception as error:
        logger.warning("Probe failed for %s: %s", path, error)
        print(f"[WARN] Probe failed for {path}: {error}")
        return {
            "width": 0,
            "height": 0,
            "fps": None,
            "has_video": False,
            "has_audio": False,
            "samplerate": 44100,
            "sample_rate": 44100,
            "channels": 2,
            "depth": 24,
            "duration": 0.0,
            "audio_duration": 0.0,
        }


def run_selftest() -> bool:
    """Run isolated self-tests for probe_media validation and fallback handling."""
    from unittest.mock import patch

    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing.wav"
            try:
                probe_media(missing)
                raise AssertionError("Expected FileNotFoundError for missing media")
            except FileNotFoundError:
                pass

            empty = root / "empty.wav"
            empty.write_bytes(b"")
            try:
                probe_media(empty)
                raise AssertionError("Expected ValueError for 0-byte media")
            except ValueError:
                pass

            sample = root / "clip.mp4"
            sample.write_bytes(b"fake-media")
            payload = json.dumps(
                {
                    "format": {"duration": "12.5"},
                    "streams": [
                        {
                            "codec_type": "video",
                            "width": 1920,
                            "height": 1080,
                            "avg_frame_rate": "30000/1001",
                        },
                        {
                            "codec_type": "audio",
                            "sample_rate": "48000",
                            "channels": 2,
                            "bits_per_sample": "0",
                        },
                    ],
                }
            )
            fake_completed = subprocess.CompletedProcess(
                args=["ffprobe"], returncode=0, stdout=payload, stderr=""
            )
            with patch("hms_metadata.subprocess.run", return_value=fake_completed):
                meta = probe_media(sample)
                assert meta["width"] == 1920 and meta["height"] == 1080
                assert meta["fps"] == "30000/1001"
                assert meta["depth"] == 24
                assert meta["samplerate"] == 48000

            with patch("hms_metadata.subprocess.run", side_effect=FileNotFoundError):
                try:
                    probe_media(sample)
                    raise AssertionError("Expected FileNotFoundError when ffprobe is absent")
                except FileNotFoundError as exc:
                    assert "ffprobe" in str(exc)

        print("[SELFTEST] hms_metadata: PASS")
        return True
    except Exception as exc:
        logger.exception("hms_metadata selftest failed: %s", exc)
        print(f"[SELFTEST] hms_metadata: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="HMS ffprobe metadata utilities")
    parser.add_argument(
        "--selftest", action="store_true", help="Run localized module self-tests"
    )
    parsed_args = parser.parse_args()
    if parsed_args.selftest:
        sys.exit(0 if run_selftest() else 1)
