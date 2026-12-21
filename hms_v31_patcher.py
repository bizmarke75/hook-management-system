"""Command-line entry point for HMS pipeline and recovery operations."""

import argparse
import json
import logging
import os
import sys
import tempfile
import urllib.parse
from pathlib import Path
from xml.etree import ElementTree as ET

from hms_manifest import write_text_atomic
from hms_safety import LEGACY_MASTER_AUDIO_SUFFIX, MASTER_AUDIO_SUFFIX

logger = logging.getLogger(__name__)


def verify_davinci_xml(xml_path_str: str) -> bool:
    """
    Audits timeline XML schema, gapless video continuity, audio integrity,
    and transient marker frame boundaries against the sequence duration.
    """
    xml_path = Path(xml_path_str).resolve()
    print(f"[RUN] Auditing timeline XML: {xml_path}")

    if not xml_path.exists():
        print(f"[ERROR] File does not exist on disk: {xml_path}")
        return False

    try:
        tree = ET.parse(xml_path)
        root = tree.getroot()
    except ET.ParseError as e:
        print(f"[ERROR] XML Parse Error: {str(e)}")
        return False

    # 1. Rate & Sequence Validation
    rate_node = root.find(".//rate/timebase")
    if rate_node is None:
        print("[ERROR] Missing <rate><timebase> node in sequence.")
        return False

    raw_fps = (rate_node.text or "").strip()
    try:
        fps = int(raw_fps)
    except ValueError:
        print(f"[ERROR] Invalid <rate><timebase> value: '{raw_fps}'.")
        return False
    if fps != 24:
        print(f"[ERROR] Timebase mismatch: Expected 24 fps, found {fps} fps.")
        return False
    print(f"[INFO] Timebase confirmed: {fps} fps.")
    try:
        sequence_frames = int(root.findtext("./sequence/duration", "0").strip())
    except ValueError:
        print("[ERROR] Invalid sequence duration.")
        return False
    if sequence_frames <= 0:
        print("[ERROR] Sequence duration must be positive.")
        return False

    # 2. Video Track & Gapless Continuity Check
    video_tracks = root.findall("./sequence/media/video/track")
    audio_tracks = root.findall("./sequence/media/audio/track")
    if len(video_tracks) != 1 or len(audio_tracks) not in (1, 2):
        print(
            "[ERROR] Expected one video lane, a master audio lane, and at most one shot-audio lane; "
            f"found {len(video_tracks)} video lane(s) and {len(audio_tracks)} audio lane(s)."
        )
        return False

    video_clips = video_tracks[0].findall("clipitem")
    if not video_clips:
        print("[ERROR] No video <clipitem> elements found in timeline.")
        return False

    print(f"[INFO] Auditing {len(video_clips)} video clip segments...")
    current_timeline_frame = 0

    for idx, clip in enumerate(video_clips, start=1):
        name = clip.findtext("name", f"shot_{idx}")
        start_txt = clip.findtext("start", "-1").strip()
        end_txt = clip.findtext("end", "-1").strip()

        try:
            start_frame = int(start_txt)
            end_frame = int(end_txt)
        except ValueError:
            print(f"[ERROR] Non-integer start/end frame on video clip '{name}': start='{start_txt}', end='{end_txt}'")
            return False

        if start_frame != current_timeline_frame:
            gap = start_frame - current_timeline_frame
            print(f"[ERROR] Track continuity violation at clip {idx} ('{name}'): Expected start {current_timeline_frame}, found {start_frame} (Gap/Overlap: {gap} frames)")
            return False

        clip_duration = end_frame - start_frame
        if clip_duration <= 0:
            print(f"[ERROR] Invalid clip duration for '{name}': {clip_duration} frames.")
            return False

        file_node = clip.find("file")
        video_characteristics = clip.find("./file/media/video/samplecharacteristics")
        try:
            width = int(video_characteristics.findtext("width", "0")) if video_characteristics is not None else 0
            height = int(video_characteristics.findtext("height", "0")) if video_characteristics is not None else 0
        except ValueError:
            width = height = 0
        if width <= 0 or height <= 0:
            print(f"[ERROR] Missing real video dimensions in media metadata for '{name}'.")
            return False
        if clip.find("./file/media/video/samplecharacteristics/rate/timebase") is None:
            print(f"[ERROR] Missing source frame rate metadata for '{name}'.")
            return False

        pathurl = file_node.findtext("pathurl") if file_node is not None else None
        if pathurl:
            parsed = urllib.parse.urlparse(pathurl)
            file_disk_path = urllib.parse.unquote(parsed.path)
            if os.name == "nt" and file_disk_path.startswith("/"):
                file_disk_path = file_disk_path[1:]
            if not Path(file_disk_path).exists():
                print(f"[WARN] Video asset on disk not found: {file_disk_path}")

        current_timeline_frame = end_frame

    if current_timeline_frame != sequence_frames:
        print(
            f"[ERROR] Total video frame count mismatch: expected {sequence_frames} "
            f"frames from the sequence, got {current_timeline_frame}."
        )
        return False
    print(f"[INFO] Video continuity verified: 0 to {sequence_frames} frames (gapless).")

    # 3. Audio Track Validation
    master_audio_clips = audio_tracks[0].findall("clipitem")
    if len(master_audio_clips) != 1:
        print(f"[ERROR] Expected one master audio clip on A1, found {len(master_audio_clips)}.")
        return False

    audio_clip = master_audio_clips[0]
    master_audio_name = audio_clip.findtext("name", "")
    if not master_audio_name.endswith((MASTER_AUDIO_SUFFIX, LEGACY_MASTER_AUDIO_SUFFIX)):
        print("[ERROR] The first audio lane must contain the master audio WAV.")
        return False
    raw_dur = audio_clip.findtext("duration", "-1").strip()

    # Guard against un-interpolated template placeholders
    if raw_dur.startswith("{") and raw_dur.endswith("}"):
        print(f"[ERROR] XML Template Leak Detected: Audio <duration> contains literal placeholder '{raw_dur}' instead of evaluated frame count.")
        return False

    try:
        a_dur = int(raw_dur)
    except ValueError:
        print(f"[ERROR] Invalid integer for audio duration node: '{raw_dur}'")
        return False

    if a_dur != sequence_frames:
        print(
            f"[ERROR] Audio duration mismatch: expected {sequence_frames} frames, "
            f"found {a_dur}."
        )
        return False

    file_channels = (audio_clip.findtext("./file/media/audio/channelcount") or "").strip()
    track_out_ch = (audio_tracks[0].findtext("outputchannelindex") or "").strip()
    if file_channels == "2" and track_out_ch == "1":
        print(
            "[ERROR] Stereo master audio track must not declare <outputchannelindex>1</outputchannelindex> "
            "(forces 1.0 Mono in DaVinci Resolve)."
        )
        return False

    channel_label = f"Stereo (2.0)" if file_channels == "2" else "Mono/Legacy"
    print(
        f"[INFO] Audio track duration confirmed: {a_dur} frames "
        f"({a_dur / fps:.3f}s @ {fps}fps, {channel_label})."
    )

    # Verify the master WAV and preserve validation for legacy linked shot audio.
    audio_url = audio_clip.findtext(".//file/pathurl")
    if audio_url:
        parsed_audio = urllib.parse.urlparse(audio_url)
        audio_disk_path = urllib.parse.unquote(parsed_audio.path)
        if os.name == "nt" and audio_disk_path.startswith("/"):
            audio_disk_path = audio_disk_path[1:]
        if Path(audio_disk_path).exists():
            file_size_mb = Path(audio_disk_path).stat().st_size / (1024 * 1024)
            print(f"[INFO] Master audio located: {Path(audio_disk_path).name} ({file_size_mb:.2f} MB)")
        else:
            print(f"[WARN] Master audio file referenced but not present at: {audio_disk_path}")

    shot_audio_by_id = {}
    if len(audio_tracks) == 2:
        shot_audio_items = audio_tracks[1].findall("clipitem")
        shot_audio_by_id = {item.get("id"): item for item in shot_audio_items}
        if len(shot_audio_by_id) != len(shot_audio_items):
            print("[ERROR] Duplicate clip IDs found on the shot-audio lane.")
            return False

    for video_clip in video_clips:
        video_id = video_clip.get("id")
        video_links = {
            link.findtext("linkclipref")
            for link in video_clip.findall("link")
        }
        if video_id not in video_links:
            print(f"[ERROR] Video clip '{video_id}' is missing its self-link.")
            return False

        audio_link_ids = {
            link.findtext("linkclipref")
            for link in video_clip.findall("link")
            if link.findtext("mediatype") == "audio"
        }
        source_has_audio = video_clip.find("./file/media/audio") is not None
        if audio_link_ids and not source_has_audio:
            print(f"[ERROR] Video clip '{video_id}' links audio but has no embedded audio stream.")
            return False
        if len(audio_link_ids) > 1:
            print(f"[ERROR] Video clip '{video_id}' has multiple linked source-audio clips.")
            return False
        for audio_id in audio_link_ids:
            shot_audio = shot_audio_by_id.get(audio_id)
            if shot_audio is None:
                print(f"[ERROR] Video clip '{video_id}' links to missing shot-audio clip '{audio_id}'.")
                return False
            reciprocal_links = {
                link.findtext("linkclipref")
                for link in shot_audio.findall("link")
            }
            if video_id not in reciprocal_links or audio_id not in reciprocal_links:
                print(f"[ERROR] Video/audio link pair '{video_id}' and '{audio_id}' is incomplete.")
                return False
            video_file = video_clip.find("file")
            audio_file = shot_audio.find("file")
            if (
                video_file is None
                or audio_file is None
                or video_file.get("id") != audio_file.get("id")
            ):
                print(f"[ERROR] Video/audio pair '{video_id}' and '{audio_id}' does not share its source file.")
                return False
            if shot_audio.findtext("start") != video_clip.findtext("start"):
                print(f"[ERROR] Video/audio pair '{video_id}' and '{audio_id}' are not timeline-synchronized.")
                return False

    for audio_id, shot_audio in shot_audio_by_id.items():
        if not any(
            link.findtext("linkclipref") == audio_id
            for clip in video_clips
            for link in clip.findall("link")
        ):
            print(f"[ERROR] Shot-audio clip '{audio_id}' has no linked video clip.")
            return False
    if shot_audio_by_id:
        print(f"[INFO] Verified {len(shot_audio_by_id)} linked source-audio clip(s) on A2.")

    # 4. Marker Integrity Check
    markers = root.findall(".//marker")
    print(f"[INFO] Auditing {len(markers)} timeline markers...")

    if not markers:
        print("[WARN] No transient beat markers detected in XML.")
    else:
        out_of_bounds = 0
        for marker in markers:
            m_in_txt = marker.findtext("in", "-1").strip()
            try:
                m_in = int(m_in_txt)
            except ValueError:
                print(f"[ERROR] Invalid marker frame value: '{m_in_txt}'")
                return False

            if m_in < 0 or m_in >= sequence_frames:
                out_of_bounds += 1

        if out_of_bounds > 0:
            print(
                f"[ERROR] {out_of_bounds} marker(s) fall outside the "
                f"{sequence_frames}-frame timeline window."
            )
            return False

        print(
            f"[INFO] Marker audit: {len(markers)} transient pins verified within "
            f"0 <= frame < {sequence_frames}."
        )

    print("[SUCCESS] XML timeline verification passed with zero schema or continuity errors.")
    return True


