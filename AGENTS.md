# AGENTS.md — Hook Management System (`hook-management-system`)

You are working on **Hook Management System (HMS)** (`bizmarke75/hook-management-system`), a Windows-first Python audio analysis, render shot sequencing, and DaVinci Resolve OpenTimelineIO (`.otio`) + FCP 7 XML (`xmeml v5`) pipeline with a 337 West PyWebView Web-DAW desktop console (and `--tk` Tkinter fallback). Follow every rule below strictly.

---

## 1. Architecture & Active Context

* **Core Pipeline:** Step 0 RMS sliding-window hook & transient beat detector with optional manual `--hook-start` override (`librosa`) → Step 1 zero-collision shot renamer → Step 2 24-bit PCM WAV trimmer (`soundfile`) → Step 3 metadata sync → Step 4 24fps DaVinci Resolve OpenTimelineIO (`.otio`, primary — native `2.0` Stereo `A1` + Blue ruler markers) and FCP 7 XML (`xmeml v5`, fallback) timeline generator (`hms_master_gui.py`) with `ffprobe` metadata probing (`hms_metadata.py`).
* **Desktop UI:** Default 337 West PyWebView Web-DAW Console (`hms_web_gui.py` + `hms_web_ui.html`) streamlined for **Hook Videos** with Waveform & Hook Audition (`Play Hook` / `Play Track` / `Stop` / drag-to-override), Visual Clip Queue (drag-and-drop reordering + cached `ffprobe` metadata), and persistent Studio Preferences (`StudioPreferencesStore`), with classic Tkinter (`HMSMasterGUI`) retained behind `--tk` and automatic fallback. Experimental full-song, image-only still, and `.srt` sidecar modes remain available via backend/CLI (`--full-song`, `--image-only`, `--subtitles`).
* **Recovery & CLI:** Transactional rollback store, studio preferences, and manifest index under `rollback/` (`hms_manifest.py`, `hms_safety.py`), plus headless CLI and OTIO/XML verifiers (`hms_v31_patcher.py`).
* **Packaging:** PyInstaller `--onedir` bundle (`hms_master_gui.spec`, `build_exe.py`), Inno Setup Windows installer (`installer/HMS.iss`), portable `.zip`, and Python wheel/sdist (`pyproject.toml`, `.github/workflows/build.yml` with EXE + wheel smoke tests).
* **Preserved Standards:** 24 fps OpenTimelineIO (`.otio`) + FCP 7 XML (`xmeml v5`) interchange, `<slug>_master_trimmed.wav` output naming with legacy `<slug>_master_audio.wav` verification/restore compatibility, explicit clip-selection safety (never rename unselected files), and non-destructive dry-run behavior.
* **Platform Constraint:** Windows-first (`pathlib.Path`, `ffprobe` on `PATH`, PyInstaller + Inno Setup). Never assume POSIX-only paths or shell behavior.

---

## 2. Modular Python Standards

* **Single-Responsibility Functions:** Break logic into small, pure, testable functions. Never dump multi-step audio DSP, file I/O, and UI state into one monolithic function.
* **Explicit Type Hints & Docstrings:** Every public function must declare input/output types and a concise docstring explaining parameters, return values, and failure modes.
* **Debuggable Logging:** Use Python's `logging` module (or structured diagnostic logging visible in the GUI console) with clear context (module, function, file path, and exception details). Never swallow exceptions with bare `except:` blocks.
* **No Silent Data Loss:** Validate file existence, non-zero byte size, audio format readability, and metadata before mutating files or starting a run. Never read or write Tkinter variables from background worker threads.

---

## 3. Mandatory `--selftest` Drivers

* Every new or modified Python module **must** include a `run_selftest() -> bool` function and a CLI entrypoint supporting `--selftest`:

  ```python
  if __name__ == "__main__":
      import argparse
      import sys

      parser = argparse.ArgumentParser()
      parser.add_argument("--selftest", action="store_true", help="Run localized module self-tests")
      args = parser.parse_args()
      if args.selftest:
          sys.exit(0 if run_selftest() else 1)
  ```

* **Self-Test Scope:** Use `tempfile.TemporaryDirectory()` for isolated I/O tests. Verify happy paths, edge cases (missing files, invalid paths, empty inputs), and atomic write behavior without touching real user media or repository files.

* **Verification Gate:** Run `python <module>.py --selftest` on every modified module and `python -m unittest discover -s tests -v` after edits, reporting exact pass/fail results.

---

## 4. Atomic File Writes (Zero-Byte Protection)

* **Never** write directly to target files (`.json`, `.wav`, `.xml`, `.txt`, `.srt`, configs, or manifests) with `open(path, "w")` or direct `Path.write_text(...)`.
* Always write to a sibling temporary file in the same directory, `flush()` + `os.fsync()`, verify non-zero byte size (or exact expected PCM byte count for `.wav`), and commit via `os.replace(tmp_path, target_path)`.
* Clean up the temporary file in an `except` block if the write fails so partial or 0-byte files never overwrite working code, timelines, manifests, or audio.

---

## 5. Safe Git & Repository Hygiene

* **Never** run `git push --force`, `git reset --hard`, or `git clean -fd` without explicit user approval.
* **Never** commit directly to `main` for multi-file refactors or fixes. Create a descriptive feature or fix branch (`feat/<topic>` or `fix/<issue>`).
* **Zero-Byte Check:** Before staging or committing, verify no tracked `.py`, `.json`, `.md`, `.toml`, or `.spec` file has been truncated to 0 bytes.
* **Keep Repo Clean:** Do not commit temporary test scripts, `.wav` renders, `output/`, `rollback/`, `__pycache__/`, `build/`, `dist/`, or secrets.
* **Status & Verification Summary:** Summarize exact changed files and verification command outputs when completing a milestone or bugfix.

---

## 6. Antigravity Workflow Rules

* **Plan Before Refactoring:** For any change touching more than 2 files, present a concise implementation plan and file-impact list before editing (and follow the AASF approval gate).
* **Small, Reviewable Diffs:** Keep edits focused and cleanly scoped per module, preserving existing public interfaces and backward compatibility unless explicitly approved.
* **End-to-End Verification:** After edits, verify all `--selftest` drivers, the full unit test suite, and zero-byte file checks before reporting completion.
