# 337 West Productions — HMS Operator Runbook

**Document ID:** SOP-HMS-001
**Project:** Hook Management System (HMS) v3.19
**Target Platform:** DaVinci Resolve Free (v18.5+ / v19.x / v20.x) on Windows 10/11
**Interchange Formats:** OpenTimelineIO (`.otio`, recommended — native `2.0` Stereo `A1` + ruler beat markers) & Apple Final Cut Pro 7 XML (`xmeml v5`, legacy fallback)
**Timeline Standard:** Source-derived resolution | 24.0 fps | 40.000s hook by default (configurable Hook Length)

This runbook covers the daily hook-video production workflow: set up the project, run HMS, verify the generated sequence, import it into DaVinci Resolve, and recover or correct a failed run. It keeps the final delivery/export settings in the same guide so operators can move seamlessly from generation to final export.

---

## 1. Before you start

### Required inputs

- A valid master audio source
- A render directory with sequenced video shots
- `ffprobe` on `PATH`
- A Windows 10/11 machine with DaVinci Resolve Free installed

### Expected HMS outputs

Before opening Resolve, confirm that HMS generated the expected files in the selected output folder:

- `<slug>_davinci_timeline.otio` — OpenTimelineIO timeline (**recommended** for Resolve v18.5+: imports `V1` video, automatic **`2.0` Stereo `A1`**, and Blue beat markers directly on the timeline ruler in one step)
- `<slug>_davinci_timeline.xml` — Final Cut Pro 7 interchange XML (`xmeml` v5) legacy fallback
- `<slug>_master_trimmed.wav` — 24-bit PCM WAV trimmed to the selected hook window (written atomically with PCM byte verification)
- `<slug>_thebeats.txt` — transient beat timestamps
- `<slug>_hooktimestamp.txt` — hook window start, end, and duration
- `shot1` through `shotN` — the final ordered video renders, retaining their source extensions

If a custom **Output Dir** is chosen in the HMS GUI or passed via `--output-dir`, use that folder instead of the default `output/` location for the timeline, trimmed master WAV, and beat files. Selecting a new master audio track (`.wav`, `.flac`, `.mp3`, `.ogg`) estimates its BPM into the GUI's **Target BPM** field; verify or adjust the estimate as needed. When HMS derives the slug, it removes recognized trailing suffixes (`_master`, `_master_audio`, `_master_trimmed`, `_master_mix`, `_trimmed`) to avoid duplicated master-name segments in outputs.

### Project and file safety checks

- Choose the intended video clips from the file picker after selecting the render directory, or use **Choose Files** to revise the selection.
- Confirm **Include Clips** is not blank; HMS blocks blank include patterns before generating or renaming output.
- Use `--exclude` or **Exclude Clips** for optional filename patterns that should be skipped.
- Use **DRY RUN** or `--dry-run` before a production run when validating clip selection or ordering.

---

## 2. Run HMS safely

### GUI workflow (337 West Web-DAW Console)

1. Launch `python hms_master_gui.py` (or `hms`; pass `--tk` to use the classic Tkinter fallback).
2. Click **Browse Audio** to select the master audio file (`.wav`, `.flac`, `.mp3`, `.ogg`) and wait for automatic waveform analysis and **Target BPM** estimation to finish.
3. Optional: Use **Play Hook**, **Play Track** (starts from `0:00.0`, pauses/resumes in place), and **Stop** (resets playhead to `0:00.0`) in the **Waveform & Hook Audition** strip to preview the detected hook window; drag the waveform or enter **Hook Start (s)** to override the auto RMS window (or click **Auto RMS** to reset).
4. Click **Browse Folder** for **Renders Dir** and select the intended video clips in the file picker (or click **Choose Files** anytime to adjust the selection). Use the **Visual Clip Queue** on the right to inspect each clip's `ffprobe` resolution, FPS, duration, and footage coverage, and drag-and-drop or use `▲`/`▼`/`×` to reorder or trim the shot sequence.
5. Set **Output Dir** if needed (click **Open** to jump straight to the output folder in Explorer). HMS remembers your last-used folders, exclude patterns, Hook Length, and window size automatically (use **Reset Defaults** to clear saved preferences).
6. Add optional **Exclude Clips** patterns if some files should be skipped, and verify **Track Slug**, **Target BPM**, **Hook Length (s)**, and **Hook Start (s)**.
7. Enable **DRY RUN** and click **RUN COMPLETE HOOK PIPELINE (STEPS 0 → 4)** to preview planned renames and outputs in the Diagnostic Stream.
8. When the preview looks right, turn off **DRY RUN**, run the pipeline again, and review the log output.

### CLI workflow

```powershell
python hms_v31_patcher.py --dry-run --audio "C:\audio\track.wav" --renders "C:\renders" --slug track --include "shot_2a*" --include "shot_2b*" --exclude "*_final*" --output-dir "D:\HMS\output"
python hms_v31_patcher.py --audio "C:\audio\track.wav" --renders "C:\renders" --slug track --include "shot_2a*" --include "shot_2b*" --output-dir "D:\HMS\output"
python hms_v31_patcher.py --verify-only --slug track --renders "C:\renders" --output-dir "D:\HMS\output"
```

Important notes:

- Exact filenames are processed in the order entered.
- Unmatched files are left untouched.
- The dry-run guard applies to individual steps as well as the full pipeline.
- `--verify-only` checks output integrity and cross-checks `_hooktimestamp.txt` against XML sequence duration without rewriting files.
- Experimental whole-song / still-image / SRT options (`--full-song`, `--image-only`, `--subtitles`) remain available via CLI for testing only and are intentionally hidden from the desktop GUI.