def verify_davinci_otio(otio_path_str: str) -> bool:
    """Audit an OpenTimelineIO (.otio) timeline for Resolve v18.5+ stereo and marker integrity."""
    otio_path = Path(otio_path_str).resolve()
    print(f"[RUN] Auditing OpenTimelineIO timeline: {otio_path}")

    if not otio_path.is_file():
        print(f"[ERROR] OTIO file does not exist on disk: {otio_path}")
        return False

    try:
        data = json.loads(otio_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[ERROR] OTIO JSON parse error: {exc}")
        return False

    if not isinstance(data, dict) or data.get("OTIO_SCHEMA") != "Timeline.1":
        print("[ERROR] OTIO root must be a Timeline.1 object.")
        return False

    global_start = data.get("global_start_time") or {}
    try:
        fps = float(global_start.get("rate", 0))
    except (TypeError, ValueError):
        fps = 0.0
    if abs(fps - 24.0) > 1e-6:
        print(f"[ERROR] OTIO timebase mismatch: expected 24.0 fps, found {fps}.")
        return False

    tracks_stack = data.get("tracks")
    if not isinstance(tracks_stack, dict) or tracks_stack.get("OTIO_SCHEMA") != "Stack.1":
        print("[ERROR] OTIO missing valid Stack.1 tracks container.")
        return False

    children = tracks_stack.get("children") or []
    video_tracks = [t for t in children if isinstance(t, dict) and t.get("kind") == "Video"]
    audio_tracks = [t for t in children if isinstance(t, dict) and t.get("kind") == "Audio"]
    if len(video_tracks) != 1 or len(audio_tracks) != 1:
        print(
            f"[ERROR] Expected 1 Video track and 1 Audio track in OTIO; "
            f"found {len(video_tracks)} Video and {len(audio_tracks)} Audio."
        )
        return False

    video_clips = video_tracks[0].get("children") or []
    if not video_clips:
        print("[ERROR] No video clips found on OTIO Video 1 track.")
        return False

    total_video_frames = 0.0
    for idx, clip in enumerate(video_clips, start=1):
        if not isinstance(clip, dict) or clip.get("OTIO_SCHEMA") != "Clip.2":
            print(f"[ERROR] Invalid OTIO video clip entry at index {idx}.")
            return False
        dur_obj = ((clip.get("source_range") or {}).get("duration")) or {}
        try:
            clip_frames = float(dur_obj.get("value", 0))
            clip_rate = float(dur_obj.get("rate", 0))
        except (TypeError, ValueError):
            clip_frames = clip_rate = 0.0
        if clip_frames <= 0 or abs(clip_rate - 24.0) > 1e-6:
            print(f"[ERROR] Invalid OTIO video clip timing on '{clip.get('name', idx)}'.")
            return False
        total_video_frames += clip_frames

    audio_track = audio_tracks[0]
    resolve_audio_meta = (audio_track.get("metadata") or {}).get("Resolve_OTIO") or {}
    audio_type = resolve_audio_meta.get("Audio Type")
    if audio_type not in ("Stereo", "Mono"):
        print(f"[ERROR] OTIO Audio 1 missing valid Resolve_OTIO Audio Type (got {audio_type!r}).")
        return False

    audio_clips = audio_track.get("children") or []
    if len(audio_clips) != 1:
        print(f"[ERROR] Expected 1 master audio clip on OTIO Audio 1, found {len(audio_clips)}.")
        return False
    audio_clip = audio_clips[0]
    audio_name = str(audio_clip.get("name") or "")
    if not audio_name.endswith((MASTER_AUDIO_SUFFIX, LEGACY_MASTER_AUDIO_SUFFIX)):
        print(f"[ERROR] OTIO Audio 1 must reference the master audio WAV (got {audio_name!r}).")
        return False
    a_dur_obj = ((audio_clip.get("source_range") or {}).get("duration")) or {}
    try:
        audio_frames = float(a_dur_obj.get("value", -1))
    except (TypeError, ValueError):
        audio_frames = -1.0
    if abs(audio_frames - total_video_frames) > 1e-3:
        print(
            f"[ERROR] OTIO audio duration mismatch: expected {total_video_frames} frames, "
            f"found {audio_frames}."
        )
        return False

    markers = tracks_stack.get("markers") or []
    for marker in markers:
        if not isinstance(marker, dict) or marker.get("OTIO_SCHEMA") != "Marker.2":
            print("[ERROR] Invalid Marker.2 entry in OTIO timeline ruler markers.")
            return False
        m_start = ((marker.get("marked_range") or {}).get("start_time")) or {}
        try:
            frame_val = float(m_start.get("value", -1))
        except (TypeError, ValueError):
            frame_val = -1.0
        if frame_val < 0 or frame_val >= total_video_frames:
            print(
                f"[ERROR] OTIO ruler marker '{marker.get('name', '')}' frame {frame_val} "
                f"is outside [0, {total_video_frames})."
            )
            return False

    print(
        f"[SUCCESS] OTIO timeline verified: {len(video_clips)} video clip(s), "
        f"{int(round(total_video_frames))} frames @ 24fps, Audio 1={audio_type}, "
        f"{len(markers)} ruler marker(s)."
    )
    return True


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="HMS run history and recovery")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--rollback",
        action="store_true",
        help="restore the latest completed or failed run",
    )
    actions.add_argument(
        "--restore",
        metavar="RUN_ID",
        help="restore a specific run, such as run_003",
    )
    actions.add_argument(
        "--verify-only",
        action="store_true",
        help="verify existing outputs without changing files",
    )
    actions.add_argument(
        "--verify",
        action="store_true",
        help="print a verification-mode notice before opening the GUI",
    )
    actions.add_argument(
        "--list-runs",
        action="store_true",
        help="display available run snapshots",
    )
    actions.add_argument(
        "--selftest",
        action="store_true",
        help="run localized module self-tests",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show planned operations without writing or renaming",
    )
    parser.add_argument("--audio", help="master audio source path")
    parser.add_argument("--renders", help="directory containing render clips")
    parser.add_argument(
        "--include",
        dest="include_patterns",
        action="append",
        metavar="GLOB",
        help="shot filename or glob to include; repeat for multiple patterns (required for pipeline runs)",
    )
    parser.add_argument(
        "--exclude",
        dest="exclude_patterns",
        action="append",
        metavar="GLOB",
        help="shot filename or glob to exclude; repeat for multiple patterns",
    )
    parser.add_argument(
        "--output-dir",
        help="directory for generated outputs (default: ./output)",
    )
    parser.add_argument("--slug", help="track slug used for output names")
    parser.add_argument("--bpm", type=float, default=170.0)
    parser.add_argument("--duration", type=float, default=40.0)
    parser.add_argument(
        "--hook-start",
        type=float,
        default=None,
        metavar="SECONDS",
        help="optional manual hook start timestamp in seconds (omit for auto RMS detection)",
    )
    parser.add_argument(
        "--full-song",
        action="store_true",
        help="build a full-song timeline (video clips play once at natural speed and must cover the song)",
    )
    parser.add_argument(
        "--image-only",
        action="store_true",
        help="build an experimental still-image timeline from JPEG/PNG files without renaming them",
    )
    parser.add_argument(
        "--subtitles",
        metavar="SRT_PATH",
        help="optional timed .srt subtitle file to clip and export as a sidecar",
    )
    parser.add_argument(
        "--tk",
        action="store_true",
        help="launch the classic Tkinter GUI instead of the 337 West Web-DAW console",
    )
    return parser


