"""Persistent run manifests and rename-map tracking for HMS."""

import json
import logging
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


def write_text_atomic(
    path: str | Path,
    content: str,
    encoding: str = "utf-8",
    allow_empty: bool = False,
) -> Path:
    """Atomically write text to a sibling temp file, fsync, verify size, and replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding=encoding, dir=target.parent, delete=False, suffix=".tmp"
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if not allow_empty and temp_path.stat().st_size <= 0:
            raise OSError(f"Atomic write produced a 0-byte file: {target}")
        os.replace(temp_path, target)
    except Exception:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise
    return target


class ManifestStore:
    """Read and write validated run history under the rollback directory."""

    def __init__(self, root_dir: Path | None = None):
        self.root_dir = (root_dir or Path.cwd()).resolve()
        self.rollback_root = self.root_dir / "rollback"
        self.index_path = self.rollback_root / "manifest_index.json"

    def ensure_root(self) -> None:
        self.rollback_root.mkdir(parents=True, exist_ok=True)

    def _load_index(self) -> dict:
        if not self.index_path.exists():
            return {"schema_version": 1, "runs": []}
        index = json.loads(self.index_path.read_text(encoding="utf-8"))
        if index.get("schema_version") != 1 or not isinstance(index.get("runs"), list):
            raise ValueError(f"Unsupported or invalid run index: {self.index_path}")
        return index

    def _write_json(self, path: Path, data: dict | list) -> None:
        self.write_json_atomic(path, data)

    @staticmethod
    def write_json_atomic(path: Path, data: dict | list) -> None:
        """Atomically write formatted JSON with fsync and zero-byte verification."""
        serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        write_text_atomic(path, serialized, encoding="utf-8", allow_empty=False)

    def _manifest_path(self, run_id: str) -> Path:
        if (
            Path(run_id).name != run_id
            or not run_id.startswith("run_")
            or not run_id[4:].isdigit()
        ):
            raise ValueError(f"Invalid run ID: {run_id!r}")
        return self.rollback_root / run_id / "manifest.json"

    def reserve_run_dir(self) -> tuple[str, Path]:
        self.ensure_root()
        index = self._load_index()
        run_numbers = [
            int(run_id[4:])
            for run_id in index["runs"]
            if isinstance(run_id, str)
            and run_id.startswith("run_")
            and run_id[4:].isdigit()
        ]
        run_numbers.extend(
            int(path.name[4:])
            for path in self.rollback_root.glob("run_*")
            if path.is_dir() and path.name[4:].isdigit()
        )
        run_id = f"run_{max(run_numbers, default=0) + 1:03d}"
        run_dir = self.rollback_root / run_id
        run_dir.mkdir()
        return run_id, run_dir

    def create_run(self, run_id: str, manifest: dict) -> None:
        manifest_path = self._manifest_path(run_id)
        if not manifest_path.parent.is_dir():
            raise FileNotFoundError(f"Run directory not found: {manifest_path.parent}")
        index = self._load_index()
        if run_id in index["runs"]:
            raise ValueError(f"Run already exists in history: {run_id}")
        manifest["run_id"] = run_id
        self._write_json(manifest_path, manifest)
        self._write_json(manifest_path.parent / "rename_map.json", [])
        index["runs"].append(run_id)
        self._write_json(self.index_path, index)

    def discard_run(self, run_id: str) -> None:
        run_dir = self._manifest_path(run_id).parent
        index = self._load_index()
        if run_id in index["runs"]:
            index["runs"].remove(run_id)
            self._write_json(self.index_path, index)
        if run_dir.exists():
            shutil.rmtree(run_dir)

    def list_runs(self) -> list[dict]:
        index = self._load_index()
        manifests = []
        for run_id in index["runs"]:
            path = self._manifest_path(run_id)
            if not path.is_file():
                raise RuntimeError(f"Run index references missing manifest: {path}")
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if manifest.get("run_id") != run_id:
                raise ValueError(f"Run ID mismatch in manifest: {path}")
            manifests.append(manifest)
        return manifests

    def _read_manifest(self, run_id: str) -> dict:
        path = self._manifest_path(run_id)
        if not path.is_file():
            raise FileNotFoundError(f"Run manifest not found: {path}")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if manifest.get("run_id") != run_id:
            raise ValueError(f"Run ID mismatch in manifest: {path}")
        return manifest

    def _save_manifest(self, manifest: dict) -> None:
        self._write_json(self._manifest_path(manifest["run_id"]), manifest)

    def set_rename_map(
        self, run_id: str, rename_map: list[dict], state: str = "planned"
    ) -> None:
        if state not in ("planned", "completed", "restored"):
            raise ValueError(f"Invalid rename state: {state}")
        manifest = self._read_manifest(run_id)
        normalized = []
        original_names = set()
        new_names = set()
        for item in rename_map:
            original = item.get("original")
            new = item.get("new")
            if (
                not isinstance(original, str)
                or not isinstance(new, str)
                or not original
                or not new
                or Path(original).name != original
                or Path(new).name != new
                or any(char in original + new for char in ("/", "\\"))
            ):
                raise ValueError("Rename map entries must contain safe file basenames.")
            if original.casefold() in original_names or new.casefold() in new_names:
                raise ValueError(
                    "Rename map entries must have unique original and target filenames."
                )
            original_names.add(original.casefold())
            new_names.add(new.casefold())
            normalized.append({"original": original, "new": new})
        manifest["rename_map"] = normalized
        manifest["rename_state"] = state
        manifest["renamed_clips"] = sum(
            item["original"] != item["new"] for item in normalized
        )
        self._write_json(
            self._manifest_path(run_id).parent / "rename_map.json",
            normalized,
        )
        self._save_manifest(manifest)

    def finish_run(
        self,
        run_id: str,
        status: str,
        marker_count: int = 0,
        error: str | None = None,
    ) -> None:
        if status not in ("completed", "failed"):
            raise ValueError(f"Invalid final run status: {status}")
        manifest = self._read_manifest(run_id)
        manifest["status"] = status
        manifest["marker_count"] = int(marker_count)
        manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
        if error:
            manifest["error"] = error
        self._save_manifest(manifest)


def default_preferences_path() -> Path:
    """Return the per-user studio preferences file path under LOCALAPPDATA."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "Hook Management System" / "settings.json"


