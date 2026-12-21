import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

import numpy as np

from hms_master_gui import (
    derive_slug_from_audio,
    dry_run_pipeline,
    estimate_audio_bpm,
    execute_pipeline,
    run_step_4_generate_davinci_xml,
    run_step_2_audio_trimmer,
    natural_sort_key,
    run_step_1_shot_renamer,
    select_render_files,
    write_srt_sidecar,
)
from hms_safety import (
    LEGACY_MASTER_AUDIO_SUFFIX,
    MASTER_AUDIO_SUFFIX,
    RollbackStore,
    set_dry_run,
)


class ShotRenameSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.renders = Path(self.temp_dir.name).resolve()

    def tearDown(self):
        set_dry_run(False)
        self.temp_dir.cleanup()

    def make_file(self, name):
        path = self.renders / name
        path.write_bytes(b"test clip")
        return path

    def test_dry_run_context_prevents_rename_even_without_argument(self):
        selected = [
            self.make_file("shot_2a.mp4"),
            self.make_file("shot_2b.mov"),
            self.make_file("finished_product.mp4"),
        ]
        set_dry_run(True)

        run_step_1_shot_renamer(
            str(self.renders),
            "test",
            selected_files=selected[:2],
        )

        self.assertTrue((self.renders / "shot_2a.mp4").is_file())
        self.assertTrue((self.renders / "shot_2b.mov").is_file())
        self.assertTrue((self.renders / "finished_product.mp4").is_file())
        self.assertFalse((self.renders / "shot1.mp4").exists())

    def test_complete_dry_run_leaves_inputs_and_existing_outputs_unchanged(self):
        audio = self.make_file("master.wav")
        selected = self.make_file("shot_2a.mp4")
        excluded = self.make_file("shot_2b_final.mp4")
        unrelated = self.make_file("finished_product.mp4")
        output = self.renders / "output"
        output.mkdir()
        existing_output = output / "track_hooktimestamp.txt"
        existing_output.write_text("existing output\n", encoding="utf-8")
        before = {
            path: path.read_bytes()
            for path in (audio, selected, excluded, unrelated, existing_output)
        }

        with patch(
            "hms_master_gui.probe_media",
            side_effect=[
                {"has_audio": True},
                {
                    "has_video": True,
                    "has_audio": False,
                    "width": 1920,
                    "height": 1080,
                    "fps": "24",
                    "duration": 12.0,
                },
            ],
        ):
            dry_run_pipeline(
                str(audio),
                str(self.renders),
                "track",
                output_dir=output,
                include_patterns=["shot_2*"],
                exclude_patterns=["*_final*"],
            )

        self.assertEqual(
            {path: path.read_bytes() for path in before},
            before,
        )
        self.assertFalse((self.renders / "shot1.mp4").exists())
        self.assertFalse((output / "track_thebeats.txt").exists())
        self.assertFalse((self.renders / "rollback").exists())

    def test_patterns_only_rename_included_non_excluded_files(self):
        first = self.make_file("shot_2a.mp4")
        second = self.make_file("shot_2b.mov")
        excluded = self.make_file("shot_2c_final.mp4")
        unrelated = self.make_file("finished_product.mp4")
        selected = select_render_files(
            self.renders,
            ["shot_2*"],
            ["*_final*"],
        )

        result = run_step_1_shot_renamer(
            str(self.renders),
            "test",
            selected_files=selected,
        )

        self.assertEqual([path.name for path in result], ["shot1.mp4", "shot2.mov"])
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        self.assertTrue(excluded.exists())
        self.assertTrue(unrelated.exists())

    def test_unmatched_include_is_rejected_without_changes(self):
        clip = self.make_file("clip_a.mp4")

        with self.assertRaises(ValueError):
            select_render_files(self.renders, ["shot_*"])

        self.assertTrue(clip.exists())

    def test_exact_include_patterns_define_custom_uuid_order(self):
        second = self.make_file("render_b_85af2.mp4")
        first = self.make_file("render_a_f0139.mp4")

        selected = select_render_files(
            self.renders,
            ["render_b_85af2.mp4", "render_a_f0139.mp4"],
        )

        self.assertEqual(selected, [second, first])

    def test_target_collision_with_unselected_file_is_blocked(self):
        selected = self.make_file("clip_a.mov")
        collision = self.make_file("shot1.mov")

        with self.assertRaises(FileExistsError):
            run_step_1_shot_renamer(
                str(self.renders),
                "test",
                selected_files=[selected],
            )

        self.assertTrue(selected.exists())
        self.assertTrue(collision.exists())

    def test_natural_sort_handles_numeric_and_text_prefixes(self):
        names = ["10_shot.mp4", "shot_2b.mp4", "shot_2a.mp4", "2_shot.mp4"]
        self.assertEqual(
            sorted(names, key=natural_sort_key),
            ["2_shot.mp4", "10_shot.mp4", "shot_2a.mp4", "shot_2b.mp4"],
        )

    def test_pipeline_sends_only_renamed_selection_to_timeline(self):
        source_a = self.make_file("shot_2a.mp4")
        source_b = self.make_file("shot_2b.mov")
        unrelated = self.make_file("finished_product.mp4")
        output = self.renders / "output"
        output.mkdir()
        (output / "track_thebeats.txt").write_text("0.5\n", encoding="utf-8")
        renamed = [self.renders / "shot1.mp4", self.renders / "shot2.mov"]
        xml_path = output / "track_davinci_timeline.xml"

        with (
            patch("hms_master_gui.RollbackStore") as rollback_store,
            patch("hms_master_gui.run_step_0_audio_analysis"),
            patch(
                "hms_master_gui.run_step_1_shot_renamer",
                return_value=renamed,
            ) as renamer,
            patch("hms_master_gui.run_step_2_audio_trimmer"),
            patch("hms_master_gui.run_step_3_sync_metadata"),
            patch(
                "hms_master_gui.run_step_4_generate_davinci_xml",
                return_value=xml_path,
            ) as xml_generator,
        ):
            rollback_store.return_value.begin_run.return_value = "run_001"
            execute_pipeline(
                "master.wav",
                str(self.renders),
                "track",
                output_dir=output,
                include_patterns=["shot_2a*", "shot_2b*"],
            )

        renamer.assert_called_once()
        self.assertEqual(
            renamer.call_args.kwargs["selected_files"],
            [source_a, source_b],
        )
        self.assertEqual(
            xml_generator.call_args.kwargs["selected_files"],
            renamed,
        )
        self.assertTrue(unrelated.exists())

    def test_full_pipeline_dry_run_exits_before_mutating_pipeline(self):
        audio = self.make_file("master.wav")
        selected = self.make_file("shot_2a.mp4")
        unrelated = self.make_file("finished_product.mp4")
        output = self.renders / "output"
        output.mkdir()

        with (
            patch("hms_master_gui.dry_run_pipeline") as dry_run,
            patch("hms_master_gui.RollbackStore") as rollback_store,
            patch("hms_master_gui.run_step_1_shot_renamer") as renamer,
        ):
            result = execute_pipeline(
                str(audio),
                str(self.renders),
                "track",
                dry_run=True,
                output_dir=output,
                include_patterns=["shot_2a*"],
            )

        self.assertIsNone(result)
        dry_run.assert_called_once()
        rollback_store.assert_not_called()
        renamer.assert_not_called()
        self.assertTrue(audio.exists())
        self.assertTrue(selected.exists())
        self.assertTrue(unrelated.exists())
        self.assertFalse((self.renders / "shot1.mp4").exists())

    def test_gui_pipeline_worker_forwards_checked_dry_run_flag(self):
        from hms_master_gui import HMSMasterGUI

        gui = object.__new__(HMSMasterGUI)
        gui.audio_var = type("Value", (), {"get": lambda self: "master.wav"})()
        gui.renders_var = type("Value", (), {"get": lambda self: "renders"})()
        gui.slug_var = type("Value", (), {"get": lambda self: "track"})()
        gui.bpm_var = type("Value", (), {"get": lambda self: "170.0"})()
        gui.duration_var = type("Value", (), {"get": lambda self: "40.0"})()
        gui.run_all_btn = type(
            "Button",
            (),
            {
                "after": lambda self, delay, callback: callback(),
                "config": lambda self, **kwargs: None,
            },
        )()

        with (
            patch("hms_master_gui.execute_pipeline", return_value=None) as pipeline,
            patch("hms_master_gui.set_dry_run") as set_dry_run_mock,
        ):
            gui._execute_pipeline_worker(
                dry_run=True,
                output_dir="output",
                include_patterns=["shot_2a*"],
            )

        set_dry_run_mock.assert_called_once_with(True)
        self.assertTrue(pipeline.call_args.kwargs["dry_run"])
        self.assertEqual(pipeline.call_args.kwargs["include_patterns"], ["shot_2a*"])

    def test_pending_bpm_estimate_blocks_pipeline_and_step_zero(self):
        from hms_master_gui import HMSMasterGUI

        class Button:
            def __init__(self):
                self.states = []

            def config(self, **kwargs):
                self.states.append(kwargs["state"])

        gui = object.__new__(HMSMasterGUI)
        gui._bpm_estimation_pending = True
        gui.run_all_btn = Button()
        gui.step_0_btn = Button()

        with patch("hms_master_gui.threading.Thread") as thread:
            gui._start_complete_pipeline()
            gui._run_step_async(0)

        thread.assert_not_called()
        self.assertEqual(gui.run_all_btn.states, [])
        self.assertEqual(gui.step_0_btn.states, [])

    def test_pending_bpm_estimate_stops_pipeline_worker_before_execution(self):
        from hms_master_gui import HMSMasterGUI

        class Button:
            def __init__(self):
                self.states = []

            def config(self, **kwargs):
                self.states.append(kwargs["state"])

            def after(self, delay, callback):
                callback()

        gui = object.__new__(HMSMasterGUI)
        gui._bpm_estimation_pending = True
        gui._pipeline_running = True
        gui.run_all_btn = Button()
        gui.step_0_btn = Button()

        with (
            patch("hms_master_gui.execute_pipeline") as pipeline,
            patch("hms_master_gui.set_dry_run"),
        ):
            gui._execute_pipeline_worker()

        pipeline.assert_not_called()
        self.assertFalse(gui._pipeline_running)
        self.assertEqual(gui.run_all_btn.states, ["disabled"])
        self.assertEqual(gui.step_0_btn.states, ["disabled"])

    def test_pending_bpm_estimate_stops_step_zero_worker(self):
        from hms_master_gui import HMSMasterGUI

        gui = object.__new__(HMSMasterGUI)
        gui._bpm_estimation_pending = True

        with (
            patch("hms_master_gui.set_dry_run") as set_dry_run_mock,
            patch("hms_master_gui.run_step_0_audio_analysis") as step_zero,
        ):
            gui._step_worker(0)

        set_dry_run_mock.assert_not_called()
        step_zero.assert_not_called()

    def test_bpm_estimator_uses_new_audio_without_previous_tempo_prior(self):
        audio = self.make_file("new_song.wav")
        with (
            patch("hms_master_gui.librosa.load", return_value=(np.ones(8), 22050)) as load,
            patch(
                "hms_master_gui.librosa.onset.onset_strength",
                return_value=np.array([0.0, 0.4, 0.8]),
            ),
            patch(
                "hms_master_gui.librosa.feature.tempo",
                return_value=np.array([128.75]),
            ) as estimate,
        ):
            result = estimate_audio_bpm(audio)

        self.assertEqual(result, 128.75)
        load.assert_called_once_with(str(audio.resolve()), sr=22050, mono=True)
        self.assertNotIn("start_bpm", estimate.call_args.kwargs)

    def test_browse_audio_resets_and_starts_estimate_for_new_source(self):
        from hms_master_gui import HMSMasterGUI

        class Value:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        audio = self.make_file("New Song.wav")
        gui = object.__new__(HMSMasterGUI)
        gui.audio_var = Value("old.wav")
        gui.slug_var = Value("old")
        gui.bpm_var = Value("123.0")
        gui.bpm_entry = type(
            "Entry",
            (),
            {"configure": lambda self, **kwargs: setattr(self, "state", kwargs["state"])},
        )()
        gui._audio_selection_generation = 0
        gui.run_all_btn = type(
            "Button", (), {"config": lambda self, **kwargs: setattr(self, "state", kwargs["state"])}
        )()
        gui.step_0_btn = type(
            "Button", (), {"config": lambda self, **kwargs: setattr(self, "state", kwargs["state"])}
        )()

        with (
            patch("hms_master_gui.filedialog.askopenfilename", return_value=str(audio)),
            patch("hms_master_gui.threading.Thread") as thread,
        ):
            gui._browse_audio()

        self.assertEqual(gui.audio_var.get(), str(audio))
        self.assertEqual(gui.slug_var.get(), "new_song")
        self.assertEqual(gui.bpm_var.get(), "170.0")
        self.assertEqual(gui.bpm_entry.state, "disabled")
        self.assertTrue(gui._bpm_estimation_pending)
        self.assertEqual(gui.run_all_btn.state, "disabled")
        self.assertEqual(gui.step_0_btn.state, "disabled")
        self.assertEqual(gui._audio_selection_generation, 1)
        self.assertEqual(thread.call_args.kwargs["args"], (str(audio), 1))
        thread.return_value.start.assert_called_once()

    def test_selecting_render_directory_prompts_for_included_clips(self):
        from hms_master_gui import HMSMasterGUI

        class Value:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        renders = self.renders / "renders"
        renders.mkdir()
        clip = renders / "shot_2a.mp4"
        clip.write_bytes(b"video")
        gui = object.__new__(HMSMasterGUI)
        gui.renders_var = Value("old-renders")
        gui.include_var = Value("old-clip.mp4")

        with (
            patch("hms_master_gui.filedialog.askdirectory", return_value=str(renders)),
            patch(
                "hms_master_gui.filedialog.askopenfilenames",
                return_value=(str(clip),),
            ) as choose_files,
        ):
            gui._browse_renders()

        self.assertEqual(gui.renders_var.get(), str(renders.resolve()))
        self.assertEqual(gui.include_var.get(), "shot_2a.mp4")
        self.assertEqual(
            choose_files.call_args.kwargs["initialdir"],
            str(renders.resolve()),
        )

    def test_choose_render_clips_rejects_files_outside_render_directory(self):
        from hms_master_gui import HMSMasterGUI

        class Value:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        renders = self.renders / "renders"
        renders.mkdir()
        other_dir = self.renders / "other"
        other_dir.mkdir()
        outside_clip = other_dir / "shot.mp4"
        outside_clip.write_bytes(b"video")
        gui = object.__new__(HMSMasterGUI)
        gui.renders_var = Value(str(renders))
        gui.include_var = Value("")

        with patch(
            "hms_master_gui.filedialog.askopenfilenames",
            return_value=(str(outside_clip),),
        ):
            gui._choose_render_clips()

        self.assertEqual(gui.include_var.get(), "")

    def test_audio_slug_avoids_duplicate_master_suffix(self):
        self.assertEqual(
            derive_slug_from_audio("C:\\audio\\Project_Master.wav"),
            "project",
        )
        self.assertEqual(
            derive_slug_from_audio("C:\\audio\\Project_master_trimmed.wav"),
            "project",
        )

    def test_stale_bpm_estimate_does_not_replace_new_selection(self):
        from hms_master_gui import HMSMasterGUI

        class Value:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        gui = object.__new__(HMSMasterGUI)
        gui.audio_var = Value("new.wav")
        gui.bpm_var = Value("170.0")
        gui._audio_selection_generation = 2
        gui.bpm_entry = type("Entry", (), {"configure": lambda self, **kwargs: None})()

        gui._apply_bpm_estimate("old.wav", 1, 142.0, None)

        self.assertEqual(gui.bpm_var.get(), "170.0")

    def test_completed_bpm_estimate_updates_current_audio_selection(self):
        from hms_master_gui import HMSMasterGUI

        class Value:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        audio = self.make_file("new_song.wav")
        gui = object.__new__(HMSMasterGUI)
        gui.audio_var = Value(str(audio))
        gui.bpm_var = Value("170.0")
        gui._audio_selection_generation = 1
        gui._bpm_estimation_pending = True
        gui._pipeline_running = False
        gui.bpm_entry = type(
            "Entry",
            (),
            {"configure": lambda self, **kwargs: setattr(self, "state", kwargs["state"])},
        )()
        gui.run_all_btn = type(
            "Button", (), {"config": lambda self, **kwargs: setattr(self, "state", kwargs["state"])}
        )()
        gui.step_0_btn = type(
            "Button", (), {"config": lambda self, **kwargs: setattr(self, "state", kwargs["state"])}
        )()
        gui.after = lambda delay, callback, *args: callback(*args)

        with patch("hms_master_gui.estimate_audio_bpm", return_value=126.4):
            gui._estimate_bpm_worker(str(audio), 1)

        self.assertEqual(gui.bpm_var.get(), "126.40")
        self.assertEqual(gui.bpm_entry.state, "normal")
        self.assertFalse(gui._bpm_estimation_pending)
        self.assertEqual(gui.run_all_btn.state, "normal")
        self.assertEqual(gui.step_0_btn.state, "normal")

    def test_trimmed_wav_uses_requested_master_trimmed_name(self):
        output = self.renders / "output"
        output.mkdir()
        (output / "track_hooktimestamp.txt").write_text(
            "0\n40\n40\n",
            encoding="utf-8",
        )

        target = run_step_2_audio_trimmer(
            "master.wav",
            "track",
            dry_run=True,
            output_dir=output,
        )

        self.assertEqual(target.name, f"track{MASTER_AUDIO_SUFFIX}")
        self.assertFalse(target.exists())
        self.assertFalse((output / "track_master_audio.wav").exists())

    def test_recovery_manifest_tracks_renamed_trimmed_audio_output(self):
        output = self.renders / "output"
        output.mkdir()
        store = RollbackStore(root_dir=self.renders)

        run_id = store.begin_run(
            "track",
            "master.wav",
            str(self.renders),
            output,
        )
        manifest = store._read_manifest(run_id)

        self.assertEqual(manifest["wav"], f"track{MASTER_AUDIO_SUFFIX}")
        self.assertIn(
            f"track{MASTER_AUDIO_SUFFIX}",
            {entry["name"] for entry in manifest["backed_up_outputs"]},
        )

    def test_recovery_still_accepts_legacy_master_audio_manifest(self):
        output = self.renders / "output"
        output.mkdir()
        store = RollbackStore(root_dir=self.renders)
        run_id = store.begin_run(
            "track",
            "master.wav",
            str(self.renders),
            output,
        )
        manifest = store._read_manifest(run_id)
        manifest["status"] = "completed"
        manifest["rename_state"] = "restored"
        manifest["wav"] = f"track{LEGACY_MASTER_AUDIO_SUFFIX}"
        for entry in manifest["backed_up_outputs"]:
            if entry["name"] == f"track{MASTER_AUDIO_SUFFIX}":
                entry["name"] = f"track{LEGACY_MASTER_AUDIO_SUFFIX}"
                if entry["existed_before"]:
                    entry["backup"] = f"backups/{entry['name']}"
        store._write_json(store._manifest_path(run_id), manifest)

        renders_dir, output_dir, moves = store._preflight_restore(manifest)

        self.assertEqual(renders_dir, self.renders)
        self.assertEqual(output_dir, output)
        self.assertEqual(moves, [])

    def test_timeline_xml_uses_trimmed_audio_name_and_selected_output_directory(self):
        output = self.renders / "custom-output"
        output.mkdir()
        renders = self.renders / "renders"
        renders.mkdir()
        clip = renders / "shot1.mp4"
        clip.write_bytes(b"video")
        (output / f"track{MASTER_AUDIO_SUFFIX}").write_bytes(b"audio")
        (output / "track_thebeats.txt").write_text("0.5\n", encoding="utf-8")
        audio_metadata = {
            "has_audio": True,
            "duration": 40.0,
            "samplerate": 48000,
            "channels": 2,
            "depth": 24,
        }
        video_metadata = {
            "has_video": True,
            "has_audio": True,
            "duration": 10.0,
            "width": 1920,
            "height": 1080,
            "fps": "24",
            "audio_duration": 10.0,
            "samplerate": 48000,
            "channels": 2,
            "depth": 16,
        }

        with patch(
            "hms_master_gui.probe_media",
            side_effect=[audio_metadata, video_metadata],
        ):
            xml_path = run_step_4_generate_davinci_xml(
                "track",
                str(renders),
                output_dir=output,
                selected_files=[clip],
            )

        self.assertEqual(xml_path, output / "track_davinci_timeline.xml")
        root = ET.parse(xml_path).getroot()
        master_clip = root.find("./sequence/media/audio/track/clipitem")
        self.assertIsNotNone(master_clip)
        self.assertEqual(master_clip.findtext("name"), f"track{MASTER_AUDIO_SUFFIX}")
        self.assertTrue(
            master_clip.findtext("file/pathurl").endswith("track_master_trimmed.wav")
        )
        audio_tracks = root.findall("./sequence/media/audio/track")
        self.assertEqual(len(audio_tracks), 1)
        self.assertIsNone(audio_tracks[0].find("outputchannelindex"))
        self.assertEqual(
            audio_tracks[0].findtext("./clipitem/file/media/audio/channelcount"),
            "2",
        )
        video_clip = root.find("./sequence/media/video/track/clipitem")
        self.assertIsNotNone(video_clip)
        self.assertIsNotNone(video_clip.find("./file/media/audio"))
        self.assertFalse(
            any(
                link.findtext("mediatype") == "audio"
                for link in video_clip.findall("link")
            )
        )
        from hms_v31_patcher import verify_davinci_xml

        self.assertTrue(verify_davinci_xml(str(xml_path)))


class LyricImageVideoTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name).resolve()

    def tearDown(self):
        set_dry_run(False)
        self.temp_dir.cleanup()

    def test_image_selection_accepts_jpeg_and_png_only_when_requested(self):
        renders = self.root / "renders"
        renders.mkdir()
        image_jpg = renders / "page-1.jpg"
        image_png = renders / "page-2.png"
        video = renders / "clip.mp4"
        for path in (image_jpg, image_png, video):
            path.write_bytes(b"media")

        selected = select_render_files(
            renders,
            ["*.jpg", "*.png"],
            extensions={".jpg", ".jpeg", ".png"},
        )

        self.assertEqual(selected, [image_jpg, image_png])
        self.assertNotIn(video, selected)

    def test_gui_image_picker_accepts_only_stills_in_the_selected_folder(self):
        from hms_master_gui import HMSMasterGUI

        class Value:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        renders = self.root / "images"
        renders.mkdir()
        image = renders / "page.jpeg"
        image.write_bytes(b"image")
        gui = object.__new__(HMSMasterGUI)
        gui.renders_var = Value(str(renders))
        gui.include_var = Value("")
        gui.media_mode_var = Value("Image-only Lyric Video")

        with patch(
            "hms_master_gui.filedialog.askopenfilenames",
            return_value=[str(image)],
        ):
            gui._choose_render_clips()

        self.assertEqual(gui.include_var.get(), "page.jpeg")

    def test_image_timeline_generates_and_verifies_custom_duration(self):
        from hms_v31_patcher import verify_davinci_xml

        output = self.root / "output"
        renders = self.root / "images"
        output.mkdir()
        renders.mkdir()
        image = renders / "page.png"
        image.write_bytes(b"image")
        (output / f"track{MASTER_AUDIO_SUFFIX}").write_bytes(b"audio")
        (output / "track_thebeats.txt").write_text("1.0\n", encoding="utf-8")
        audio_metadata = {
            "has_audio": True,
            "duration": 10.0,
            "samplerate": 48000,
            "channels": 2,
            "depth": 24,
        }
        image_metadata = {
            "has_video": True,
            "has_audio": False,
            "duration": 0.0,
            "width": 1280,
            "height": 720,
            "fps": None,
            "samplerate": 44100,
            "channels": 2,
            "depth": 24,
        }

        with patch(
            "hms_master_gui.probe_media",
            side_effect=[audio_metadata, image_metadata],
        ):
            xml_path = run_step_4_generate_davinci_xml(
                "track",
                str(renders),
                total_duration=10.0,
                output_dir=output,
                selected_files=[image],
            )

        root = ET.parse(xml_path).getroot()
        image_clip = root.find("./sequence/media/video/track/clipitem")
        self.assertEqual(image_clip.findtext("name"), "page.png")
        self.assertEqual(image_clip.findtext("start"), "0")
        self.assertEqual(image_clip.findtext("end"), "240")
        self.assertTrue(verify_davinci_xml(str(xml_path)))

    def test_srt_sidecar_is_clipped_and_retimed_for_hook(self):
        source = self.root / "lyrics.srt"
        source.write_text(
            "1\n00:00:10,000 --> 00:00:12,000\nFirst line\n\n"
            "2\n00:00:39,000 --> 00:00:42,000\nSecond line\n",
            encoding="utf-8",
        )
        output = self.root / "output.srt"

        write_srt_sidecar(source, output, start_seconds=11.0, duration_seconds=30.0)

        self.assertEqual(
            output.read_text(encoding="utf-8"),
            "1\n00:00:00,000 --> 00:00:01,000\nFirst line\n\n"
            "2\n00:00:28,000 --> 00:00:30,000\nSecond line\n",
        )

    def test_image_full_song_mode_uses_all_audio_without_renaming_stills(self):
        renders = self.root / "images"
        output = self.root / "output"
        renders.mkdir()
        output.mkdir()
        image = renders / "comic-page.png"
        image.write_bytes(b"image")
        audio = self.root / "master.wav"
        audio.write_bytes(b"audio")
        beats = output / "track_thebeats.txt"

        def write_analysis_files(*args, output_dir=None, **kwargs):
            output_path = Path(output_dir)
            (output_path / "track_hooktimestamp.txt").write_text(
                "0.000\n120.000\n120.000\n", encoding="utf-8"
            )
            (output_path / "track_thebeats.txt").write_text("", encoding="utf-8")

        with (
            patch(
                "hms_master_gui.probe_media",
                return_value={"has_audio": True, "duration": 120.0},
            ),
            patch("hms_master_gui.RollbackStore") as rollback_store,
            patch(
                "hms_master_gui.run_step_0_audio_analysis",
                side_effect=write_analysis_files,
            ) as analysis,
            patch("hms_master_gui.run_step_1_shot_renamer") as renamer,
            patch("hms_master_gui.run_step_2_audio_trimmer"),
            patch("hms_master_gui.run_step_3_sync_metadata"),
            patch(
                "hms_master_gui.run_step_4_generate_davinci_xml",
                return_value=output / "track_davinci_timeline.xml",
            ) as xml_generator,
        ):
            rollback_store.return_value.begin_run.return_value = "run_001"
            execute_pipeline(
                str(audio),
                str(renders),
                "track",
                output_dir=output,
                include_patterns=["*.png"],
                image_only=True,
                full_song=True,
            )

        analysis.assert_called_once()
        self.assertEqual(analysis.call_args.kwargs["window_duration"], 120.0)
        self.assertTrue(analysis.call_args.kwargs["full_song"])
        renamer.assert_not_called()
        self.assertEqual(xml_generator.call_args.kwargs["total_duration"], 120.0)
        self.assertEqual(xml_generator.call_args.kwargs["selected_files"], [image])
        self.assertTrue(image.is_file())
        self.assertTrue(beats.is_file())

    def test_full_song_video_uses_clips_once_and_trims_the_final_clip(self):
        output = self.root / "output"
        renders = self.root / "renders"
        output.mkdir()
        renders.mkdir()
        clips = [renders / name for name in ("shot1.mp4", "shot2.mp4", "shot3.mp4")]
        for clip in clips:
            clip.write_bytes(b"video")
        (output / f"track{MASTER_AUDIO_SUFFIX}").write_bytes(b"audio")
        (output / "track_thebeats.txt").write_text("", encoding="utf-8")
        audio_metadata = {
            "has_audio": True,
            "duration": 40.0,
            "samplerate": 48000,
            "channels": 2,
            "depth": 24,
        }
        video_metadata = [
            {
                "has_video": True,
                "has_audio": False,
                "duration": duration,
                "width": 1920,
                "height": 1080,
                "fps": "24",
                "samplerate": 48000,
                "channels": 2,
                "depth": 16,
            }
            for duration in (10.0, 15.0, 20.0)
        ]

        with patch(
            "hms_master_gui.probe_media",
            side_effect=[audio_metadata, *video_metadata],
        ):
            xml_path = run_step_4_generate_davinci_xml(
                "track",
                str(renders),
                total_duration=40.0,
                output_dir=output,
                selected_files=clips,
                full_song_video=True,
            )

        from hms_v31_patcher import verify_davinci_xml

        root = ET.parse(xml_path).getroot()
        timeline_clips = root.findall("./sequence/media/video/track/clipitem")
        self.assertEqual(root.findtext("./sequence/duration"), "960")
        self.assertEqual(
            [clip.findtext("name") for clip in timeline_clips],
            [clip.name for clip in clips],
        )
        self.assertEqual(
            [
                (clip.findtext("start"), clip.findtext("end"), clip.findtext("out"))
                for clip in timeline_clips
            ],
            [("0", "240", "240"), ("240", "600", "360"), ("600", "960", "360")],
        )
        self.assertTrue(verify_davinci_xml(str(xml_path)))

    def test_full_song_video_requires_more_footage_before_renaming(self):
        renders = self.root / "renders"
        output = self.root / "output"
        renders.mkdir()
        output.mkdir()
        audio = self.root / "master.wav"
        audio.write_bytes(b"audio")
        clip = renders / "short.mp4"
        clip.write_bytes(b"video")

        with (
            patch(
                "hms_master_gui.probe_media",
                side_effect=[
                    {"has_audio": True, "duration": 20.0},
                    {"has_video": True, "duration": 5.0},
                ],
            ),
            patch("hms_master_gui.RollbackStore") as rollback_store,
            patch("hms_master_gui.run_step_1_shot_renamer") as renamer,
        ):
            with self.assertRaisesRegex(ValueError, "Add more video shots/files"):
                execute_pipeline(
                    str(audio),
                    str(renders),
                    "track",
                    output_dir=output,
                    include_patterns=["*.mp4"],
                    full_song=True,
                )

        rollback_store.return_value.begin_run.assert_not_called()
        renamer.assert_not_called()
        self.assertEqual(clip.read_bytes(), b"video")

    def test_full_song_video_pipeline_passes_full_song_timeline_mode(self):
        renders = self.root / "renders"
        output = self.root / "output"
        renders.mkdir()
        output.mkdir()
        audio = self.root / "master.wav"
        audio.write_bytes(b"audio")
        clip = renders / "shot.mp4"
        clip.write_bytes(b"video")

        def write_analysis_files(*args, output_dir=None, **kwargs):
            output_path = Path(output_dir)
            (output_path / "track_hooktimestamp.txt").write_text(
                "0.000\n120.000\n120.000\n", encoding="utf-8"
            )
            (output_path / "track_thebeats.txt").write_text("", encoding="utf-8")
            return {"duration": 120.0}

        with (
            patch(
                "hms_master_gui.probe_media",
                side_effect=[
                    {"has_audio": True, "duration": 120.0},
                    {"has_video": True, "duration": 120.0},
                ],
            ),
            patch("hms_master_gui.RollbackStore") as rollback_store,
            patch(
                "hms_master_gui.run_step_0_audio_analysis",
                side_effect=write_analysis_files,
            ) as analysis,
            patch(
                "hms_master_gui.run_step_1_shot_renamer",
                return_value=[clip],
            ),
            patch("hms_master_gui.run_step_2_audio_trimmer"),
            patch("hms_master_gui.run_step_3_sync_metadata"),
            patch(
                "hms_master_gui.run_step_4_generate_davinci_xml",
                return_value=output / "track_davinci_timeline.xml",
            ) as xml_generator,
        ):
            rollback_store.return_value.begin_run.return_value = "run_001"
            execute_pipeline(
                str(audio),
                str(renders),
                "track",
                output_dir=output,
                include_patterns=["*.mp4"],
                full_song=True,
            )

        self.assertTrue(analysis.call_args.kwargs["full_song"])
        self.assertEqual(xml_generator.call_args.kwargs["total_duration"], 120.0)
        self.assertTrue(xml_generator.call_args.kwargs["full_song_video"])

    def test_cli_full_song_flag_enables_video_full_song_mode(self):
        from hms_v31_patcher import build_argument_parser, dispatch_cli

        args = build_argument_parser().parse_args(
            [
                "--audio", "master.wav",
                "--renders", "renders",
                "--slug", "track",
                "--include", "*.mp4",
                "--full-song",
            ]
        )
        with patch("hms_master_gui.execute_pipeline") as pipeline:
            self.assertTrue(dispatch_cli(args))

        self.assertTrue(pipeline.call_args.kwargs["full_song"])

    def test_rollback_restores_preexisting_subtitle_sidecar(self):
        output = self.root / "output"
        output.mkdir()
        subtitle_file = output / "track_subtitles.srt"
        subtitle_file.write_text("original\n", encoding="utf-8")
        store = RollbackStore(root_dir=self.root)
        run_id = store.begin_run(
            "track",
            "master.wav",
            str(self.root),
            output,
        )
        subtitle_file.write_text("generated\n", encoding="utf-8")
        manifest = store._read_manifest(run_id)
        manifest["status"] = "completed"
        manifest["rename_state"] = "restored"
        store._write_json(store._manifest_path(run_id), manifest)

        store.restore_run(run_id)

        self.assertEqual(subtitle_file.read_text(encoding="utf-8"), "original\n")


class AuditAndSafetyRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name).resolve()

    def tearDown(self):
        set_dry_run(False)
        self.temp_dir.cleanup()

    def test_end_of_track_rms_hook_clamps_and_trims_short_wav_cleanly(self):
        import soundfile as sf
        from hms_master_gui import run_step_0_audio_analysis

        sr = 22050
        samples = np.zeros((int(10.0 * sr), 2), dtype=np.float32)
        t = np.linspace(0, 4.0, int(4.0 * sr), endpoint=False, dtype=np.float32)
        tone = 0.5 * np.sin(2.0 * np.pi * 220.0 * t)
        samples[-len(tone) :, 0] = tone
        samples[-len(tone) :, 1] = tone
        audio = self.root / "outro_heavy.wav"
        sf.write(str(audio), samples, samplerate=sr, subtype="PCM_24")
        out_dir = self.root / "output"

        result = run_step_0_audio_analysis(
            str(audio),
            "outro_heavy",
            target_bpm=120.0,
            window_duration=4.0,
            output_dir=out_dir,
        )
        self.assertLessEqual(result["hook_start_s"] + 4.0, 10.0 + 1e-6)

        trimmed = run_step_2_audio_trimmer(
            str(audio),
            "outro_heavy",
            output_dir=out_dir,
        )
        self.assertTrue(trimmed.is_file())
        info = sf.info(str(trimmed))
        self.assertEqual(info.frames, int(4.0 * sr))
        self.assertEqual(info.subtype, "PCM_24")

    def test_non_24fps_video_emits_24fps_clipitem_out_and_source_fps_file_duration(self):
        from hms_v31_patcher import verify_davinci_xml

        output = self.root / "output"
        renders = self.root / "renders"
        output.mkdir()
        renders.mkdir()
        clip_30 = renders / "shot1.mp4"
        clip_60 = renders / "shot2.mp4"
        clip_30.write_bytes(b"video30")
        clip_60.write_bytes(b"video60")
        (output / f"track{MASTER_AUDIO_SUFFIX}").write_bytes(b"audio")
        (output / "track_thebeats.txt").write_text("1.0\n", encoding="utf-8")

        audio_meta = {
            "has_audio": True,
            "duration": 20.0,
            "samplerate": 48000,
            "channels": 2,
            "depth": 24,
        }
        clip_metas = [
            {
                "has_video": True,
                "has_audio": False,
                "duration": 10.0,
                "width": 1920,
                "height": 1080,
                "fps": "30",
                "samplerate": 48000,
                "channels": 2,
                "depth": 24,
            },
            {
                "has_video": True,
                "has_audio": False,
                "duration": 10.0,
                "width": 1920,
                "height": 1080,
                "fps": "60",
                "samplerate": 48000,
                "channels": 2,
                "depth": 24,
            },
        ]

        with patch("hms_master_gui.probe_media", side_effect=[audio_meta, *clip_metas]):
            xml_path = run_step_4_generate_davinci_xml(
                "track",
                str(renders),
                fps=24,
                total_duration=20.0,
                output_dir=output,
                selected_files=[clip_30, clip_60],
                full_song_video=True,
            )

        root = ET.parse(xml_path).getroot()
        clips = root.findall("./sequence/media/video/track/clipitem")
        self.assertEqual([c.findtext("out") for c in clips], ["240", "240"])
        self.assertEqual([c.findtext("./file/duration") for c in clips], ["300", "600"])
        self.assertTrue(verify_davinci_xml(str(xml_path)))

    def test_interrupted_restore_resumes_when_clip_already_at_destination(self):
        renders = self.root / "renders"
        output = self.root / "output"
        renders.mkdir()
        output.mkdir()
        (output / "track_hooktimestamp.txt").write_text("0\n40\n40\n", encoding="utf-8")
        clip1 = renders / "shot1.mp4"
        clip2 = renders / "shot2.mp4"
        clip1.write_bytes(b"first")
        clip2.write_bytes(b"second")

        store = RollbackStore(root_dir=self.root)
        run_id = store.begin_run("track", str(self.root / "master.wav"), str(renders), output)
        store.set_rename_map(
            run_id,
            [
                {"original": "orig_a.mp4", "new": "shot1.mp4"},
                {"original": "orig_b.mp4", "new": "shot2.mp4"},
            ],
            state="completed",
        )
        (output / "track_hooktimestamp.txt").write_text("5\n45\n40\n", encoding="utf-8")
        store.finish_run(run_id, "completed", marker_count=1)

        clip1.rename(renders / "orig_a.mp4")
        manifest = store._read_manifest(run_id)
        manifest["status"] = "restoring"
        store._save_manifest(manifest)

        restored = store.restore_run(run_id)
        self.assertEqual(restored["status"], "restored")
        self.assertEqual((renders / "orig_a.mp4").read_bytes(), b"first")
        self.assertEqual((renders / "orig_b.mp4").read_bytes(), b"second")
        self.assertEqual(
            (output / "track_hooktimestamp.txt").read_text(encoding="utf-8"),
            "0\n40\n40\n",
        )

    def test_failed_clip_rename_during_restore_leaves_output_dir_untouched(self):
        renders = self.root / "renders"
        output = self.root / "output"
        renders.mkdir()
        output.mkdir()
        hook_file = output / "track_hooktimestamp.txt"
        hook_file.write_text("before\n", encoding="utf-8")
        clip = renders / "shot1.mp4"
        clip.write_bytes(b"clip")

        store = RollbackStore(root_dir=self.root)
        run_id = store.begin_run("track", str(self.root / "master.wav"), str(renders), output)
        store.set_rename_map(
            run_id,
            [{"original": "orig_a.mp4", "new": "shot1.mp4"}],
            state="completed",
        )
        hook_file.write_text("after\n", encoding="utf-8")
        store.finish_run(run_id, "completed", marker_count=1)

        with patch.object(Path, "rename", side_effect=PermissionError("Locked by Resolve")):
            with self.assertRaises(PermissionError):
                store.restore_run(run_id)

        self.assertEqual(hook_file.read_text(encoding="utf-8"), "after\n")
        self.assertTrue(clip.is_file())

    def test_unsupported_m4a_and_bad_srt_rejected_before_rollback_or_rename(self):
        renders = self.root / "renders"
        output = self.root / "output"
        renders.mkdir()
        output.mkdir()
        clip = renders / "shot_a.mp4"
        clip.write_bytes(b"video")
        bad_audio = self.root / "song.m4a"
        bad_audio.write_bytes(b"m4a-data")
        valid_audio = self.root / "song.wav"
        valid_audio.write_bytes(b"wav-data")
        bad_srt = self.root / "broken.srt"
        bad_srt.write_text("not a valid subtitle file\n", encoding="utf-8")

        with (
            patch("hms_master_gui.RollbackStore") as store_mock,
            patch("hms_master_gui.run_step_1_shot_renamer") as renamer_mock,
        ):
            with self.assertRaisesRegex(ValueError, "Unsupported audio format"):
                execute_pipeline(
                    str(bad_audio),
                    str(renders),
                    "track",
                    output_dir=output,
                    include_patterns=["shot_a.mp4"],
                    full_song=True,
                )
            with self.assertRaisesRegex(ValueError, "Invalid SRT"):
                execute_pipeline(
                    str(valid_audio),
                    str(renders),
                    "track",
                    output_dir=output,
                    include_patterns=["shot_a.mp4"],
                    subtitle_path=bad_srt,
                )

        store_mock.return_value.begin_run.assert_not_called()
        renamer_mock.assert_not_called()

    def test_slug_fallback_and_validation_rejects_windows_hazards(self):
        from hms_safety import validate_slug

        self.assertEqual(derive_slug_from_audio("C:\\audio\\_master.wav"), "track")
        self.assertEqual(
            derive_slug_from_audio("C:\\audio\\MONSTERv2_Stems_clean_MASTER_MIX.wav"),
            "monsterv2_stems_clean",
        )
        self.assertEqual(validate_slug("valid_slug_1"), "valid_slug_1")
        for bad in ("", ".", "..", "a:b", "CON", "clip?"):
            with self.assertRaises(ValueError):
                validate_slug(bad)

    def test_verify_davinci_xml_handles_empty_and_bad_timebase(self):
        from hms_v31_patcher import verify_davinci_xml

        empty_tb = self.root / "empty.xml"
        empty_tb.write_text(
            '<?xml version="1.0" encoding="utf-8"?><xmeml version="5"><sequence><rate><timebase/></rate></sequence></xmeml>',
            encoding="utf-8",
        )
        bad_tb = self.root / "bad.xml"
        bad_tb.write_text(
            '<?xml version="1.0" encoding="utf-8"?><xmeml version="5"><sequence><rate><timebase>abc</timebase></rate></sequence></xmeml>',
            encoding="utf-8",
        )
        self.assertFalse(verify_davinci_xml(str(empty_tb)))
        self.assertFalse(verify_davinci_xml(str(bad_tb)))

    def test_probe_media_normalizes_zero_depth_and_missing_ffprobe(self):
        import json
        import subprocess
        from hms_metadata import probe_media

        empty_file = self.root / "empty.wav"
        empty_file.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "0 bytes"):
            probe_media(empty_file)

        media = self.root / "sample.mp4"
        media.write_bytes(b"data")
        payload = json.dumps(
            {
                "format": {"duration": "5.0"},
                "streams": [
                    {
                        "codec_type": "audio",
                        "sample_rate": "48000",
                        "channels": 2,
                        "bits_per_sample": "0",
                    }
                ],
            }
        )
        completed = subprocess.CompletedProcess(["ffprobe"], 0, stdout=payload, stderr="")
        with patch("hms_metadata.subprocess.run", return_value=completed):
            meta = probe_media(media)
        self.assertEqual(meta["depth"], 24)

        with patch("hms_metadata.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(FileNotFoundError, "ffprobe"):
                probe_media(media)

    def test_cli_supports_image_only_and_subtitles_flags(self):
        from hms_v31_patcher import build_argument_parser, dispatch_cli

        args = build_argument_parser().parse_args(
            [
                "--audio", "master.wav",
                "--renders", "images",
                "--slug", "track",
                "--include", "*.png",
                "--image-only",
                "--subtitles", "lyrics.srt",
            ]
        )
        with patch("hms_master_gui.execute_pipeline") as pipeline:
            self.assertTrue(dispatch_cli(args))

        self.assertTrue(pipeline.call_args.kwargs["image_only"])
        self.assertEqual(pipeline.call_args.kwargs["subtitle_path"], "lyrics.srt")

    def test_gui_snapshots_form_state_on_main_thread_and_guards_null_stdout(self):
        from hms_master_gui import HMSMasterGUI, SafeLogRedirector

        class Value:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

        class Button:
            def __init__(self):
                self.states = []

            def config(self, **kwargs):
                self.states.append(kwargs["state"])

        gui = object.__new__(HMSMasterGUI)
        gui._bpm_estimation_pending = False
        gui._pipeline_running = False
        gui.audio_var = Value("master.wav")
        gui.renders_var = Value("renders")
        gui.output_var = Value("output")
        gui.slug_var = Value("track")
        gui.bpm_var = Value("128.0")
        gui.duration_var = Value("")
        gui.dry_run_var = Value(True)
        gui.include_var = Value("shot1.mp4")
        gui.exclude_var = Value("")
        gui.image_duration_var = Value("Full song")
        gui.run_all_btn = Button()
        gui.step_0_btn = Button()
        gui._action_buttons = [Button()]

        with patch("hms_master_gui.threading.Thread") as thread_mock:
            gui._start_complete_pipeline()
            gui._start_complete_pipeline()  # Blocked while already running

        thread_mock.assert_called_once()
        passed_config = thread_mock.call_args.kwargs["args"][4]
        self.assertIsInstance(passed_config, dict)
        self.assertTrue(passed_config["full_song"])
        self.assertEqual(gui._action_buttons[0].states, ["disabled"])

        dummy_widget = type("Text", (), {"after": lambda self, *args: None})()
        redirector = SafeLogRedirector(dummy_widget, None)
        redirector.write("hello\n")
        redirector.flush()

    def test_atomic_write_text_preserves_existing_file_on_empty_write_error(self):
        from hms_manifest import write_text_atomic

        target = self.root / "keep.txt"
        write_text_atomic(target, "original\n")
        with self.assertRaises(OSError):
            write_text_atomic(target, "")
        self.assertEqual(target.read_text(encoding="utf-8"), "original\n")
        self.assertEqual(list(self.root.glob("*.tmp")), [])


class WebDawGuiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name).resolve()

    def tearDown(self):
        set_dry_run(False)
        self.temp_dir.cleanup()

    def test_web_ui_html_exists_and_contains_dark_console_hooks(self):
        from hms_web_gui import WEB_UI_FILENAME, resolve_asset_path

        html_path = resolve_asset_path(WEB_UI_FILENAME)
        self.assertIsNotNone(html_path)
        html = html_path.read_text(encoding="utf-8")
        self.assertIn("color-scheme: dark;", html)
        self.assertIn("337 WEST // HOOK MANAGEMENT SYSTEM", html)
        self.assertIn('id="targetBpm"', html)
        self.assertIn('id="durationSeconds"', html)
        self.assertIn("window.pywebview", html)
        # Experimental full-song, image-only, and SRT controls are hidden from the GUI.
        self.assertNotIn('id="mediaMode"', html)
        self.assertNotIn('id="durationMode"', html)
        self.assertNotIn('id="includeSubtitles"', html)
        self.assertNotIn("EXPERIMENTAL", html)

    def test_web_bridge_initial_state_and_log_polling(self):
        from hms_web_gui import HMSWebBridge, WebLogCapture

        capture = WebLogCapture()
        out_dir = self.root / "output"
        bridge = HMSWebBridge(
            dry_run=True,
            output_dir=out_dir,
            root_dir=self.root,
            log_capture=capture,
        )
        init = bridge.get_initial_state()
        self.assertTrue(init["dry_run"])
        self.assertEqual(init["output_dir"], str(out_dir))
        self.assertTrue(init["icon_data_url"].startswith("data:image/x-icon;base64,"))

        capture.append("[INFO] ready\n")
        polled = bridge.poll_state(0)
        self.assertEqual(polled["logs"], ["[INFO] ready\n"])
        self.assertEqual(polled["next_cursor"], 1)
        self.assertEqual(bridge.poll_state(1)["logs"], [])

    def test_web_bridge_bpm_estimation_and_stale_generation_guard(self):
        from hms_web_gui import HMSWebBridge

        bridge = HMSWebBridge(root_dir=self.root)
        first_audio = self.root / "song_one.wav"
        second_audio = self.root / "song_two.wav"
        first_audio.write_bytes(b"wav1")
        second_audio.write_bytes(b"wav2")

        bridge._audio_selection_generation = 2
        bridge._selected_audio_path = str(second_audio.resolve())
        bridge._bpm_pending = True
        with patch("hms_master_gui.estimate_audio_bpm", return_value=142.5):
            bridge._estimate_bpm_worker(str(first_audio), 1)
        self.assertTrue(bridge._bpm_pending)
        self.assertEqual(bridge._bpm_applied_generation, 0)

        with patch("hms_master_gui.estimate_audio_bpm", return_value=128.25):
            bridge._estimate_bpm_worker(str(second_audio), 2)
        state = bridge.poll_state(0)
        self.assertFalse(state["bpm_pending"])
        self.assertEqual(state["bpm_applied_generation"], 2)
        self.assertEqual(state["estimated_bpm"], "128.25")

    def test_web_bridge_choose_render_clips_rejects_outside_files(self):
        from hms_web_gui import HMSWebBridge

        renders = self.root / "renders"
        other = self.root / "other"
        renders.mkdir()
        other.mkdir()
        valid_clip = renders / "shot_a.mp4"
        outside_clip = other / "shot_b.mp4"
        valid_clip.write_bytes(b"vid")
        outside_clip.write_bytes(b"vid")

        bridge = HMSWebBridge(root_dir=self.root)
        fake_window = type(
            "FakeWindow",
            (),
            {"create_file_dialog": lambda self, *a, **kw: (str(outside_clip),)},
        )()
        bridge.attach_window(fake_window)
        rejected = bridge.choose_render_clips(str(renders), "Standard Hook Video")
        self.assertFalse(rejected["ok"])

        fake_window_ok = type(
            "FakeWindow",
            (),
            {"create_file_dialog": lambda self, *a, **kw: (str(valid_clip),)},
        )()
        bridge.attach_window(fake_window_ok)
        accepted = bridge.choose_render_clips(str(renders), "Standard Hook Video")
        self.assertTrue(accepted["ok"])
        self.assertEqual(accepted["include_patterns"], "shot_a.mp4")

    def test_cli_tk_flag_parses_and_rejects_headless_actions(self):
        from hms_v31_patcher import build_argument_parser, dispatch_cli

        parser = build_argument_parser()
        args = parser.parse_args(["--tk", "--dry-run"])
        self.assertTrue(args.tk)
        self.assertFalse(dispatch_cli(args, gui_factory=object))

        bad_args = parser.parse_args(["--tk", "--rollback"])
        with self.assertRaises(ValueError):
            dispatch_cli(bad_args)

    def test_waveform_analysis_and_manual_hook_start_override(self):
        import numpy as np
        import soundfile as sf
        from hms_master_gui import (
            analyze_audio_waveform,
            run_step_0_audio_analysis,
            run_step_2_audio_trimmer,
        )

        sr = 22050
        samples = np.zeros((int(10.0 * sr), 2), dtype=np.float32)
        t = np.linspace(0.0, 3.0, int(3.0 * sr), endpoint=False, dtype=np.float32)
        tone = 0.6 * np.sin(2.0 * np.pi * 220.0 * t)
        samples[int(6.0 * sr) : int(9.0 * sr), 0] = tone
        samples[int(6.0 * sr) : int(9.0 * sr), 1] = tone
        audio = self.root / "hook_override.wav"
        sf.write(str(audio), samples, samplerate=sr, subtype="PCM_24")

        out_dir = self.root / "output"
        out_dir.mkdir()

        wf = analyze_audio_waveform(audio, window_duration=4.0, num_bins=80)
        self.assertEqual(len(wf["peaks"]), 80)
        self.assertEqual(len(wf["rms"]), 80)
        self.assertFalse(wf["window_exceeds_audio"])
        self.assertAlmostEqual(wf["duration"], 10.0, places=2)

        auto_res = run_step_0_audio_analysis(
            str(audio), "auto_demo", target_bpm=120.0, window_duration=4.0, output_dir=out_dir
        )
        self.assertEqual(auto_res["hook_mode"], "auto_rms")
        self.assertAlmostEqual(wf["auto_hook_start_s"], auto_res["hook_start_s"], places=2)

        manual_res = run_step_0_audio_analysis(
            str(audio),
            "manual_demo",
            target_bpm=120.0,
            window_duration=4.0,
            output_dir=out_dir,
            hook_start_s=1.75,
        )
        self.assertEqual(manual_res["hook_mode"], "manual")
        self.assertAlmostEqual(manual_res["hook_start_s"], 1.75, places=3)
        self.assertAlmostEqual(manual_res["hook_end_s"], 5.75, places=3)

        trimmed = run_step_2_audio_trimmer(str(audio), "manual_demo", output_dir=out_dir)
        self.assertTrue(trimmed.is_file() and trimmed.stat().st_size > 44)

        short_wf = analyze_audio_waveform(audio, window_duration=25.0, num_bins=32)
        self.assertTrue(short_wf["window_exceeds_audio"])

        with self.assertRaisesRegex(ValueError, "exceeds maximum allowed start"):
            run_step_0_audio_analysis(
                str(audio),
                "oob_demo",
                target_bpm=120.0,
                window_duration=4.0,
                output_dir=out_dir,
                hook_start_s=7.5,
            )

        with self.assertRaisesRegex(ValueError, "non-negative"):
            run_step_0_audio_analysis(
                str(audio),
                "neg_demo",
                target_bpm=120.0,
                window_duration=4.0,
                output_dir=out_dir,
                hook_start_s=-1.0,
            )

    def test_execute_pipeline_rejects_out_of_bounds_hook_start_before_mutations(self):
        import numpy as np
        import soundfile as sf

        sr = 22050
        audio = self.root / "short_master.wav"
        sf.write(str(audio), np.zeros((int(8.0 * sr), 2), dtype=np.float32), samplerate=sr, subtype="PCM_24")
        renders = self.root / "renders"
        renders.mkdir()
        (renders / "shot_a.mp4").write_bytes(b"video")
        out_dir = self.root / "output"
        out_dir.mkdir()

        with (
            patch("hms_master_gui.RollbackStore") as store_mock,
            patch("hms_master_gui.run_step_1_shot_renamer") as renamer_mock,
        ):
            with self.assertRaisesRegex(ValueError, "exceeds maximum allowed start"):
                execute_pipeline(
                    str(audio),
                    str(renders),
                    "track",
                    duration=4.0,
                    output_dir=out_dir,
                    include_patterns=["shot_a.mp4"],
                    hook_start_s=6.0,
                )

        store_mock.return_value.begin_run.assert_not_called()
        renamer_mock.assert_not_called()

    def test_cli_hook_start_flag_and_conflict_guards(self):
        from hms_v31_patcher import build_argument_parser, dispatch_cli

        parser = build_argument_parser()
        args = parser.parse_args(
            [
                "--audio", "master.wav",
                "--renders", "renders",
                "--slug", "track",
                "--include", "shot*.mp4",
                "--hook-start", "14.25",
            ]
        )
        with patch("hms_master_gui.execute_pipeline") as pipeline:
            self.assertTrue(dispatch_cli(args))
        self.assertEqual(pipeline.call_args.kwargs["hook_start_s"], 14.25)

        for bad_argv in (
            ["--audio", "master.wav", "--renders", "renders", "--slug", "track", "--full-song", "--hook-start", "5.0"],
            ["--rollback", "--hook-start", "5.0"],
            ["--verify-only", "--slug", "track", "--hook-start", "5.0"],
        ):
            with self.assertRaises(ValueError):
                dispatch_cli(parser.parse_args(bad_argv))

    def test_web_bridge_waveform_recalc_and_byte_range_preview(self):
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        import numpy as np
        import soundfile as sf
        from hms_web_gui import HMSWebBridge, WEB_UI_FILENAME, resolve_asset_path

        html = resolve_asset_path(WEB_UI_FILENAME).read_text(encoding="utf-8")
        for token in ('id="waveformCanvas"', 'id="hookStartSeconds"', 'id="playHookBtn"', 'id="stopAudioBtn"', 'id="autoRmsBtn"'):
            self.assertIn(token, html)

        sr = 22050
        samples = np.zeros((int(8.0 * sr), 2), dtype=np.float32)
        t = np.linspace(0.0, 2.0, int(2.0 * sr), endpoint=False, dtype=np.float32)
        samples[int(4.0 * sr) : int(6.0 * sr), 0] = 0.5 * np.sin(2.0 * np.pi * 180.0 * t)
        samples[int(4.0 * sr) : int(6.0 * sr), 1] = 0.5 * np.sin(2.0 * np.pi * 180.0 * t)
        audio = self.root / "bridge_preview.wav"
        sf.write(str(audio), samples, samplerate=sr, subtype="PCM_24")

        bridge = HMSWebBridge(root_dir=self.root)
        try:
            bridge._audio_selection_generation = 1
            bridge._selected_audio_path = str(audio.resolve())
            bridge._bpm_pending = True
            bridge._estimate_bpm_worker(str(audio), 1, window_duration=4.0)

            polled = bridge.poll_state(0)
            self.assertEqual(polled["waveform_generation"], 1)
            wf = polled["waveform"]
            self.assertIsNotNone(wf)
            self.assertEqual(len(wf["peaks"]), 240)
            self.assertTrue(wf["audio_url"].startswith("http://127.0.0.1:"))

            # Verify HTTP 206 byte-range seeking and invalid-token 404 guard.
            req = Request(wf["audio_url"], headers={"Range": "bytes=0-15"})
            with urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(len(resp.read()), 16)

            bad_url = wf["audio_url"].rsplit("/audio/", 1)[0] + "/audio/wrong_token"
            with self.assertRaises(HTTPError) as ctx:
                urlopen(bad_url, timeout=5)
            try:
                self.assertEqual(ctx.exception.code, 404)
            finally:
                ctx.exception.close()

            # Verify fast recalculate_auto_hook updates window bounds.
            recalc = bridge.recalculate_auto_hook("2.0")
            self.assertTrue(recalc["ok"])
            self.assertEqual(recalc["window_duration"], 2.0)
            self.assertAlmostEqual(recalc["max_hook_start_s"], 6.0, places=2)
        finally:
            bridge.close()

    def test_studio_preferences_persistence_resilience_and_cli_precedence(self):
        from hms_manifest import StudioPreferencesStore, write_text_atomic
        from hms_web_gui import HMSWebBridge

        prefs_file = self.root / "prefs" / "settings.json"
        renders = self.root / "studio_renders"
        saved_out = self.root / "saved_out"
        cli_out = self.root / "cli_out"
        renders.mkdir()

        store = StudioPreferencesStore(settings_path=prefs_file)
        saved = store.save(
            {
                "renders_dir": str(renders),
                "output_dir": str(saved_out),
                "duration": "35.5",
                "exclude_patterns": "*_wip*",
                "window_width": 500,  # Below minimum -> clamped
                "window_height": 900,
            }
        )
        self.assertEqual(saved["window_width"], StudioPreferencesStore.MIN_WINDOW_WIDTH)
        self.assertEqual(saved["window_height"], 900)

        # Bridge without explicit output_dir loads saved preferences.
        b_saved = HMSWebBridge(root_dir=self.root, preferences_store=store)
        try:
            init_saved = b_saved.get_initial_state()
            self.assertEqual(init_saved["renders_dir"], str(renders.resolve()))
            self.assertEqual(init_saved["output_dir"], str(saved_out.resolve()))
            self.assertEqual(init_saved["duration"], "35.5")
            self.assertEqual(init_saved["exclude_patterns"], "*_wip*")
        finally:
            b_saved.close()

        # Explicit CLI output_dir wins over saved output_dir.
        b_cli = HMSWebBridge(output_dir=cli_out, root_dir=self.root, preferences_store=store)
        try:
            self.assertEqual(b_cli.get_initial_state()["output_dir"], str(cli_out.resolve()))
            reset_res = b_cli.reset_preferences()
            self.assertTrue(reset_res["ok"])
            self.assertEqual(reset_res["duration"], "40.0")
            self.assertFalse(prefs_file.exists())
        finally:
            b_cli.close()

        # Deleted renders folder & corrupt JSON both fall back cleanly.
        store.save({"renders_dir": str(renders)})
        renders.rmdir()
        self.assertEqual(store.load()["renders_dir"], "")
        write_text_atomic(prefs_file, "{corrupt json")
        self.assertEqual(store.load()["duration"], "40.0")

    def test_visual_clip_queue_inspection_ordering_caching_and_errors(self):
        from hms_web_gui import HMSWebBridge, WEB_UI_FILENAME, resolve_asset_path

        html = resolve_asset_path(WEB_UI_FILENAME).read_text(encoding="utf-8")
        for token in (
            'id="clipQueuePanel"',
            'id="clipQueueList"',
            'id="clipCoverageChip"',
            'id="resetPrefsBtn"',
            'id="refreshQueueBtn"',
        ):
            self.assertIn(token, html)

        renders = self.root / "renders"
        renders.mkdir()
        clip_b = renders / "uuid_b.mp4"
        clip_a = renders / "uuid_a.mov"
        clip_bad = renders / "corrupt.mp4"
        clip_b.write_bytes(b"video-b")
        clip_a.write_bytes(b"video-a")
        clip_bad.write_bytes(b"broken")

        def fake_probe(path):
            name = Path(path).name
            if name == "corrupt.mp4":
                raise RuntimeError("Invalid moov atom")
            if name == "uuid_b.mp4":
                return {
                    "has_video": True,
                    "has_audio": True,
                    "duration": 15.25,
                    "width": 1920,
                    "height": 1080,
                    "fps": "24000/1001",
                }
            return {
                "has_video": True,
                "has_audio": False,
                "duration": 10.5,
                "width": 1080,
                "height": 1920,
                "fps": "60/1",
            }

        bridge = HMSWebBridge(root_dir=self.root)
        try:
            with patch("hms_web_gui.probe_media", side_effect=fake_probe) as mocked_probe:
                res = bridge.inspect_render_clips(
                    str(renders), "uuid_b.mp4, uuid_a.mov, corrupt.mp4", ""
                )
                # Reorder should reuse cache for valid clips without re-probing them.
                res_reordered = bridge.inspect_render_clips(
                    str(renders), "uuid_a.mov, uuid_b.mp4", ""
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["clip_count"], 3)
            self.assertEqual(res["error_count"], 1)
            self.assertAlmostEqual(res["total_duration"], 25.75, places=2)
            self.assertEqual([c["name"] for c in res["clips"]], ["uuid_b.mp4", "uuid_a.mov", "corrupt.mp4"])
            self.assertEqual(res["clips"][0]["target_name"], "shot1.mp4")
            self.assertEqual(res["clips"][0]["fps"], "23.98")
            self.assertEqual(res["clips"][1]["fps"], "60")
            self.assertIn("Invalid moov atom", res["clips"][2]["error"])

            self.assertTrue(res_reordered["ok"])
            self.assertEqual([c["name"] for c in res_reordered["clips"]], ["uuid_a.mov", "uuid_b.mp4"])
            self.assertEqual(res_reordered["clips"][0]["target_name"], "shot1.mov")
            self.assertEqual(mocked_probe.call_count, 3)

            empty_res = bridge.inspect_render_clips(str(renders), "", "")
            self.assertTrue(empty_res["ok"] and empty_res["clip_count"] == 0)
        finally:
            bridge.close()

    def test_davinci_xml_emits_linked_stereo_pair_for_stereo_wav_and_mono_for_mono_wav(self):
        from xml.etree import ElementTree as ET
        from hms_master_gui import run_step_4_generate_davinci_xml
        from hms_safety import MASTER_AUDIO_SUFFIX
        from hms_v31_patcher import verify_davinci_xml

        renders = self.root / "renders"
        output = self.root / "output"
        renders.mkdir()
        output.mkdir()
        clip = renders / "shot1.mp4"
        clip.write_bytes(b"video")
        (output / "stereo_track_thebeats.txt").write_text("0.500\n", encoding="utf-8")
        (output / f"stereo_track{MASTER_AUDIO_SUFFIX}").write_bytes(b"wav")
        (output / "mono_track_thebeats.txt").write_text("0.500\n", encoding="utf-8")
        (output / f"mono_track{MASTER_AUDIO_SUFFIX}").write_bytes(b"wav")

        video_meta = {
            "has_video": True,
            "has_audio": False,
            "duration": 10.0,
            "width": 1920,
            "height": 1080,
            "fps": "24/1",
            "samplerate": 48000,
            "channels": 2,
            "depth": 24,
        }

        with patch(
            "hms_master_gui.probe_media",
            side_effect=[
                {"has_audio": True, "duration": 10.0, "samplerate": 48000, "channels": 2, "depth": 24},
                video_meta,
            ],
        ):
            stereo_xml = run_step_4_generate_davinci_xml(
                "stereo_track",
                str(renders),
                fps=24,
                total_duration=10.0,
                output_dir=output,
                selected_files=[clip],
            )
        stereo_root = ET.parse(stereo_xml).getroot()
        stereo_tracks = stereo_root.findall("./sequence/media/audio/track")
        self.assertEqual(len(stereo_tracks), 1)
        self.assertIsNone(stereo_tracks[0].find("outputchannelindex"))
        self.assertEqual(stereo_tracks[0].findtext("./clipitem/file/media/audio/channelcount"), "2")
        self.assertEqual(stereo_tracks[0].findtext("./clipitem/sourcetrack/trackindex"), "1")
        self.assertTrue(verify_davinci_xml(str(stereo_xml)))

        # Adding <outputchannelindex>1</outputchannelindex> to a 2-channel master track must fail.
        broken_xml = output / "broken_stereo.xml"
        ET.SubElement(stereo_tracks[0], "outputchannelindex").text = "1"
        broken_xml.write_bytes(ET.tostring(stereo_root, encoding="utf-8", xml_declaration=True))
        self.assertFalse(verify_davinci_xml(str(broken_xml)))

        # Mono WAV must emit a single 1.0 mono track with outputchannelindex=1.
        with patch(
            "hms_master_gui.probe_media",
            side_effect=[
                {"has_audio": True, "duration": 10.0, "samplerate": 48000, "channels": 1, "depth": 24},
                video_meta,
            ],
        ):
            mono_xml = run_step_4_generate_davinci_xml(
                "mono_track",
                str(renders),
                fps=24,
                total_duration=10.0,
                output_dir=output,
                selected_files=[clip],
            )
        mono_root = ET.parse(mono_xml).getroot()
        mono_tracks = mono_root.findall("./sequence/media/audio/track")
        self.assertEqual(len(mono_tracks), 1)
        self.assertEqual(mono_tracks[0].findtext("outputchannelindex"), "1")
        self.assertEqual(mono_tracks[0].findtext("./clipitem/file/media/audio/channelcount"), "1")
        self.assertTrue(verify_davinci_xml(str(mono_xml)))

        # Verify generated OpenTimelineIO (.otio) for both stereo and mono tracks.
        import json
        from hms_safety import OTIO_TIMELINE_SUFFIX
        from hms_v31_patcher import verify_davinci_otio

        stereo_otio = output / f"stereo_track{OTIO_TIMELINE_SUFFIX}"
        mono_otio = output / f"mono_track{OTIO_TIMELINE_SUFFIX}"
        self.assertTrue(stereo_otio.is_file() and mono_otio.is_file())
        self.assertTrue(verify_davinci_otio(str(stereo_otio)))
        self.assertTrue(verify_davinci_otio(str(mono_otio)))

        stereo_data = json.loads(stereo_otio.read_text(encoding="utf-8"))
        self.assertEqual(stereo_data["OTIO_SCHEMA"], "Timeline.1")
        self.assertEqual(
            stereo_data["tracks"]["children"][1]["metadata"]["Resolve_OTIO"]["Audio Type"],
            "Stereo",
        )
        self.assertEqual(len(stereo_data["tracks"]["markers"]), 1)
        self.assertEqual(stereo_data["tracks"]["markers"][0]["color"], "BLUE")

        mono_data = json.loads(mono_otio.read_text(encoding="utf-8"))
        self.assertEqual(
            mono_data["tracks"]["children"][1]["metadata"]["Resolve_OTIO"]["Audio Type"],
            "Mono",
        )

        # Out-of-bounds OTIO marker must fail verify_davinci_otio.
        bad_otio = output / "bad_marker.otio"
        stereo_data["tracks"]["markers"][0]["marked_range"]["start_time"]["value"] = 9999.0
        bad_otio.write_text(json.dumps(stereo_data), encoding="utf-8")
        self.assertFalse(verify_davinci_otio(str(bad_otio)))

    def test_rollback_restores_preexisting_otio_timeline_and_verify_supports_legacy_xml_only(self):
        from hms_master_gui import verify_pipeline_outputs
        from hms_safety import MASTER_AUDIO_SUFFIX, OTIO_TIMELINE_SUFFIX, RollbackStore

        renders = self.root / "renders"
        output = self.root / "output"
        renders.mkdir()
        output.mkdir()
        (renders / "shot1.mp4").write_bytes(b"video")
        otio_file = output / f"track{OTIO_TIMELINE_SUFFIX}"
        otio_file.write_text('{"OTIO_SCHEMA": "Timeline.1", "marker": "old"}\n', encoding="utf-8")

        store = RollbackStore(root_dir=self.root)
        run_id = store.begin_run("track", str(self.root / "master.wav"), str(renders), output)
        otio_file.write_text('{"OTIO_SCHEMA": "Timeline.1", "marker": "new"}\n', encoding="utf-8")
        store.finish_run(run_id, "completed", marker_count=1)

        store.restore_run(run_id)
        self.assertIn('"old"', otio_file.read_text(encoding="utf-8"))

        # Legacy XML-only output (no .otio) still verifies cleanly.
        otio_file.unlink()
        (output / "track_hooktimestamp.txt").write_text("0.000\n10.000\n10.000\n", encoding="utf-8")
        (output / "track_thebeats.txt").write_text("0.500\n", encoding="utf-8")
        (output / f"track{MASTER_AUDIO_SUFFIX}").write_bytes(b"wav-bytes")
        (output / "track_davinci_timeline.xml").write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<xmeml version="5"><sequence id="s1"><duration>240</duration>'
            "<rate><timebase>24</timebase><ntsc>FALSE</ntsc></rate>"
            '<media><video><track><clipitem id="v1"><name>shot1.mp4</name>'
            "<start>0</start><end>240</end>"
            '<file id="f1"><media><video><samplecharacteristics>'
            "<width>1920</width><height>1080</height>"
            "<rate><timebase>24</timebase></rate></samplecharacteristics></video></media></file>"
            "<link><linkclipref>v1</linkclipref><mediatype>video</mediatype></link>"
            "</clipitem></track></video>"
            '<audio><track><clipitem id="a1"><name>track_master_trimmed.wav</name>'
            "<duration>240</duration></clipitem></track></audio></media>"
            "</sequence></xmeml>",
            encoding="utf-8",
        )
        self.assertTrue(verify_pipeline_outputs("track", str(renders), 10.0, output))


if __name__ == "__main__":
    unittest.main()