def dispatch_cli(args, gui_factory=None, selftest_runner=None):
    """Run a requested CLI operation; return False when the GUI should open."""
    if getattr(args, "selftest", False):
        runner = selftest_runner or run_selftest
        if not runner():
            raise RuntimeError("Module self-test failed.")
        return True
    if args.dry_run and (
        args.rollback
        or args.restore
        or args.verify_only
        or args.verify
        or args.list_runs
    ):
        raise ValueError(
            "--dry-run cannot be combined with rollback, restore, or verify modes."
        )
    image_only = bool(getattr(args, "image_only", False))
    subtitles = getattr(args, "subtitles", None)
    hook_start = getattr(args, "hook_start", None)
    use_tk = bool(getattr(args, "tk", False))
    if use_tk and (args.rollback or args.restore or args.list_runs or args.verify_only):
        raise ValueError(
            "--tk cannot be combined with rollback, restore, list-runs, or verify-only."
        )
    if (args.rollback or args.restore or args.list_runs) and (
        args.audio
        or args.renders
        or args.slug
        or args.output_dir
        or args.include_patterns
        or args.exclude_patterns
        or args.full_song
        or image_only
        or subtitles
        or hook_start is not None
    ):
        raise ValueError(
            "Rollback, restore, and list-runs cannot be combined with pipeline arguments."
        )
    if args.verify and (
        args.audio
        or args.renders
        or args.slug
        or args.include_patterns
        or args.exclude_patterns
        or args.full_song
        or image_only
        or subtitles
        or hook_start is not None
    ):
        raise ValueError("--verify cannot be combined with pipeline arguments.")
    if args.list_runs:
        from hms_manifest import ManifestStore

        runs = ManifestStore().list_runs()
        print()
        print("==================================")
        print(" HMS Run History")
        print("==================================")
        if not runs:
            print("No runs found.")
        else:
            for run in runs:
                print(
                    f"{run['run_id']} | {run.get('slug', '')} | "
                    f"{run.get('timestamp', '')} | {run.get('status', '')}"
                )
        print()
        return True
    if args.rollback or args.restore:
        from hms_safety import RollbackStore

        store = RollbackStore()
        manifest = (
            store.rollback_last_run()
            if args.rollback
            else store.restore_run(args.restore)
        )
        print(f"[SUCCESS] Restored run {manifest['run_id']}.")
        return True
    if args.verify_only:
        if args.audio or args.full_song or hook_start is not None:
            raise ValueError("--verify-only does not accept --audio, --full-song, or --hook-start.")
        if args.include_patterns or args.exclude_patterns:
            raise ValueError("--verify-only does not accept clip include/exclude patterns.")
        if not args.slug:
            raise ValueError("--verify-only requires --slug.")
        from hms_master_gui import verify_pipeline_outputs

        verify_pipeline_outputs(
            args.slug,
            args.renders,
            args.duration,
            args.output_dir,
            image_only=image_only,
            include_subtitles=bool(subtitles),
        )
        return True
    if args.verify:
        print("[INFO] VERIFY mode enabled.")

    if args.full_song and hook_start is not None:
        raise ValueError("--hook-start cannot be combined with --full-song.")

    cli_run_requested = bool(
        args.audio
        or args.renders
        or args.slug
        or args.include_patterns
        or args.exclude_patterns
        or args.full_song
        or image_only
        or subtitles
        or hook_start is not None
    )
    if args.dry_run or cli_run_requested:
        if not args.audio or not args.renders or not args.slug:
            if args.dry_run and not cli_run_requested and gui_factory is not None:
                return False
            raise ValueError(
                "Pipeline execution requires --audio, --renders, and --slug."
            )
        from hms_master_gui import execute_pipeline

        execute_pipeline(
            args.audio,
            args.renders,
            args.slug,
            args.bpm,
            args.duration,
            dry_run=args.dry_run,
            output_dir=args.output_dir,
            include_patterns=args.include_patterns,
            exclude_patterns=args.exclude_patterns,
            image_only=image_only,
            full_song=args.full_song,
            subtitle_path=subtitles,
            hook_start_s=hook_start,
        )
        return True
    return False