---

## 3. Recovery and rollback before import

HMS stores run history under `rollback/run_NNN/` in the application's working directory (normally the project root), with manifests, rename maps, and backups of prior output files. Keep this folder with the same project/working directory used for the run.

Use either:

- the GUI controls (**ROLLBACK LAST RUN** / **RESTORE RUN...**), or
- CLI recovery commands:

```powershell
python hms_v31_patcher.py --rollback
python hms_v31_patcher.py --restore run_003
```

Recovery is safety-checked and will stop if required renamed shots or backups are missing, or if a restore would overwrite an existing file unexpectedly. Treat run history as local recovery data, not an independent backup: protect a copy of the `rollback/` folder and the source media separately.

---

## 4. DaVinci Resolve setup

> Warning: DaVinci Resolve Free locks the project timebase once media or a timeline is imported. Set the project to 24 fps before bringing in any assets.

1. Launch DaVinci Resolve Free.
2. Create a new project named `HMS_<SLUG>_MASTER`.
3. Open **Project Settings** (`Shift + 9`).
4. Under **Master Settings > Timeline Format**:
   - Timeline resolution: match the final output target
   - Pixel aspect ratio: `Square`
   - Timeline frame rate: `24`
   - Playback frame rate: `24`
5. Save the project.

---

## 5. Import the HMS Timeline into Resolve

1. Ensure the **Edit** page (`Shift + 4`) or **Media** page (`Shift + 2`) is active.
2. Open the import dialog with `Ctrl + Shift + I`.
3. Navigate to the output folder that contains the generated timelines.
4. Select **`<slug>_davinci_timeline.otio`** (recommended for Resolve v18.5+) and click **Open**. *(Use `<slug>_davinci_timeline.xml` only if you need legacy FCP 7 XML — note that Resolve's FCP 7 XML importer defaults `A1` to `1.0` Mono, so right-click the `A1` track header → **Change Track Type to → Stereo** after XML import.)*

When the **Load OTIO / Load XML** dialog appears, use:

| Dialog option | Setting |
| :--- | :--- |
| Timeline Name | Leave default |
| Automatically set project settings | Unchecked |
| Automatically import source clips into media pool | Checked |
| Ignore file extensions when matching | Unchecked |
| Use sizing information | Checked |
| Link to source camera files | Unchecked |

Then click **OK**.

---

## 6. Post-import validation checklist

Use the Edit page and confirm all of the following:

- [ ] Hook timeline ruler ends at `00:00:40:00` (960 frames), or at your configured Hook Length
- [ ] Audio begins at frame 0 and matches the trimmed master WAV
- [ ] Trimmed master audio sits on A1 as **`2.0` Stereo** (automatic with `.otio`; if using legacy `.xml`, right-click `A1` → **Change Track Type to → Stereo**); embedded render audio is excluded and no shot-audio clips appear on A2
- [ ] Shots appear in order from `shot1` to `shotN` with no black filler gaps
- [ ] Blue marker pins span the full hook window and align with transient peaks
- [ ] Sequence name and revision metadata are visible in the XML root and clip metadata

If any clips show as **Media Offline**:

1. Open the **Media Pool**.
2. Select the affected clips.
3. Right-click and choose **Relink Selected Clips**.
4. Point Resolve to the render directory or output folder as needed.
5. Confirm the relink.

---

## 7. Final delivery / export settings

When the edit is approved, export the completed cut from the **Deliver** page (`Shift + 8`):

- Format: `MP4`
- Codec: `H.264`
- Resolution: `1920 x 1080 HD`
- Frame rate: `24`
- Audio: `AAC 320 Kbps` or `Linear PCM`

Add to the render queue and render all.

---

## 8. Release verification checklist

The current tag-triggered GitHub Actions workflow runs all module self-tests and repository regression tests, builds the executable, portable ZIP, installer, wheel, and source archive, smoke-tests the packaged EXE (`--list-runs` / `--selftest`) and wheel install/import path, and checks that expected files exist. It does not launch the desktop WebView GUI interactively or import a generated timeline into Resolve. The workflow publishes a non-draft release directly from a version tag; it does not provide a staged candidate review.

Before creating a release tag, close these validation gaps against the exact candidate commit and artifacts:

- Run all module self-tests (`python <module>.py --selftest` for `hms_manifest.py`, `hms_safety.py`, `hms_metadata.py`, `hms_v31_patcher.py`, `hms_master_gui.py`, `hms_web_gui.py`, `build_exe.py`) and `python -m unittest discover -s tests -v`.
- On a clean Windows environment, launch the packaged EXE (Web-DAW Console and `--tk` fallback) and smoke-test waveform audition, Visual Clip Queue reordering, dry run, and verify-only.
- Inspect the portable ZIP and installer contents and confirm version labels match the `v3.19` tag.
- Exercise include/exclude ordering and a custom output directory with representative media.
- Complete a restore drill using a disposable run with both pre-existing output files and renamed clips; confirm the restore returns each item to its prior state.
- Keep the working-directory `rollback/` folder available for recovery, but exclude it from source and release artifacts; test recovery when a backup or destination is missing or occupied. The app restore covers run outputs and clip renames; it is not a documented rollback mechanism for published installers or releases.
- Import the generated `.otio` (and `.xml` fallback) and verify media relinking in the current production Resolve version before release approval.

These are release gates for packaged HMS builds. Both `.otio` (`V1` video + automatic `2.0` Stereo `A1` + Blue ruler markers) and FCP 7 XML fallback were manually verified in DaVinci Resolve on HMS v3.19; re-confirm Resolve import whenever timeline generation logic changes before tagging a new production release.

---
