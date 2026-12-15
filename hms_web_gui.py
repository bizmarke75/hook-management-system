"""PyWebView 337 West Web-DAW desktop shell and JS bridge for HMS."""

from __future__ import annotations

import base64
import inspect
import logging
import math
import os
import sys
import tempfile
import threading
import traceback
from collections import deque
from pathlib import Path
from typing import Any

from hms_manifest import ManifestStore
from hms_metadata import probe_media
from hms_safety import RollbackStore, set_dry_run

logger = logging.getLogger(__name__)

WEB_UI_FILENAME = "hms_web_ui.html"
ICON_FILENAME = "337west_icon.ico"
WINDOW_TITLE = "HMS v3.17 - 337 West Productions"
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


class HMSWebBridge:
    """PyWebView JS API bridge backed by the core HMS pipeline and recovery modules."""

    def __init__(
        self,
        dry_run: bool = False,
        output_dir: str | Path | None = None,
        root_dir: Path | None = None,
        log_capture: WebLogCapture | None = None,
    ) -> None:
        import hms_master_gui as hms_core

        self._core = hms_core
        self._root_dir = root_dir.resolve() if root_dir is not None else None
        self._initial_dry_run = bool(dry_run)
        self._initial_output_dir = str(hms_core._resolve_output_dir(output_dir))
        self._initial_renders_dir = str(Path("C:/renders").resolve())
        self._icon_path = resolve_asset_path(ICON_FILENAME)
        self._icon_data_url = _load_icon_data_url(self._icon_path)
        self._log_capture = log_capture or WebLogCapture()
        self._window: Any = None

        self._state_lock = threading.Lock()
        self._running = False
        self._bpm_pending = False
        self._audio_selection_generation = 0
        self._bpm_applied_generation = 0
        self._selected_audio_path = ""
        self._estimated_bpm = f"{hms_core.DEFAULT_TARGET_BPM:.1f}"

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
        """Return initial UI form values and bundled 337 West icon badge."""
        return {
            "renders_dir": self._initial_renders_dir,
            "output_dir": self._initial_output_dir,
            "slug": "paper_dolls",
            "bpm": f"{self._core.DEFAULT_TARGET_BPM:.1f}",
            "duration": "40.0",
            "dry_run": self._initial_dry_run,
            "icon_data_url": self._icon_data_url,
        }

    def poll_state(self, cursor: int = 0) -> dict[str, Any]:
        """Return buffered diagnostic logs and live worker/BPM status."""
        logs, next_cursor = self._log_capture.read_since(int(cursor))
        with self._state_lock:
            return {
                "logs": logs,
                "next_cursor": next_cursor,
                "running": self._running,
                "bpm_pending": self._bpm_pending,
                "bpm_applied_generation": self._bpm_applied_generation,
                "estimated_bpm": self._estimated_bpm,
            }

    def clear_logs(self) -> dict[str, Any]:
        """Clear the in-memory log ring buffer."""
        return {"ok": True, "next_cursor": self._log_capture.clear()}

    def _select_audio_path(self, file_path: str) -> dict[str, Any]:
        """Register a newly selected audio path and trigger background BPM estimation."""
        derived_slug = self._core.derive_slug_from_audio(file_path)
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
        self._log("[INFO] Estimating BPM for the newly selected audio...")
        threading.Thread(
            target=self._estimate_bpm_worker,
            args=(file_path, generation),
            daemon=True,
        ).start()
        return {
            "ok": True,
            "audio_path": file_path,
            "slug": derived_slug,
            "default_bpm": f"{self._core.DEFAULT_TARGET_BPM:.1f}",
            "generation": generation,
        }

    def _estimate_bpm_worker(self, audio_path: str, generation: int) -> None:
        try:
            tempo = self._core.estimate_audio_bpm(audio_path)
            error_message = None
        except Exception as error:
            tempo = self._core.DEFAULT_TARGET_BPM
            error_message = str(error)

        resolved_path = str(Path(audio_path).expanduser().resolve())
        with self._state_lock:
            if (
                generation != self._audio_selection_generation
                or self._selected_audio_path != resolved_path
            ):
                return
            self._estimated_bpm = f"{tempo:.2f}"
            self._bpm_applied_generation = generation
            self._bpm_pending = False

        if error_message:
            self._log(
                f"[WARN] BPM estimation failed for {Path(audio_path).name}: "
                f"{error_message}. Using default {self._core.DEFAULT_TARGET_BPM:.1f} BPM; "
                "please verify or edit the Target BPM."
            )
        else:
            self._log(f"[SUCCESS] Estimated Target BPM for this audio: {tempo:.2f}.")

    def browse_audio(self) -> dict[str, Any]:
        """Open a native file picker for master audio and start BPM estimation."""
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
        return self._select_audio_path(file_path)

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
            )
            if xml_path:
                self._log("Ready for DaVinci Resolve import (Ctrl + Shift + I).")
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
    print("[INFO] HMS v3.17 Hook Video Console ready (24.0 fps | FCP 7 XML v5 | 24-bit PCM).")

    window = webview.create_window(
        title=WINDOW_TITLE,
        url=html_path.as_uri(),
        js_api=bridge,
        width=1160,
        height=740,
        min_size=(840, 580),
        background_color=WINDOW_BG_HEX,
        text_select=True,
    )
    bridge.attach_window(window)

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

            # Dry-run pipeline executes cleanly through bridge worker.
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
                            "include_patterns": "shot1.mp4",
                            "dry_run": True,
                        }
                    )
                )
            mocked_exec.assert_called_once()
            assert mocked_exec.call_args.kwargs["dry_run"] is True
            assert bridge.poll_state(0)["running"] is False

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