def run_selftest() -> bool:
    """Run isolated self-tests for XML verification and CLI argument dispatch."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assert verify_davinci_xml(str(root / "missing.xml")) is False

            empty_tb = root / "empty_tb.xml"
            write_text_atomic(
                empty_tb,
                '<?xml version="1.0" encoding="utf-8"?><xmeml version="5"><sequence><rate><timebase/></rate></sequence></xmeml>',
            )
            assert verify_davinci_xml(str(empty_tb)) is False

            bad_tb = root / "bad_tb.xml"
            write_text_atomic(
                bad_tb,
                '<?xml version="1.0" encoding="utf-8"?><xmeml version="5"><sequence><rate><timebase>abc</timebase></rate></sequence></xmeml>',
            )
            assert verify_davinci_xml(str(bad_tb)) is False

            valid_xml = root / "valid.xml"
            write_text_atomic(
                valid_xml,
                '<?xml version="1.0" encoding="utf-8"?>'
                '<xmeml version="5"><sequence id="s1"><duration>240</duration>'
                "<rate><timebase>24</timebase><ntsc>FALSE</ntsc></rate>"
                "<media><video><track><clipitem id=\"v1\"><name>shot1.mp4</name>"
                "<start>0</start><end>240</end>"
                '<file id="f1"><media><video><samplecharacteristics>'
                "<width>1920</width><height>1080</height>"
                "<rate><timebase>24</timebase></rate></samplecharacteristics></video></media></file>"
                "<link><linkclipref>v1</linkclipref><mediatype>video</mediatype></link>"
                "</clipitem></track></video>"
                '<audio><track><clipitem id="a1"><name>demo_master_trimmed.wav</name>'
                "<duration>240</duration></clipitem></track></audio></media>"
                "</sequence></xmeml>",
            )
            assert verify_davinci_xml(str(valid_xml)) is True

            valid_otio = root / "valid.otio"
            write_text_atomic(
                valid_otio,
                json.dumps(
                    {
                        "OTIO_SCHEMA": "Timeline.1",
                        "name": "demo_davinci_timeline",
                        "global_start_time": {"OTIO_SCHEMA": "RationalTime.1", "rate": 24.0, "value": 0.0},
                        "tracks": {
                            "OTIO_SCHEMA": "Stack.1",
                            "markers": [
                                {
                                    "OTIO_SCHEMA": "Marker.2",
                                    "name": "Beat 1",
                                    "color": "BLUE",
                                    "marked_range": {
                                        "OTIO_SCHEMA": "TimeRange.1",
                                        "start_time": {"OTIO_SCHEMA": "RationalTime.1", "rate": 24.0, "value": 12.0},
                                        "duration": {"OTIO_SCHEMA": "RationalTime.1", "rate": 24.0, "value": 1.0},
                                    },
                                }
                            ],
                            "children": [
                                {
                                    "OTIO_SCHEMA": "Track.1",
                                    "kind": "Video",
                                    "children": [
                                        {
                                            "OTIO_SCHEMA": "Clip.2",
                                            "name": "shot1.mp4",
                                            "source_range": {
                                                "OTIO_SCHEMA": "TimeRange.1",
                                                "start_time": {"OTIO_SCHEMA": "RationalTime.1", "rate": 24.0, "value": 0.0},
                                                "duration": {"OTIO_SCHEMA": "RationalTime.1", "rate": 24.0, "value": 240.0},
                                            },
                                        }
                                    ],
                                },
                                {
                                    "OTIO_SCHEMA": "Track.1",
                                    "kind": "Audio",
                                    "metadata": {"Resolve_OTIO": {"Audio Type": "Stereo"}},
                                    "children": [
                                        {
                                            "OTIO_SCHEMA": "Clip.2",
                                            "name": "demo_master_trimmed.wav",
                                            "source_range": {
                                                "OTIO_SCHEMA": "TimeRange.1",
                                                "start_time": {"OTIO_SCHEMA": "RationalTime.1", "rate": 24.0, "value": 0.0},
                                                "duration": {"OTIO_SCHEMA": "RationalTime.1", "rate": 24.0, "value": 240.0},
                                            },
                                        }
                                    ],
                                },
                            ],
                        },
                    }
                )
                + "\n",
            )
            assert verify_davinci_otio(str(valid_otio)) is True
            assert verify_davinci_otio(str(root / "missing.otio")) is False

        parser = build_argument_parser()
        parsed = parser.parse_args(
            [
                "--audio",
                "a.wav",
                "--renders",
                "r",
                "--slug",
                "s",
                "--hook-start",
                "12.5",
                "--image-only",
                "--subtitles",
                "l.srt",
            ]
        )
        assert parsed.image_only is True and parsed.subtitles == "l.srt"
        assert parsed.hook_start == 12.5

        for bad_argv in (
            ["--rollback", "--image-only"],
            ["--rollback", "--hook-start", "5.0"],
            ["--full-song", "--hook-start", "5.0"],
        ):
            bad_combo = parser.parse_args(bad_argv)
            try:
                dispatch_cli(bad_combo)
                raise AssertionError(f"Expected {bad_argv} to fail")
            except ValueError:
                pass

        print("[SELFTEST] hms_v31_patcher: PASS")
        return True
    except Exception as exc:
        logger.exception("hms_v31_patcher selftest failed: %s", exc)
        print(f"[SELFTEST] hms_v31_patcher: FAIL ({exc})")
        return False


if __name__ == "__main__":
    argument_parser = build_argument_parser()
    arguments = argument_parser.parse_args()
    if arguments.selftest:
        sys.exit(0 if run_selftest() else 1)
    try:
        handled = dispatch_cli(arguments)
    except Exception as error:
        argument_parser.error(str(error))
    if not handled:
        argument_parser.print_help()
