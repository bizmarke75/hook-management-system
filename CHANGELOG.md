# Changelog - Hook Management System (HMS)

All notable changes to the Hook Management System (HMS) project will be documented in this file.

## [v3.19] - 2026-12-21

### Added
- Add native **OpenTimelineIO (`.otio`)** timeline export (`<slug>_davinci_timeline.otio`) in Step 4 (`build_davinci_otio_timeline` / `write_davinci_otio` in `hms_master_gui.py`), giving DaVinci Resolve v18.5+ a single-click `Ctrl + Shift + I` import with **V1 video shots** (embedded shot audio excluded), **automatic `2.0` Stereo `A1`** (`Resolve_OTIO: {"Audio Type": "Stereo"}` for 2-channel WAVs or `"Mono"` for 1-channel), and **Blue transient beat markers directly on the timeline ruler**.
- Add `verify_davinci_otio` in `hms_v31_patcher.py` and wire it into `verify_pipeline_outputs` (backward-compatible with legacy XML-only runs).
- Include `_davinci_timeline.otio` in `RollbackStore.OUTPUT_SUFFIXES` and run manifests (`hms_safety.py`) for full dry-run preview, overwrite backup, and rollback restoration.
- Add regression tests for `.otio` generation, stereo/mono `Resolve_OTIO` metadata, ruler marker bounds validation, `.otio` rollback backup/restore, and Resolve-native FCP 7 XML stereo metadata.

### Fixed
- Remove `<outputchannelindex>1</outputchannelindex>` from stereo FCP 7 XML `<track>` nodes and emit `<channelcount>2</channelcount>` directly under `<file><media><audio>` to match DaVinci Resolve's native FCP 7 XML export (preventing stereo WAV metadata from being forced to single-channel output in the legacy `.xml` fallback).

### Changed
- Update Web-DAW console telemetry (`EXPORT OTIO + XML`), Step 4 button (`OTIO / XML`), completion logs, `pyproject.toml` (`3.19.0`), installer defaults, README, SOP runbook, and editor onboarding docs to recommend `<slug>_davinci_timeline.otio` as the primary DaVinci Resolve v18.5+ import format while preserving `<slug>_davinci_timeline.xml` as a fallback.

## [v3.18] - 2026-12-17

### Added
- Add **Waveform & Hook Audition** to the 337 West Web-DAW Console (`hms_web_gui.py` + `hms_web_ui.html`) with a HiDPI waveform + RMS energy curve canvas, draggable/clickable hook window overlay, **Play Hook** (auto-stops at hook end), **Play Track** (starts from `0:00.0` with **Pause** / **Resume Track**), dedicated **Stop** button (stops and resets playhead to `0:00.0`), and **Auto RMS** snap-back.
- Add **Manual Hook Start Override** (`Hook Start (s)` in both the Web-DAW Console and `--tk` fallback, plus `--hook-start <seconds>` in `hms_v31_patcher.py`) with early bounds validation and native SoundFile frame clamping.
- Add a loopback-only (`127.0.0.1` ephemeral port), token-gated HTTP byte-range audio streamer (`_LocalAudioPreviewServer` + `_QuietAudioHTTPServer`) for instant in-app scrubbing without base64 memory bloat or keep-alive abort noise.
- Add the **Visual Clip Queue** panel in the Web-DAW Console backed by cached `ffprobe` metadata (`inspect_render_clips`), displaying `shot1..shotN` preview badges, resolution, FPS, duration, `AUDIO MUTED` / probe-error indicators, total footage vs. hook length coverage, and drag-and-drop / `▲` / `▼` / `×` shot reordering synced live with **Include Clips**.
- Add **Persistent Studio Preferences** (`StudioPreferencesStore` in `hms_manifest.py`) stored atomically in `%LOCALAPPDATA%\Hook Management System\settings.json` for `renders_dir`, `output_dir`, `duration`, `exclude_patterns`, and window geometry (with explicit CLI `--output-dir` precedence, corrupt-JSON/missing-folder resilience, and a **Reset Defaults** control).
- Add packaged executable (`hms_master_gui.exe --list-runs` + `--selftest`) and isolated wheel install/import smoke-test gates to `.github/workflows/build.yml`.
- Add regression tests covering waveform/RMS analysis, manual hook start clamping & pre-mutation guards, CLI `--hook-start` conflict validation, loopback byte-range audio preview + 404 token guard, `StudioPreferencesStore` resilience, and Visual Clip Queue caching/ordering.

### Changed
- Update application labels, `pyproject.toml` (`3.18.0`), installer defaults, README, SOP runbook, and editor onboarding docs for HMS v3.18.
- Record manual DaVinci Resolve FCP 7 XML hook-video import verification for HMS v3.17.

## [v3.17] - 2026-12-14

