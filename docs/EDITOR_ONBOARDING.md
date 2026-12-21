# HMS Editor / Operator Onboarding (v3.19)

This guide is for new operators and editors working with the **Hook Management System (HMS v3.19)** hook-video pipeline for the first time: prepare media, run HMS safely in the **337 West Web-DAW Console**, confirm the generated timeline, and know how to recover.

## 1. Prerequisites

Before you begin, confirm that all of the following are in place:

- Windows 10/11 with the HMS project checked out locally
- Python 3.10+ installed
- `ffprobe` on `PATH`
- DaVinci Resolve Free installed for import and review
- A valid master audio file and a render folder with the final shots
- Access to a working copy of the project and its intended output location

## 2. First-run checklist

1. Open the repository root in PowerShell. Keep the same working directory for the run and its later recovery commands; run history is stored under `rollback/` relative to that directory.
2. Create and activate a virtual environment:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip setuptools wheel
pip install -r requirements.txt
```

3. Launch the HMS 337 West Web-DAW Console (or pass `--tk` for the classic Tkinter fallback):

```powershell
python hms_master_gui.py
```

4. Click **Browse Audio** to choose the master audio file (`.wav`, `.flac`, `.mp3`, `.ogg`) and wait for waveform analysis and **Target BPM** auto-estimation to finish.
5. Optional: Use **Play Hook**, **Play Track**, and **Stop** in the **Waveform & Hook Audition** strip to audition the audio; drag the waveform or type **Hook Start (s)** to override the auto RMS window (or click **Auto RMS** to reset).
6. Click **Browse Folder** for **Renders Dir**, then select the intended video clips in the picker that opens (use **Choose Files** to revise the selection). Review clip resolution, FPS, duration, and footage coverage in the **Visual Clip Queue** on the right, and drag-and-drop or use `▲`/`▼`/`×` to adjust shot order. Add **Exclude Clips** only if needed.
7. Set **Output Dir** (or pass `--output-dir`) if you are not writing to the default `output/` path. HMS remembers your last-used folders, exclude patterns, Hook Length, and window size automatically (use **Reset Defaults** to restore defaults).
8. Start with **DRY RUN** enabled.
9. Review the planned selection and order in the Diagnostic Stream. If correct, disable **DRY RUN** and run the pipeline again to write outputs. *(Experimental full-song, image-only, and SRT modes are CLI-only and intentionally hidden from the desktop GUI.)*

## 3. Safe execution habits

- Do not leave the include list blank.
- Select only the final shot set in the include picker or enter explicit include patterns.
- Exact filenames are processed in the order entered; unmatched files remain untouched.
- Use exclude patterns only when you need to skip a known subset.
- Run a dry run before a production pass whenever you are changing shot order or using a new output folder.
- Review the log before moving on; if the pipeline reports a mismatch, stop and fix the file selection before continuing.
- Treat `rollback/` as local recovery data and keep a protected copy; it is not a substitute for backing up source media or project files.

## 4. What good output looks like

A healthy HMS run should produce:

- `<slug>_master_trimmed.wav` — trimmed 24-bit stereo master audio
- `<slug>_thebeats.txt` — beat marker timestamps
- `<slug>_davinci_timeline.otio` — primary DaVinci Resolve v18.5+ timeline (V1 video + automatic `2.0` Stereo `A1` + Blue beat markers on the ruler)
- `<slug>_davinci_timeline.xml` — FCP 7 XML (`xmeml v5`) legacy fallback
- ordered shot files with their source extensions and no unexpected collisions

Use **VERIFY ONLY** or the `--verify-only` CLI option to check existing output without rewriting it. A successful HMS run does not replace the Resolve import and timeline checks below.

## 5. Resolve import and verification

After HMS finishes:

1. Open a new Resolve project named `HMS_<SLUG>_MASTER`.
2. Set the project timebase to `24 fps` before importing.
3. Import `<slug>_davinci_timeline.otio` from the output directory (`Ctrl + Shift + I`) for automatic `2.0` Stereo `A1` and Blue ruler beat markers. *(If using `<slug>_davinci_timeline.xml` fallback instead, right-click `A1` → **Change Track Type to → Stereo** after import.)*
4. Confirm the sequence ends at `00:00:40:00`, `A1` shows **`2.0`**, and the audio begins at frame 0.
5. Check that the shots are ordered correctly and the markers align with the hook window.
6. If clips appear as offline, relink them to the render directory or the selected output folder.

## 6. Recovery and rollback

If a run needs to be undone, use the console's **ROLLBACK LAST**, **LIST RUNS**, or **RESTORE RUN** controls (which open the in-app Snapshot History modal) or the CLI:

```powershell
python hms_v31_patcher.py --rollback
python hms_v31_patcher.py --restore run_003
```

Confirm the run ID and restore target before proceeding. HMS stops if required backups or renamed shots are missing or if restoring would overwrite an unexpected file. Recovery is for HMS run outputs and clip renames; it does not roll back a published installer or release.

## 7. Before a release or handoff

Before a new build is published or handed off, follow the runbook's **Release verification checklist**. At minimum, verify that the candidate launches, run regression and dry-run/verify-only checks, exercise restore on a disposable run, and import the timeline into the current production Resolve version.

This guide covers routine operator behavior; package creation and release approval remain maintainer responsibilities.