class StudioPreferencesStore:
    """Atomically persist and restore non-sensitive HMS studio preferences."""

    SCHEMA_VERSION = 1
    MIN_WINDOW_WIDTH = 840
    MIN_WINDOW_HEIGHT = 580
    MAX_WINDOW_WIDTH = 3840
    MAX_WINDOW_HEIGHT = 2160
    DEFAULT_WINDOW_WIDTH = 1160
    DEFAULT_WINDOW_HEIGHT = 760

    def __init__(self, settings_path: str | Path | None = None) -> None:
        self.settings_path = (
            Path(settings_path).expanduser().resolve()
            if settings_path is not None
            else default_preferences_path()
        )

    @classmethod
    def defaults(cls) -> dict:
        """Return a fresh copy of factory-default studio preferences."""
        return {
            "schema_version": cls.SCHEMA_VERSION,
            "renders_dir": "",
            "output_dir": "",
            "duration": "40.0",
            "exclude_patterns": "",
            "window_width": cls.DEFAULT_WINDOW_WIDTH,
            "window_height": cls.DEFAULT_WINDOW_HEIGHT,
        }

    @classmethod
    def _sanitize(cls, raw: dict | None, verify_existing_renders: bool = True) -> dict:
        data = cls.defaults()
        if not isinstance(raw, dict):
            return data

        renders_raw = str(raw.get("renders_dir") or "").strip()
        if renders_raw:
            try:
                renders_path = Path(renders_raw).expanduser()
                if not verify_existing_renders or renders_path.is_dir():
                    data["renders_dir"] = str(renders_path.resolve())
            except OSError:
                data["renders_dir"] = ""

        output_raw = str(raw.get("output_dir") or "").strip()
        if output_raw:
            try:
                data["output_dir"] = str(Path(output_raw).expanduser().resolve())
            except OSError:
                data["output_dir"] = ""

        duration_raw = raw.get("duration")
        if duration_raw is not None and str(duration_raw).strip():
            try:
                parsed_dur = float(str(duration_raw).strip())
                if 0.0 < parsed_dur <= 600.0:
                    data["duration"] = (
                        f"{parsed_dur:.1f}"
                        if parsed_dur == int(parsed_dur)
                        else f"{parsed_dur:.3f}".rstrip("0").rstrip(".")
                    )
            except (TypeError, ValueError):
                pass

        data["exclude_patterns"] = str(raw.get("exclude_patterns") or "").strip()

        for key, lo, hi, fallback in (
            ("window_width", cls.MIN_WINDOW_WIDTH, cls.MAX_WINDOW_WIDTH, cls.DEFAULT_WINDOW_WIDTH),
            ("window_height", cls.MIN_WINDOW_HEIGHT, cls.MAX_WINDOW_HEIGHT, cls.DEFAULT_WINDOW_HEIGHT),
        ):
            try:
                val = int(round(float(raw.get(key, fallback))))
                data[key] = max(lo, min(hi, val))
            except (TypeError, ValueError):
                data[key] = fallback

        return data

    def load(self) -> dict:
        """Load studio preferences from disk, falling back cleanly if missing or corrupt."""
        if not self.settings_path.is_file():
            return self.defaults()
        try:
            raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Ignoring unreadable HMS preferences at %s: %s", self.settings_path, exc)
            return self.defaults()
        return self._sanitize(raw, verify_existing_renders=True)

    def save(self, updates: dict) -> dict:
        """Merge allowed preference keys and write them atomically to settings.json."""
        current = self.load()
        if isinstance(updates, dict):
            allowed = {
                "renders_dir",
                "output_dir",
                "duration",
                "exclude_patterns",
                "window_width",
                "window_height",
            }
            for key in allowed:
                if key in updates and updates[key] is not None:
                    current[key] = updates[key]
        sanitized = self._sanitize(current, verify_existing_renders=False)
        ManifestStore.write_json_atomic(self.settings_path, sanitized)
        return sanitized

    def reset(self) -> dict:
        """Remove persisted studio preferences and return factory defaults."""
        try:
            self.settings_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Unable to delete HMS preferences at %s: %s", self.settings_path, exc)
        return self.defaults()