### Added
- Add the **337 West Web-DAW Console** (`hms_web_gui.py` + `hms_web_ui.html`) built on PyWebView with responsive dark styling, `337west_icon.ico` window/header branding, live status LED, `Open` output folder button, in-app Rollback Snapshot History modal, and color-coded Diagnostic Stream.
- Add `--tk` CLI flag (and automatic fallback when `pywebview` is absent) to launch the classic Tkinter GUI.
- Add `AGENTS.md` engineering ruleset (matching `hms-stem-cleaner` standards) and mandatory `--selftest` drivers across all HMS modules (`hms_manifest.py`, `hms_safety.py`, `hms_metadata.py`, `hms_v31_patcher.py`, `hms_master_gui.py`, `hms_web_gui.py`, `build_exe.py`), wired into GitHub Actions CI.
- Add CLI flags `--image-only` and `--subtitles` alongside `--full-song` for headless backend access.
- Add regression tests for end-of-track RMS clamping, 30fps/60fps FCP 7 XML `<clipitem><out>` timebase alignment, interrupted rollback resumption, clip-before-output restore safety, atomic zero-byte protection, `probe_media` hardening, and `HMSWebBridge`.

### Changed
- Streamline both the Web-DAW Console and `--tk` GUI to focus exclusively on **Hook Videos**, hiding experimental full-song, image-only, and SRT controls from the GUI while retaining them in the backend/CLI.
- Strip `_master_mix` alongside `_master`, `_master_audio`, `_master_trimmed`, and `_trimmed` when deriving track slugs, falling back to `"track"` for empty/non-ASCII stems.
- Relax `numpy` dependency constraint to `>=1.23.5,<3.0.0` (compatible with Python 3.11 CI and Python 3.13/3.14 local environments), add `pywebview>=5.0.0`, and wire `337west_icon.ico` + `hms_web_ui.html` into PyInstaller and wheel packaging.
- Update application labels, installer defaults, README, SOP runbook, and onboarding docs to HMS v3.17.

### Fixed
- Clamp Step 0 RMS hook windows against native SoundFile frames (and re-validate full-song duration) so end-of-track hooks never trigger Step 2 short-reads after Step 1 clip renaming.
- Enforce atomic zero-byte-protected writes (`flush` + `os.fsync` + size verification + `os.replace`) for `.json`, `.txt`, `.srt`, `.xml`, and `.wav` outputs, replacing the hardcoded `< 1.0 MB` WAV check with exact PCM byte validation.
- Fix FCP 7 XML `<clipitem><out>` to match `<clipitem>`'s 24fps timebase for non-24fps source video clips while keeping `<file><duration>` in source FPS.
- Fix `RollbackStore` interrupted-restore (`status == "restoring"`) false collisions and reorder `restore_run` to rename clips before overwriting/unlinking `output/`.
- Snapshot Tkinter form variables on the main thread before spawning worker threads, lock concurrent step/recovery controls during active runs, and guard `SafeLogRedirector` against `None` stdout/stderr.
- Reject unsupported `.m4a` containers and malformed `.srt` files before creating a rollback run or renaming clips, harden `validate_slug` against traversal/Windows-illegal names, harden `probe_media` (`depth > 0`, 30s timeout, clear missing-`ffprobe` error), and prevent `verify_davinci_xml` crashes on malformed `<timebase>`.
- Pass `private_mode=False, storage_path=...` to `webview.start(...)` so WebView2 exits cleanly without temp-folder deletion warnings.

## [v3.16-experimental.2] - 2026-11-04

> Experimental testing release.

### Added
- Add full-song video timelines that play selected clips once at natural speed, trim the last clip at the song end, and require enough footage to cover the audio.
- Add `--full-song` CLI support for full-length video timelines.

## [v3.16-experimental.1] - 2026-11-03

> Very experimental testing release. The image-only lyric/comic-video and SRT workflow is not production-ready.

### Added
- Add an image-only lyric-video workflow for ordered JPEG/PNG stills, supporting hook-length or full-source-audio timelines.
- Add optional timed SRT subtitle sidecars, clipping and retiming cues to the hook window when needed.
- Validate FCP 7 XML timing and audio duration against the actual sequence length for image-only timelines.
- Include optional SRT sidecars in run backups and rollback restoration.

## [v3.15] - 2026-11-03

### Added
- Select render clips directly from the chosen renders folder to populate the include list; retain optional exclude patterns.

### Fixed
- Mute embedded render audio in generated Resolve timelines while keeping the trimmed master WAV linked on A1, avoiding broken embedded-audio clip references.
- Estimate Target BPM from each newly selected master WAV instead of carrying a previous track's value, and block BPM-dependent runs until estimation completes.
- Name trimmed master audio `<slug>_master_trimmed.wav` consistently in generated timelines, validation, and recovery manifests.
- Keep verify and restore compatible with existing `<slug>_master_audio.wav` outputs and recovery manifests.
- Strip recognized trailing master/trimmed suffixes from selected audio names to avoid duplicate segments in output filenames.

### Changed
- Update application and package labels for HMS v3.15.
- Update the Resolve workflow documentation for direct clip selection and muted embedded audio.

## [v3.14] - 2026-11-03

