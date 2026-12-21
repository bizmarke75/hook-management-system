"""PyWebView 337 West Web-DAW desktop shell and JS bridge for HMS."""

from __future__ import annotations

import base64
import inspect
import logging
import math
import os
import re
import secrets
import sys
import tempfile
import threading
import traceback
from collections import deque
from fractions import Fraction
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from hms_manifest import ManifestStore, StudioPreferencesStore
from hms_metadata import probe_media
from hms_safety import RollbackStore, set_dry_run

logger = logging.getLogger(__name__)

WEB_UI_FILENAME = "hms_web_ui.html"
ICON_FILENAME = "337west_icon.ico"
WINDOW_TITLE = "HMS v3.19 - 337 West Productions"
WINDOW_BG_HEX = "#090b10"


def configure_webview2_env() -> Path:
    """Configure a writable WebView2 user-data directory and dark-safe GPU flag."""
    local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home())
    cache_dir = Path(local_app_data) / "Hook Management System" / "WebView2Cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("WEBVIEW2_USER_DATA_FOLDER", str(cache_dir))
    os.environ.setdefault(
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
        "--disable-gpu-compositing",
    )
    return cache_dir


def resolve_asset_path(filename: str) -> Path | None:
    """Locate a bundled UI or icon asset across frozen (_MEIPASS) and source layouts."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / filename)
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / filename)
    candidates.append(Path(__file__).resolve().parent / filename)
    candidates.append(Path(sys.prefix) / "share" / "hook-management-system" / filename)
    candidates.append(Path.cwd() / filename)

    for candidate in candidates:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def _load_icon_data_url(icon_path: Path | None) -> str:
    """Return an inline base64 data URL for the 337 West icon badge, or empty string."""
    if icon_path is None or not icon_path.is_file():
        return ""
    try:
        raw = icon_path.read_bytes()
        if not raw:
            return ""
        encoded = base64.b64encode(raw).decode("ascii")
        return f"data:image/x-icon;base64,{encoded}"
    except OSError as exc:
        logger.warning("Unable to read icon asset %s: %s", icon_path, exc)
        return ""


class WebLogCapture:
    """Thread-safe stdout/stderr stream tee storing bounded diagnostic chunks."""

    def __init__(self, max_entries: int = 4000) -> None:
        self._lock = threading.Lock()
        self._entries: deque[tuple[int, str]] = deque(maxlen=max_entries)
        self._cursor = 0

    def append(self, message: str) -> None:
        """Record a non-empty log chunk with a monotonic cursor."""
        if not message:
            return
        with self._lock:
            self._cursor += 1
            self._entries.append((self._cursor, message))

    def read_since(self, cursor: int) -> tuple[list[str], int]:
        """Return all log chunks strictly newer than cursor along with the latest cursor."""
        with self._lock:
            items = [msg for seq, msg in self._entries if seq > cursor]
            return items, self._cursor

    def clear(self) -> int:
        """Clear buffered chunks while preserving the monotonic cursor."""
        with self._lock:
            self._entries.clear()
            return self._cursor


class _StreamTee:
    """Stream wrapper forwarding writes to both the original console and WebLogCapture."""

    def __init__(self, capture: WebLogCapture, original_stream: Any) -> None:
        self._capture = capture
        self._original = original_stream

    def write(self, message: str) -> int:
        if self._original is not None:
            self._original.write(message)
            self._original.flush()
        self._capture.append(message)
        return len(message)

    def flush(self) -> None:
        if self._original is not None:
            self._original.flush()


_AUDIO_MIME_TYPES = {
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
}

_RANGE_HEADER_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_CLIENT_DISCONNECT_WINERRORS = {10053, 10054}


class _QuietAudioHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that silences expected browser seek/abort disconnects."""

    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc_value, _ = sys.exc_info()
        if isinstance(
            exc_value,
            (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError),
        ):
            return
        if isinstance(exc_value, OSError) and getattr(exc_value, "winerror", None) in _CLIENT_DISCONNECT_WINERRORS:
            return
        logger.debug("Audio preview server error from %s: %s", client_address, exc_value)