def run_selftest() -> bool:
    """Run isolated self-tests for atomic writes and ManifestStore operations."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample_txt = root / "nested" / "sample.txt"
            write_text_atomic(sample_txt, "ok\n")
            assert sample_txt.read_text(encoding="utf-8") == "ok\n"

            try:
                write_text_atomic(root / "empty.txt", "")
                raise AssertionError("Expected empty write to fail when allow_empty=False")
            except OSError:
                assert not (root / "empty.txt").exists()

            store = ManifestStore(root_dir=root)
            run_id, _ = store.reserve_run_dir()
            assert run_id == "run_001"
            store.create_run(run_id, {"schema_version": 1, "status": "running", "slug": "demo"})
            store.set_rename_map(
                run_id,
                [{"original": "clip_a.mp4", "new": "shot1.mp4"}],
                state="completed",
            )
            store.finish_run(run_id, "completed", marker_count=12)
            runs = store.list_runs()
            assert len(runs) == 1 and runs[0]["marker_count"] == 12

            for bad_id in ("../run_001", "bad", "run_abc"):
                try:
                    store._manifest_path(bad_id)
                    raise AssertionError(f"Expected invalid run ID {bad_id!r} to raise")
                except ValueError:
                    pass

            store.discard_run(run_id)
            assert store.list_runs() == []

            prefs_path = root / "prefs" / "settings.json"
            renders_dir = root / "renders"
            renders_dir.mkdir()
            prefs = StudioPreferencesStore(settings_path=prefs_path)
            saved = prefs.save(
                {
                    "renders_dir": str(renders_dir),
                    "output_dir": str(root / "custom_out"),
                    "duration": "32.5",
                    "exclude_patterns": "*_draft*",
                    "window_width": 1280,
                    "window_height": 820,
                }
            )
            assert prefs_path.is_file() and prefs_path.stat().st_size > 0
            loaded = prefs.load()
            assert loaded["renders_dir"] == str(renders_dir.resolve())
            assert loaded["duration"] == "32.5"
            assert loaded["exclude_patterns"] == "*_draft*"
            assert loaded["window_width"] == 1280 and saved["window_height"] == 820

            # Corrupt settings file must fall back safely without raising.
            write_text_atomic(prefs_path, "{not-valid-json")
            fallback = prefs.load()
            assert fallback["duration"] == "40.0"

            prefs.reset()
            assert not prefs_path.exists()
        print("[SELFTEST] hms_manifest: PASS")
        return True
    except Exception as exc:
        logger.exception("hms_manifest selftest failed: %s", exc)
        print(f"[SELFTEST] hms_manifest: FAIL ({exc})")
        return False


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="HMS manifest store utilities")
    parser.add_argument(
        "--selftest", action="store_true", help="Run localized module self-tests"
    )
    parsed_args = parser.parse_args()
    if parsed_args.selftest:
        sys.exit(0 if run_selftest() else 1)