### Fixed
- Estimate Target BPM from each newly selected master WAV instead of carrying a previous track's value, and block BPM-dependent runs until estimation completes.
- Name trimmed master audio `<slug>_master_trimmed.wav` consistently in generated timelines, validation, and recovery manifests.
- Keep verify and restore compatible with existing `<slug>_master_audio.wav` outputs and recovery manifests.
- Strip recognized trailing master/trimmed suffixes from selected audio names to avoid duplicate segments in output filenames.

### Added
- Add regression tests for BPM estimation, output naming, and pending-estimation workflow guards.

### Changed
- Update application and package labels for HMS v3.14.

## [v3.13] - 2026-10-26
- Prevent full-pipeline dry runs from entering code that mutates files; dry-run checks are also enforced by individual processing steps.
- Stop broad render-folder renaming by requiring explicit clip include patterns, with optional exclusions and explicit ordering for UUID-named clips.
- Keep unselected files untouched, preserve selected clips' source extensions, and block collisions with files outside the selection.

### Added
- Add regression tests for dry-run safety, render filtering, rename collisions, clip ordering, and pipeline selection.

### Changed
- Update application and package labels for HMS v3.13.

## [v3.12] - 2026-10-26

### Added
- Windows installer and Python wheel/source distributions attached to tagged GitHub releases.

### Changed
- Updated application, documentation, and build labels for the v3.12 release.

## [v3.11] - 2026-10-26

### Added
- Selectable output directory in the GUI and `--output-dir` CLI support, including verification and recovery backup routing.

### Changed
- Updated application, documentation, and build labels for the v3.11 release.
- Automated Windows release builds use Python 3.11.

## [v3.1] - 2026-10-23

### Added
- Selectable output directory in the GUI and `--output-dir` support for CLI execution and verification.
- GUI safety controls for dry-run, snapshot history, rollback, and restoring a selected run.
- CLI bootstrap and run-history commands, including dry-run, verification, rollback, and restore operations.
- Per-run manifests, rename maps, output backups, and guarded recovery through reusable safety and metadata modules.
- ffprobe-backed source metadata and linked source audio on a separate timeline lane.

### Fixed
- GUI dry-run checkbox initialization so the application starts cleanly.

### Changed
- Updated the Resolve import and recovery documentation for HMS v3.1.
- Verified that the generated FCP 7 XML imports successfully into DaVinci Resolve.
- Integrated the XML validator into the CLI module to keep the repository layout compact.

## [v3.09] - 2026-10-23

### Added
- Production hardening pass for the main HMS GUI and pipeline flow.
- ffprobe-based media probing for real audio and video metadata validation.
- ET XML generation and safer XML assembly for DaVinci Resolve import.
- Resolve-oriented FCP 7 XML with source video dimensions and frame rates, per-shot audio detection, and synchronized video/audio clip links.
- A separate A1 master-audio lane and A2 embedded-shot-audio lane when render clips contain audio.
- Unique sequence identifiers and stricter metadata handling.
- Reel metadata with ffprobe-derived source video dimensions and frame rates.
- Safe two-phase temp renaming strategy to prevent overwrite risk during shot sequencing.
- Audio length verification and BPM/duration validation guards.
- Optional GUI stdout guard for execution environments that prefer cleaner console behavior.

### Fixed
- Audio short-read validation and clipping issues in the trimmed WAV workflow.
- XML escaping and metadata mismatches in generated timeline output.
- Unsafe rename behavior during shot sequencing.
- Overwrite and collision risk in the render renaming process.
- Inconsistent source samplerate/channel values in generated FCP XML.

### Changed
- Consolidated the runtime app around the `hms_master_gui.py` production pipeline.
- Tightened build validation and packaging expectations for the Windows release flow.

---

## [v3.0.0] - 2026-10-19

### Added
- Unified Tkinter GUI and dark theme interface.
- RMS sliding-window hook detector with relative timeline sync.
- Sub-second 24-bit PCM WAV trimmer bypassing BWF chunk issues.
- Gapless 24fps FCP 7 XML generator with transient beat pins.
- Headless timeline validator for generated FCP 7 XML.
- Automated Windows PyInstaller build and release packaging flow.

### Changed
- Finalized the v3.0.0 production architecture and documentation set.

---

## [v2.6.0] - 2026-10-15

### Added
- Interactive directory browsing with native Tkinter file dialogs.
- Executable builder scripts for packaging the GUI into a standalone Windows binary.
- PyInstaller dependency manifest updates.

### Fixed
- Path validation and selection handling for custom folders outside `C:\renders\`.

---

## [v2.5.0] - 2026-10-15

### Added
- Master GUI control panel for the full workflow.
- Track isolation protocol and metadata safety rules.
- Sub-second trimmed audio output.
- Revision tagging in generated XML outputs.
- Live logging and runtime diagnostics.

---

## [v2.0.0] - 2024-10-14

### Added
- FCP 7 XML (`xmeml v5`) engine.
- Track-aware transient engine and beat marker import.
- Sequential shot renamer for render ordering.

---

## [v1.0.0] - 2026-10-10

### Added
- Initial proof-of-concept CLI workflow for Suno AI audio and DaVinci Resolve alignment.