class _LocalAudioPreviewServer:
    """Loopback-only HTTP byte-range server for auditioning the active audio file."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._token = secrets.token_urlsafe(16)
        self._audio_path: Path | None = None
        self._version = 0
        self._server: _QuietAudioHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _ensure_started(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])

        parent = self

        class _AudioHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def handle(self) -> None:
                try:
                    super().handle()
                except (
                    BrokenPipeError,
                    ConnectionResetError,
                    ConnectionAbortedError,
                    TimeoutError,
                ):
                    return
                except OSError as exc:
                    if getattr(exc, "winerror", None) in _CLIENT_DISCONNECT_WINERRORS:
                        return
                    raise

            def _serve(self, send_body: bool) -> None:
                self.close_connection = True
                parsed = urlparse(self.path)
                expected_path = f"/audio/{parent._token}"
                if parsed.path != expected_path:
                    self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
                    return

                with parent._lock:
                    audio_path = parent._audio_path

                if audio_path is None or not audio_path.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND, "No audio selected")
                    return

                try:
                    file_size = audio_path.stat().st_size
                except OSError:
                    self.send_error(HTTPStatus.NOT_FOUND, "Audio unreadable")
                    return

                mime_type = _AUDIO_MIME_TYPES.get(
                    audio_path.suffix.lower(), "application/octet-stream"
                )
                range_header = (self.headers.get("Range") or "").strip()
                start = 0
                end = max(0, file_size - 1)
                status = HTTPStatus.OK

                if range_header:
                    match = _RANGE_HEADER_RE.match(range_header)
                    if not match or file_size <= 0:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    raw_start, raw_end = match.groups()
                    if raw_start == "" and raw_end == "":
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if raw_start == "":
                        suffix_len = int(raw_end)
                        start = max(0, file_size - suffix_len)
                        end = file_size - 1
                    else:
                        start = int(raw_start)
                        end = int(raw_end) if raw_end else file_size - 1
                        end = min(end, file_size - 1)
                    if start >= file_size or start > end:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    status = HTTPStatus.PARTIAL_CONTENT

                content_length = (end - start + 1) if file_size > 0 else 0
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", mime_type)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Content-Length", str(content_length))
                    if status == HTTPStatus.PARTIAL_CONTENT:
                        self.send_header(
                            "Content-Range", f"bytes {start}-{end}/{file_size}"
                        )
                    self.end_headers()

                    if send_body and content_length > 0:
                        remaining = content_length
                        with open(audio_path, "rb") as handle:
                            handle.seek(start)
                            while remaining > 0:
                                chunk = handle.read(min(65536, remaining))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return

            def do_GET(self) -> None:
                self._serve(send_body=True)

            def do_HEAD(self) -> None:
                self._serve(send_body=False)

        server = _QuietAudioHTTPServer(("127.0.0.1", 0), _AudioHandler)
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.25},
            daemon=True,
        )
        thread.start()
        self._server = server
        self._thread = thread
        return int(server.server_address[1])

    def set_audio_path(self, audio_path: Path | None) -> str:
        """Bind the active audio file and return its local loopback preview URL."""
        with self._lock:
            self._audio_path = audio_path
            self._version += 1
            version = self._version
        if audio_path is None or not audio_path.is_file():
            return ""
        port = self._ensure_started()
        return f"http://127.0.0.1:{port}/audio/{self._token}?v={version}"

    def close(self) -> None:
        """Shut down the loopback audio preview server cleanly."""
        server = self._server
        self._server = None
        self._thread = None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except OSError:
                pass


def _format_fps_display(fps_value: Any) -> str:
    """Format an ffprobe rational or numeric FPS value into a compact studio label."""
    if fps_value is None:
        return "?"
    try:
        fps_float = float(Fraction(str(fps_value).strip()))
    except (ValueError, ZeroDivisionError):
        return str(fps_value)
    if fps_float <= 0:
        return "?"
    rounded_int = round(fps_float)
    if abs(fps_float - rounded_int) < 0.01:
        return str(rounded_int)
    return f"{fps_float:.2f}".rstrip("0").rstrip(".")


class HMSWebBridge:
    """PyWebView JS API bridge backed by the core HMS pipeline and recovery modules."""

    def __init__(
        self,
        dry_run: bool = False,
        output_dir: str | Path | None = None,
        root_dir: Path | None = None,
        log_capture: WebLogCapture | None = None,
        preferences_store: StudioPreferencesStore | None = None,
    ) -> None:
        import hms_master_gui as hms_core

        self._core = hms_core
        self._root_dir = root_dir.resolve() if root_dir is not None else None
        if preferences_store is not None:
            self._prefs = preferences_store
        elif self._root_dir is not None:
            self._prefs = StudioPreferencesStore(
                settings_path=self._root_dir / ".hms_settings.json"
            )
        else:
            self._prefs = StudioPreferencesStore()

        saved_prefs = self._prefs.load()
        self._initial_dry_run = bool(dry_run)
        self._explicit_output_dir = output_dir is not None
        if output_dir is not None:
            self._initial_output_dir = str(hms_core._resolve_output_dir(output_dir))
        elif saved_prefs.get("output_dir"):
            self._initial_output_dir = str(saved_prefs["output_dir"])
        else:
            self._initial_output_dir = str(hms_core._resolve_output_dir(None))
        self._initial_renders_dir = (
            str(saved_prefs["renders_dir"])
            if saved_prefs.get("renders_dir")
            else str(Path("C:/renders").resolve())
        )
        self._initial_duration = str(saved_prefs.get("duration") or "40.0")
        self._initial_exclude_patterns = str(saved_prefs.get("exclude_patterns") or "")
        self._initial_window_width = int(
            saved_prefs.get("window_width", StudioPreferencesStore.DEFAULT_WINDOW_WIDTH)
        )
        self._initial_window_height = int(
            saved_prefs.get("window_height", StudioPreferencesStore.DEFAULT_WINDOW_HEIGHT)
        )
        self._icon_path = resolve_asset_path(ICON_FILENAME)
        self._icon_data_url = _load_icon_data_url(self._icon_path)
        self._log_capture = log_capture or WebLogCapture()
        self._window: Any = None

        self._state_lock = threading.Lock()
        self._running = False
        self._bpm_pending = False
        self._audio_selection_generation = 0
        self._bpm_applied_generation = 0
        self._waveform_generation = 0
        self._selected_audio_path = ""
        self._estimated_bpm = f"{hms_core.DEFAULT_TARGET_BPM:.1f}"
        self._waveform_payload: dict[str, Any] | None = None
        self._cached_rms_state: dict[str, Any] | None = None
        self._probe_cache: dict[tuple[str, int, int], dict[str, Any]] = {}
        self._audio_preview_server = _LocalAudioPreviewServer()

    def close(self) -> None:
        """Release background resources owned by the Web-DAW bridge."""
        self._audio_preview_server.close()

    def attach_window(self, window: Any) -> None:
        """Attach the live PyWebView window used for native OS file dialogs."""
        self._window = window

    def _log(self, message: str) -> None:
        print(message)
        if not isinstance(sys.stdout, _StreamTee):
            self._log_capture.append(message + "\n")

    def _dialog_constants(self) -> tuple[Any, Any]:
        import webview

        file_dialog = getattr(webview, "FileDialog", None)
        if file_dialog is not None:
            return file_dialog.OPEN, file_dialog.FOLDER
        return getattr(webview, "OPEN_DIALOG"), getattr(webview, "FOLDER_DIALOG")

    def get_initial_state(self) -> dict[str, Any]:
        """Return initial UI form values, persisted studio prefs, and bundled icon badge."""
        return {
            "renders_dir": self._initial_renders_dir,
            "output_dir": self._initial_output_dir,
            "slug": "paper_dolls",
            "bpm": f"{self._core.DEFAULT_TARGET_BPM:.1f}",
            "duration": self._initial_duration,
            "exclude_patterns": self._initial_exclude_patterns,
            "hook_start": "",
            "dry_run": self._initial_dry_run,
            "icon_data_url": self._icon_data_url,
        }

    def save_preferences(self, updates: dict[str, Any] | None = None) -> dict[str, Any]:
        """Persist updated studio preferences atomically to disk."""
        try:
            saved = self._prefs.save(updates or {})
            return {"ok": True, "preferences": saved}
        except Exception as exc:
            logger.warning("Failed to save HMS preferences: %s", exc)
            return {"ok": False, "error": str(exc)}

    def reset_preferences(self) -> dict[str, Any]:
        """Clear persisted studio preferences and return factory defaults."""
        defaults = self._prefs.reset()
        default_renders = str(Path("C:/renders").resolve())
        default_output = str(self._core._resolve_output_dir(None))
        self._log("[INFO] Studio preferences reset to factory defaults.")
        return {
            "ok": True,
            "renders_dir": default_renders,
            "output_dir": default_output,
            "duration": defaults["duration"],
            "exclude_patterns": defaults["exclude_patterns"],
        }

    def _probe_clip_cached(self, clip_path: Path) -> dict[str, Any]:
        stat = clip_path.stat()
        cache_key = (str(clip_path), int(stat.st_mtime_ns), int(stat.st_size))
        with self._state_lock:
            cached = self._probe_cache.get(cache_key)
        if cached is not None:
            return dict(cached)
        meta = probe_media(clip_path)
        with self._state_lock:
            if len(self._probe_cache) > 512:
                self._probe_cache.clear()
            self._probe_cache[cache_key] = dict(meta)
        return meta

    def inspect_render_clips(
        self,
        renders_dir: str = "",
        include_patterns: str = "",
        exclude_patterns: str = "",
    ) -> dict[str, Any]:
        """Resolve included video clips in exact execution order and probe their metadata."""
        includes = self._core.parse_file_patterns(str(include_patterns or ""))
        excludes = self._core.parse_file_patterns(str(exclude_patterns or ""))
        if not includes:
            return {
                "ok": True,
                "clips": [],
                "clip_count": 0,
                "total_duration": 0.0,
                "error_count": 0,
                "error": None,
            }
        cleaned_dir = str(renders_dir or "").strip()
        if not cleaned_dir:
            return {
                "ok": False,
                "clips": [],
                "clip_count": 0,
                "total_duration": 0.0,
                "error_count": 0,
                "error": "Select a Renders Dir first.",
            }
        try:
            selected = self._core.select_render_files(
                cleaned_dir,
                includes,
                excludes,
                self._core.VIDEO_EXTENSIONS,
            )
        except Exception as exc:
            return {
                "ok": False,
                "clips": [],
                "clip_count": 0,
                "total_duration": 0.0,
                "error_count": 0,
                "error": str(exc),
            }

        clips: list[dict[str, Any]] = []
        total_duration = 0.0
        error_count = 0
        for idx, clip_path in enumerate(selected, start=1):
            target_name = f"shot{idx}{clip_path.suffix.lower()}"
            try:
                meta = self._probe_clip_cached(clip_path)
                if not meta.get("has_video"):
                    raise ValueError("No video stream found")
                clip_dur = max(0.0, float(meta.get("duration") or 0.0))
                total_duration += clip_dur
                clips.append(
                    {
                        "index": idx,
                        "name": clip_path.name,
                        "target_name": target_name,
                        "path": str(clip_path),
                        "duration": round(clip_dur, 2),
                        "width": int(meta.get("width") or 0),
                        "height": int(meta.get("height") or 0),
                        "fps": _format_fps_display(meta.get("fps")),
                        "has_audio": bool(meta.get("has_audio")),
                        "error": None,
                    }
                )
            except Exception as exc:
                error_count += 1
                clips.append(
                    {
                        "index": idx,
                        "name": clip_path.name,
                        "target_name": target_name,
                        "path": str(clip_path),
                        "duration": 0.0,
                        "width": 0,
                        "height": 0,
                        "fps": "?",
                        "has_audio": False,
                        "error": str(exc),
                    }
                )

        return {
            "ok": True,
            "renders_dir": str(Path(cleaned_dir).expanduser().resolve()),
            "clips": clips,
            "clip_count": len(clips),
            "total_duration": round(total_duration, 2),
            "error_count": error_count,
            "error": None,
        }

    def poll_state(self, cursor: int = 0) -> dict[str, Any]:
        """Return buffered diagnostic logs, waveform data, and live worker/BPM status."""
        logs, next_cursor = self._log_capture.read_since(int(cursor))
        with self._state_lock:
            return {
                "logs": logs,
                "next_cursor": next_cursor,
                "running": self._running,
                "bpm_pending": self._bpm_pending,
                "bpm_applied_generation": self._bpm_applied_generation,
                "estimated_bpm": self._estimated_bpm,
                "waveform_generation": self._waveform_generation,
                "waveform": self._waveform_payload,
            }

    def clear_logs(self) -> dict[str, Any]:
        """Clear the in-memory log ring buffer."""
        return {"ok": True, "next_cursor": self._log_capture.clear()}

    def _parse_window_duration_or_default(self, raw_duration: Any) -> float:
        try:
            return self._core._validate_duration(float(str(raw_duration).strip()))
        except Exception:
            return 40.0

    def _select_audio_path(
        self,
        file_path: str,
        current_duration: str | float = "40.0",
    ) -> dict[str, Any]:
        """Register a newly selected audio path and trigger background BPM + waveform analysis."""
        derived_slug = self._core.derive_slug_from_audio(file_path)
        window_duration = self._parse_window_duration_or_default(current_duration)
        self._log(
            f"[INFO] Audio source selected: {Path(file_path).name} "
            f"(Derived slug: '{derived_slug}')"
        )
        with self._state_lock:
            self._audio_selection_generation += 1
            generation = self._audio_selection_generation
            self._selected_audio_path = str(Path(file_path).expanduser().resolve())
            self._bpm_pending = True
            self._estimated_bpm = f"{self._core.DEFAULT_TARGET_BPM:.1f}"
            self._waveform_payload = None
            self._cached_rms_state = None
        self._log("[INFO] Analyzing waveform, auto RMS hook window, and BPM...")
        threading.Thread(
            target=self._estimate_bpm_worker,
            args=(file_path, generation, window_duration),
            daemon=True,
        ).start()
        return {
            "ok": True,
            "audio_path": file_path,
            "slug": derived_slug,
            "default_bpm": f"{self._core.DEFAULT_TARGET_BPM:.1f}",
            "generation": generation,
        }

    def _estimate_bpm_worker(
        self,
        audio_path: str,
        generation: int,
        window_duration: float = 40.0,
    ) -> None:
        waveform_payload: dict[str, Any] | None = None
        rms_state: dict[str, Any] | None = None
        resolved_file = Path(audio_path).expanduser().resolve()
        bpm_fn = self._core.estimate_audio_bpm
        bpm_is_patched = getattr(bpm_fn, "__module__", "") != self._core.__name__

        if bpm_is_patched:
            try:
                tempo = bpm_fn(audio_path)
                error_message = None
            except Exception as error:
                tempo = self._core.DEFAULT_TARGET_BPM
                error_message = str(error)
        else:
            try:
                analysis = self._core.analyze_audio_waveform(
                    audio_path,
                    window_duration=window_duration,
                    num_bins=240,
                    include_bpm=True,
                    return_rms_state=True,
                )
                rms_state = analysis.pop("_rms_state", None)
                tempo = float(analysis.pop("bpm", self._core.DEFAULT_TARGET_BPM))
                error_message = analysis.pop("bpm_error", None)
                try:
                    audio_url = self._audio_preview_server.set_audio_path(resolved_file)
                except OSError as exc:
                    logger.warning("Audio preview server unavailable: %s", exc)
                    audio_url = ""
                analysis["audio_url"] = audio_url
                analysis["audio_name"] = resolved_file.name
                waveform_payload = analysis
            except Exception as waveform_error:
                logger.warning("Waveform preview analysis failed for %s: %s", audio_path, waveform_error)
                try:
                    tempo = bpm_fn(audio_path)
                    error_message = None
                except Exception as error:
                    tempo = self._core.DEFAULT_TARGET_BPM
                    error_message = str(error)

        resolved_path = str(resolved_file)
        with self._state_lock:
            if (
                generation != self._audio_selection_generation
                or self._selected_audio_path != resolved_path
            ):
                return
            self._estimated_bpm = f"{tempo:.2f}"
            self._bpm_applied_generation = generation
            self._bpm_pending = False
            if waveform_payload is not None:
                self._waveform_payload = waveform_payload
                self._cached_rms_state = rms_state
                self._waveform_generation = generation

        if error_message:
            self._log(
                f"[WARN] BPM estimation failed for {Path(audio_path).name}: "
                f"{error_message}. Using default {self._core.DEFAULT_TARGET_BPM:.1f} BPM; "
                "please verify or edit the Target BPM."
            )
        else:
            self._log(f"[SUCCESS] Estimated Target BPM for this audio: {tempo:.2f}.")
        if waveform_payload is not None:
            if waveform_payload.get("window_exceeds_audio"):
                self._log(
                    f"[WARN] Track duration ({waveform_payload['duration']:.2f}s) is shorter than "
                    f"Hook Length ({waveform_payload['window_duration']:.1f}s); lower Hook Length before running."
                )
            else:
                self._log(
                    f"[INFO] Auto RMS hook preview: {waveform_payload['auto_hook_start_s']:.3f}s -> "
                    f"{waveform_payload['auto_hook_end_s']:.3f}s "
                    f"(track total {waveform_payload['duration']:.2f}s)."
                )

    def browse_audio(self, current_duration: str = "40.0") -> dict[str, Any]:
        """Open a native file picker for master audio and start waveform + BPM analysis."""
        if self._window is None:
            return {"ok": False, "error": "GUI window is not attached."}
        open_dialog, _ = self._dialog_constants()
        selection = self._window.create_file_dialog(
            open_dialog,
            allow_multiple=False,
            file_types=("Audio Files (*.wav;*.flac;*.mp3;*.ogg)", "All Files (*.*)"),
        )
        if not selection:
            return {"ok": False}
        file_path = str(selection[0])
        return self._select_audio_path(file_path, current_duration=current_duration)

    def load_audio_path(
        self,
        file_path: str,
        current_duration: str = "40.0",
    ) -> dict[str, Any]:
        """Load waveform and BPM for a manually typed/pasted audio path."""
        cleaned = str(file_path or "").strip()
        if not cleaned:
            return {"ok": False, "error": "Audio path is empty."}
        resolved = Path(cleaned).expanduser().resolve()
        if not resolved.is_file():
            return {"ok": False, "error": f"Audio file not found: {resolved}"}
        with self._state_lock:
            if str(resolved) == self._selected_audio_path and (
                self._bpm_pending or self._waveform_payload is not None
            ):
                return {"ok": True, "unchanged": True}
        return self._select_audio_path(str(resolved), current_duration=current_duration)

    def recalculate_auto_hook(self, window_duration: str | float) -> dict[str, Any]:
        """Recompute auto RMS hook bounds from cached RMS data when Hook Length changes."""
        try:
            duration = self._core._validate_duration(float(str(window_duration).strip()))
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        with self._state_lock:
            rms_state = self._cached_rms_state
            waveform = dict(self._waveform_payload) if self._waveform_payload else None

        if rms_state is None or waveform is None:
            return {"ok": False, "error": "No analyzed audio waveform is loaded."}

        effective_duration = float(rms_state["effective_duration"])
        window_exceeds_audio = effective_duration < duration
        preview_window = min(duration, effective_duration) if effective_duration > 0 else 0.0
        if window_exceeds_audio:
            auto_start_s = 0.0
            max_start_s = 0.0
        else:
            auto_start_s = self._core.compute_auto_hook_start_from_rms(
                rms_state["rms"],
                rms_state["frames_per_sec"],
                duration,
                effective_duration,
                rms_state["samplerate"],
                rms_state["total_frames"],
            )
            max_start_s = self._core._clamp_hook_start_to_native_frames(
                max(0.0, effective_duration - duration),
                duration,
                effective_duration,
                rms_state["samplerate"],
                rms_state["total_frames"],
            )
        auto_end_s = round(min(effective_duration, auto_start_s + preview_window), 3)

        waveform["auto_hook_start_s"] = auto_start_s
        waveform["auto_hook_end_s"] = auto_end_s
        waveform["max_hook_start_s"] = max_start_s
        waveform["window_duration"] = round(duration, 3)
        waveform["window_exceeds_audio"] = window_exceeds_audio

        with self._state_lock:
            self._waveform_payload = waveform

        return {
            "ok": True,
            "auto_hook_start_s": auto_start_s,
            "auto_hook_end_s": auto_end_s,
            "max_hook_start_s": max_start_s,
            "window_duration": round(duration, 3),
            "window_exceeds_audio": window_exceeds_audio,
        }

    def browse_renders(
        self,
        current_dir: str = "",
        media_mode: str = "Standard Hook Video",
    ) -> dict[str, Any]:
        """Open a native folder picker for renders, then prompt for clip selection."""
        if self._window is None:
            return {"ok": False, "error": "GUI window is not attached."}
        _, folder_dialog = self._dialog_constants()
        initial = current_dir if current_dir and Path(current_dir).is_dir() else str(Path.cwd())
        selection = self._window.create_file_dialog(folder_dialog, directory=initial)
        if not selection:
            return {"ok": False}
        render_root = Path(selection[0]).expanduser().resolve()
        self.save_preferences({"renders_dir": str(render_root)})
        self._log(f"[INFO] Renders directory selected: {render_root}")
        clips_res = self.choose_render_clips(str(render_root), media_mode)
        return {
            "ok": True,
            "renders_dir": str(render_root),
            "include_patterns": clips_res.get("include_patterns", "") if clips_res.get("ok") else "",
        }

    def choose_render_clips(
        self,
        renders_dir: str = "",
        media_mode: str = "Standard Hook Video",
    ) -> dict[str, Any]:
        """Open a native multi-file picker restricted to the chosen renders folder."""
        if self._window is None:
            return {"ok": False, "error": "GUI window is not attached."}
        render_root = Path(renders_dir.strip()).expanduser().resolve() if renders_dir.strip() else Path.cwd()
        if not render_root.is_dir():
            self._log(f"[ERROR] Renders folder does not exist: {render_root}")
            return {"ok": False, "error": f"Renders folder does not exist: {render_root}"}

        image_mode = media_mode == "Image-only Lyric Video"
        open_dialog, _ = self._dialog_constants()
        file_types = (
            ("Still Images (*.jpg;*.jpeg;*.png)", "All Files (*.*)")
            if image_mode
            else ("Video Clips (*.mp4;*.mov;*.mkv)", "All Files (*.*)")
        )
        selected_paths = self._window.create_file_dialog(
            open_dialog,
            directory=str(render_root),
            allow_multiple=True,
            file_types=file_types,
        )
        if not selected_paths:
            return {"ok": False}

        selected_files = [Path(p).expanduser().resolve() for p in selected_paths]
        allowed_ext = self._core.IMAGE_EXTENSIONS if image_mode else self._core.VIDEO_EXTENSIONS
        invalid_files = [
            p
            for p in selected_files
            if p.parent != render_root or p.suffix.lower() not in allowed_ext or not p.is_file()
        ]
        if invalid_files:
            self._log(
                "[ERROR] Select only supported media files directly inside the chosen renders folder: "
                + ", ".join(str(p) for p in invalid_files)
            )
            return {"ok": False, "error": "Invalid files outside renders folder."}

        joined = ", ".join(p.name for p in selected_files)
        self._log(f"[INFO] Selected {len(selected_files)} render file(s) for inclusion: {joined}")
        return {"ok": True, "include_patterns": joined}

    def browse_output(self, current_dir: str = "") -> dict[str, Any]:
        """Open a native folder picker for the output directory."""
        if self._window is None:
            return {"ok": False, "error": "GUI window is not attached."}
        _, folder_dialog = self._dialog_constants()
        initial = current_dir if current_dir and Path(current_dir).is_dir() else str(Path.cwd())
        selection = self._window.create_file_dialog(folder_dialog, directory=initial)
        if not selection:
            return {"ok": False}
        output_path = str(Path(selection[0]).expanduser().resolve())
        self.save_preferences({"output_dir": output_path})
        self._log(f"[INFO] Output directory selected: {output_path}")
        return {"ok": True, "output_dir": output_path}

    def open_output_dir(self, output_dir: str = "") -> dict[str, Any]:
        """Open the target output directory in Windows Explorer."""
        target = self._core._resolve_output_dir(output_dir or None)
        target.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(str(target))
            return {"ok": True, "path": str(target)}
        except OSError as exc:
            self._log(f"[ERROR] Could not open output directory {target}: {exc}")
            return {"ok": False, "error": str(exc)}

    def browse_subtitles(self) -> dict[str, Any]:
        """Open a native file picker for a timed .srt subtitle sidecar."""
        if self._window is None:
            return {"ok": False, "error": "GUI window is not attached."}
        open_dialog, _ = self._dialog_constants()
        selection = self._window.create_file_dialog(
            open_dialog,
            allow_multiple=False,
            file_types=("SubRip Subtitles (*.srt)", "All Files (*.*)"),
        )
        if not selection:
            return {"ok": False}
        subtitle_path = str(selection[0])
        name = Path(subtitle_path).name
        self._log(f"[INFO] SRT subtitles selected: {name}")
        return {"ok": True, "subtitle_path": subtitle_path, "subtitle_name": name}

    def _begin_worker(self, require_bpm_ready: bool = False) -> tuple[bool, str | None]:
        with self._state_lock:
            if require_bpm_ready and self._bpm_pending:
                return False, "Wait for BPM estimation to finish before starting."
            if self._running:
                return False, "Another HMS operation is already running."
            self._running = True
            return True, None

    def _end_worker(self) -> None:
        with self._state_lock:
            self._running = False

    def _parse_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "audio_path": str(payload.get("audio_path", "")).strip(),
            "renders_path": str(payload.get("renders_path", "")).strip(),
            "output_dir": str(payload.get("output_dir", "")).strip() or None,
            "slug": str(payload.get("slug", "")).strip(),
            "bpm": str(payload.get("bpm", "")).strip(),
            "duration": str(payload.get("duration", "")).strip(),
            "hook_start": str(payload.get("hook_start", "")).strip(),
            "dry_run": bool(payload.get("dry_run", False)),
            "include_patterns": self._core.parse_file_patterns(
                str(payload.get("include_patterns", ""))
            ),
            "exclude_patterns": self._core.parse_file_patterns(
                str(payload.get("exclude_patterns", ""))
            ),
            "image_only": str(payload.get("media_mode", "")) == "Image-only Lyric Video",
            "full_song": str(payload.get("duration_mode", "")) == "Full song",
            "include_subtitles": bool(payload.get("include_subtitles", False)),
            "subtitle_path": str(payload.get("subtitle_path", "")).strip(),
        }

    def start_complete_pipeline(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Launch the full HMS pipeline (Steps 0-4) on a background worker thread."""
        ok, reason = self._begin_worker(require_bpm_ready=True)
        if not ok:
            self._log(f"[WARN] {reason}")
            return {"ok": False, "error": reason}
        state = self._parse_payload(payload or {})
        threading.Thread(
            target=self._execute_pipeline_worker,
            args=(state,),
            daemon=True,
        ).start()
        return {"ok": True}

    def _execute_pipeline_worker(self, state: dict[str, Any]) -> None:
        set_dry_run(state["dry_run"])
        try:
            with self._state_lock:
                if self._bpm_pending:
                    self._log("[WARN] Pipeline cancelled because BPM estimation is still in progress.")
                    return
            if not state["audio_path"]:
                self._log("[ERROR] Please select a master audio file.")
                return
            bpm = self._core._validate_bpm(state["bpm"])
            duration = (
                40.0
                if state["full_song"]
                else self._core._validate_duration(state["duration"])
            )
            hook_start_s = self._core._validate_optional_hook_start(
                state.get("hook_start")
            )
            subtitle_path = None
            if state["include_subtitles"]:
                if not state["subtitle_path"]:
                    raise ValueError(
                        "Choose an SRT subtitle file or turn off Include SRT subtitles."
                    )
                subtitle_path = state["subtitle_path"]

            xml_path = self._core.execute_pipeline(
                state["audio_path"],
                state["renders_path"],
                state["slug"],
                bpm,
                duration,
                dry_run=state["dry_run"],
                output_dir=state["output_dir"],
                include_patterns=state["include_patterns"],
                exclude_patterns=state["exclude_patterns"],
                image_only=state["image_only"],
                full_song=state["full_song"],
                subtitle_path=subtitle_path,
                hook_start_s=hook_start_s,
            )
            if xml_path:
                otio_name = Path(xml_path).with_suffix(".otio").name
                self._log(
                    f"Ready for DaVinci Resolve import (Ctrl + Shift + I): "
                    f"import {otio_name} for native 2.0 Stereo A1 + ruler beat markers "
                    f"(or {Path(xml_path).name} for legacy FCP 7 XML)."
                )
                if subtitle_path:
                    self._log(
                        "Import the generated _subtitles.srt as a separate subtitle "
                        "track in Resolve; subtitles are not embedded in FCP 7 XML."
                    )
        except Exception as exc:
            self._log(f"[ERROR] Pipeline failed: {exc}")
            self._log(traceback.format_exc())
        finally:
            set_dry_run(False)
            self._end_worker()

    def run_step(self, step_idx: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Launch a single HMS pipeline step (0-4) on a background worker thread."""
        step_num = int(step_idx)
        ok, reason = self._begin_worker(require_bpm_ready=(step_num == 0))
        if not ok:
            self._log(f"[WARN] {reason}")
            return {"ok": False, "error": reason}
        state = self._parse_payload(payload or {})
        threading.Thread(
            target=self._step_worker,
            args=(step_num, state),
            daemon=True,
        ).start()
        return {"ok": True}

    def _step_worker(self, step_idx: int, state: dict[str, Any]) -> None:
        set_dry_run(state["dry_run"])
        try:
            if step_idx == 0:
                if not state["audio_path"]:
                    raise ValueError("Please select a master audio file.")
                bpm = self._core._validate_bpm(state["bpm"])
                duration = (
                    math.floor(
                        self._core._validate_duration(probe_media(state["audio_path"])["duration"])
                        * 1000
                    )
                    / 1000
                    if state["full_song"]
                    else self._core._validate_duration(state["duration"])
                )
                self._core.run_step_0_audio_analysis(
                    state["audio_path"],
                    state["slug"],
                    target_bpm=bpm,
                    window_duration=duration,
                    dry_run=state["dry_run"],
                    output_dir=state["output_dir"],
                    full_song=state["full_song"],
                    hook_start_s=self._core._validate_optional_hook_start(
                        state.get("hook_start")
                    ),
                )
            elif step_idx == 1:
                if state["image_only"]:
                    raise ValueError(
                        "Image-only mode preserves source image filenames; use the complete pipeline."
                    )
                selected = self._core.select_render_files(
                    state["renders_path"],
                    state["include_patterns"],
                    state["exclude_patterns"],
                )
                self._core.run_step_1_shot_renamer(
                    state["renders_path"],
                    state["slug"],
                    dry_run=state["dry_run"],
                    selected_files=selected,
                )
            elif step_idx == 2:
                if not state["audio_path"]:
                    raise ValueError("Please select a master audio file.")
                self._core.run_step_2_audio_trimmer(
                    state["audio_path"],
                    state["slug"],
                    dry_run=state["dry_run"],
                    output_dir=state["output_dir"],
                )
            elif step_idx == 3:
                self._core.run_step_3_sync_metadata(state["slug"], state["output_dir"])
            elif step_idx == 4:
                extensions = (
                    self._core.IMAGE_EXTENSIONS
                    if state["image_only"]
                    else self._core.VIDEO_EXTENSIONS
                )
                selected = self._core.select_render_files(
                    state["renders_path"],
                    state["include_patterns"],
                    state["exclude_patterns"],
                    extensions,
                )
                if state["full_song"]:
                    hook_file = (
                        self._core._resolve_output_dir(state["output_dir"])
                        / f"{state['slug']}_hooktimestamp.txt"
                    )
                    duration = self._core._validate_duration(
                        float(hook_file.read_text(encoding="utf-8").splitlines()[2])
                    )
                else:
                    duration = self._core._validate_duration(state["duration"])
                self._core.run_step_4_generate_davinci_xml(
                    state["slug"],
                    state["renders_path"],
                    fps=24,
                    total_duration=duration,
                    dry_run=state["dry_run"],
                    output_dir=state["output_dir"],
                    selected_files=selected,
                    full_song_video=state["full_song"] and not state["image_only"],
                )
            else:
                raise ValueError(f"Unknown pipeline step: {step_idx}")
        except Exception as exc:
            self._log(f"[ERROR] Step {step_idx} execution error: {exc}")
            self._log(traceback.format_exc())
        finally:
            set_dry_run(False)
            self._end_worker()

    def verify_only(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Verify generated pipeline outputs asynchronously without modifying files."""
        ok, reason = self._begin_worker(require_bpm_ready=False)
        if not ok:
            self._log(f"[WARN] {reason}")
            return {"ok": False, "error": reason}
        state = self._parse_payload(payload or {})
        threading.Thread(
            target=self._verify_worker,
            args=(state,),
            daemon=True,
        ).start()
        return {"ok": True}

    def _verify_worker(self, state: dict[str, Any]) -> None:
        try:
            parsed_duration = (
                None
                if state["full_song"] or not state["duration"]
                else float(state["duration"])
            )
            self._core.verify_pipeline_outputs(
                state["slug"],
                state["renders_path"] or None,
                parsed_duration,
                state["output_dir"],
                image_only=state["image_only"],
                include_subtitles=state["include_subtitles"],
            )
        except Exception as exc:
            self._log(f"[ERROR] Verify-only failed: {exc}")
            self._log(traceback.format_exc())
        finally:
            self._end_worker()

    def list_runs(self) -> dict[str, Any]:
        """Return serialized run manifests for the in-app Rollback History modal."""
        try:
            runs = ManifestStore(root_dir=self._root_dir).list_runs()
            return {"ok": True, "runs": runs}
        except Exception as exc:
            self._log(f"[ERROR] Failed to read run history: {exc}")
            return {"ok": False, "error": str(exc), "runs": []}

    def rollback_last_run(self) -> dict[str, Any]:
        """Restore the latest completed or failed run asynchronously."""
        ok, reason = self._begin_worker(require_bpm_ready=False)
        if not ok:
            self._log(f"[WARN] {reason}")
            return {"ok": False, "error": reason}
        threading.Thread(
            target=self._recovery_worker,
            args=(None,),
            daemon=True,
        ).start()
        return {"ok": True}

    def restore_run(self, run_id: str) -> dict[str, Any]:
        """Restore a specific run snapshot asynchronously."""
        ok, reason = self._begin_worker(require_bpm_ready=False)
        if not ok:
            self._log(f"[WARN] {reason}")
            return {"ok": False, "error": reason}
        threading.Thread(
            target=self._recovery_worker,
            args=(str(run_id).strip(),),
            daemon=True,
        ).start()
        return {"ok": True}

    def _recovery_worker(self, run_id: str | None) -> None:
        try:
            store = RollbackStore(root_dir=self._root_dir)
            manifest = (
                store.rollback_last_run()
                if run_id is None
                else store.restore_run(run_id)
            )
            self._log(f"[SUCCESS] Restored run {manifest['run_id']}.")
        except Exception as exc:
            self._log(f"[ERROR] Restore failed: {exc}")
            self._log(traceback.format_exc())
        finally:
            self._end_worker()


def launch_web_gui(
    dry_run: bool = False,
    output_dir: str | Path | None = None,
) -> None:
    """Launch the 337 West Web-DAW PyWebView console."""
    cache_dir = configure_webview2_env()
    import webview

    html_path = resolve_asset_path(WEB_UI_FILENAME)
    if html_path is None:
        raise FileNotFoundError(
            f"Web-DAW UI asset '{WEB_UI_FILENAME}' was not found next to HMS."
        )
    icon_path = resolve_asset_path(ICON_FILENAME)

    capture = WebLogCapture()
    original_stdout = sys.stdout
    original_stderr = sys.stderr
    if os.environ.get("HMS_DISABLE_GUI_REDIRECT") != "1":
        sys.stdout = _StreamTee(capture, sys.__stdout__)
        sys.stderr = _StreamTee(capture, sys.__stderr__)

    bridge = HMSWebBridge(
        dry_run=dry_run,
        output_dir=output_dir,
        log_capture=capture,
    )
    print("[INFO] HMS v3.19 Hook Video Console ready (24.0 fps | OTIO + FCP 7 XML | 24-bit PCM).")

    window = webview.create_window(
        title=WINDOW_TITLE,
        url=html_path.as_uri(),
        js_api=bridge,
        width=bridge._initial_window_width,
        height=bridge._initial_window_height,
        min_size=(
            StudioPreferencesStore.MIN_WINDOW_WIDTH,
            StudioPreferencesStore.MIN_WINDOW_HEIGHT,
        ),
        background_color=WINDOW_BG_HEX,
        text_select=True,
    )
    bridge.attach_window(window)

    def _persist_window_geometry() -> None:
        try:
            width = getattr(window, "width", None)
            height = getattr(window, "height", None)
            if width and height:
                bridge.save_preferences({"window_width": width, "window_height": height})
        except Exception as exc:
            logger.debug("Skipped window geometry persistence: %s", exc)

    events = getattr(window, "events", None)
    closing_event = getattr(events, "closing", None)
    if closing_event is not None:
        try:
            closing_event += _persist_window_geometry
        except Exception:
            pass

    start_params = inspect.signature(webview.start).parameters
    start_kwargs: dict[str, Any] = {}
    if "private_mode" in start_params:
        start_kwargs["private_mode"] = False
    if "storage_path" in start_params:
        start_kwargs["storage_path"] = str(cache_dir)
    if icon_path is not None and "icon" in start_params:
        start_kwargs["icon"] = str(icon_path)
    try:
        webview.start(**start_kwargs)
    finally:
        bridge.close()
        if os.environ.get("HMS_DISABLE_GUI_REDIRECT") != "1":
            sys.stdout = original_stdout
            sys.stderr = original_stderr


def run_selftest() -> bool:
    """Run isolated self-tests for Web-DAW asset resolution, log capture, and HMSWebBridge."""
    from unittest.mock import patch

    try:
        html_path = resolve_asset_path(WEB_UI_FILENAME)
        assert html_path is not None and html_path.is_file()
        html_text = html_path.read_text(encoding="utf-8")
        assert "337 WEST // HOOK MANAGEMENT SYSTEM" in html_text
        assert "window.pywebview" in html_text

        capture = WebLogCapture(max_entries=10)
        capture.append("[INFO] first\n")
        capture.append("[SUCCESS] second\n")
        lines, cursor = capture.read_since(0)
        assert len(lines) == 2 and cursor == 2
        lines2, cursor2 = capture.read_since(cursor)
        assert lines2 == [] and cursor2 == 2
        cleared_cursor = capture.clear()
        assert cleared_cursor == 2

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            out_dir = root / "output"
            bridge = HMSWebBridge(
                dry_run=True,
                output_dir=out_dir,
                root_dir=root,
                log_capture=capture,
            )
            init = bridge.get_initial_state()
            assert init["dry_run"] is True
            assert init["output_dir"] == str(out_dir)

            runs_res = bridge.list_runs()
            assert runs_res["ok"] is True and runs_res["runs"] == []

            # BPM estimation pending must block complete pipeline and Step 0.
            bridge._bpm_pending = True
            blocked = bridge.start_complete_pipeline({"audio_path": "a.wav"})
            assert blocked["ok"] is False
            blocked_step0 = bridge.run_step(0, {"audio_path": "a.wav"})
            assert blocked_step0["ok"] is False
            bridge._bpm_pending = False

            # Dry-run pipeline executes cleanly through bridge worker, forwarding manual hook_start_s.
            with patch("hms_master_gui.execute_pipeline", return_value=None) as mocked_exec:
                bridge._running = True
                bridge._execute_pipeline_worker(
                    bridge._parse_payload(
                        {
                            "audio_path": "master.wav",
                            "renders_path": str(root),
                            "output_dir": str(out_dir),
                            "slug": "demo",
                            "bpm": "128.0",
                            "duration": "40.0",
                            "hook_start": "12.5",
                            "include_patterns": "shot1.mp4",
                            "dry_run": True,
                        }
                    )
                )
            mocked_exec.assert_called_once()
            assert mocked_exec.call_args.kwargs["dry_run"] is True
            assert mocked_exec.call_args.kwargs["hook_start_s"] == 12.5
            assert bridge.poll_state(0)["running"] is False

            # Verify studio preferences persistence and reset through bridge.
            renders_sub = root / "renders"
            renders_sub.mkdir()
            saved_res = bridge.save_preferences(
                {
                    "renders_dir": str(renders_sub),
                    "duration": "36.5",
                    "exclude_patterns": "*_old*",
                }
            )
            assert saved_res["ok"] is True
            bridge2 = HMSWebBridge(root_dir=root)
            init2 = bridge2.get_initial_state()
            assert init2["renders_dir"] == str(renders_sub.resolve())
            assert init2["duration"] == "36.5"
            assert init2["exclude_patterns"] == "*_old*"
            bridge2.close()

            # Verify Visual Clip Queue inspection + probe caching.
            clip1 = renders_sub / "intro_a.mp4"
            clip1.write_bytes(b"video-data")
            with patch(
                f"{__name__}.probe_media",
                return_value={
                    "has_video": True,
                    "has_audio": True,
                    "duration": 12.5,
                    "width": 1920,
                    "height": 1080,
                    "fps": "30000/1001",
                },
            ) as mocked_probe:
                q1 = bridge.inspect_render_clips(str(renders_sub), "intro_a.mp4", "")
                q2 = bridge.inspect_render_clips(str(renders_sub), "intro_a.mp4", "")
            assert q1["ok"] is True and q1["clip_count"] == 1
            assert q1["clips"][0]["target_name"] == "shot1.mp4"
            assert q1["clips"][0]["fps"] == "29.97"
            assert q1["total_duration"] == 12.5
            assert mocked_probe.call_count == 1 and q2["clip_count"] == 1

            # Verify loopback byte-range audio preview server.
            from urllib.request import Request, urlopen

            sample_audio = root / "preview.wav"
            sample_audio.write_bytes(b"RIFF0123456789ABCDEF")
            preview_url = bridge._audio_preview_server.set_audio_path(sample_audio)
            assert preview_url.startswith("http://127.0.0.1:")
            req = Request(preview_url, headers={"Range": "bytes=4-13"})
            with urlopen(req, timeout=5) as resp:
                assert resp.status == 206
                assert resp.read() == b"0123456789"
            bridge.close()

        print("[SELFTEST] hms_web_gui: PASS")
        return True
    except Exception as exc:
        logger.exception("hms_web_gui selftest failed: %s", exc)
        print(f"[SELFTEST] hms_web_gui: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="HMS 337 West Web-DAW Console")
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="Run localized module self-tests",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output-dir")
    parsed_args = parser.parse_args()
    if parsed_args.selftest:
        sys.exit(0 if run_selftest() else 1)
    launch_web_gui(dry_run=parsed_args.dry_run, output_dir=parsed_args.output_dir)
