"""
Hook Management System (HMS) - Executable Compiler
Version: 3.19 | 337 West Productions
"""
import argparse
import subprocess
import sys
from pathlib import Path


def build() -> None:
    """Compile the HMS PyInstaller --onedir Windows executable."""
    print("[BUILD] Compiling HMS Master GUI v3.19...")
    spec_file = Path("hms_master_gui.spec")

    if not spec_file.exists():
        print(f"[ERROR] Specification file not found: {spec_file.resolve()}")
        sys.exit(1)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--clean",
        "--noconfirm",
        str(spec_file),
    ]

    try:
        subprocess.run(cmd, check=True)
        print("[SUCCESS] Build succeeded. Output binary: dist/hms_master_gui/hms_master_gui.exe")
    except subprocess.CalledProcessError as e:
        print(f"[ERROR] PyInstaller failed with exit code {e.returncode}")
        sys.exit(e.returncode)


def run_selftest() -> bool:
    """Verify build specification and required UI/icon assets exist."""
    root = Path(__file__).resolve().parent
    required = [
        root / "hms_master_gui.spec",
        root / "hms_web_ui.html",
        root / "337west_icon.ico",
    ]
    missing = [str(p.name) for p in required if not p.is_file() or p.stat().st_size <= 0]
    if missing:
        print(f"[SELFTEST] build_exe: FAIL (missing assets: {', '.join(missing)})")
        return False
    print("[SELFTEST] build_exe: PASS")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="HMS executable compiler")
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="Run localized module self-tests",
    )
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if run_selftest() else 1)
    build()