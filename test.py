"""Build the Windows QA distribution from the NMDB application checkout."""

import os
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_NAME = "NMDB-QA"


def build(root: Path) -> Path:
    for name in (
        "qa_seed_entry.py", "run_nmdb_seed.bat", ".env.local.example",
        "README-windows-build.md", "nmdb_seed/defaults.json",
        "nmdb_seed/seed_environment.py", "app/core/database.py",
        "app/schemas/xsd/tech.xsd", "app/schemas/xsd/tact.xsd",
    ):
        if not (root / name).is_file():
            raise FileNotFoundError(f"Missing build input: {root / name}")

    dist = root / "dist"
    dist.mkdir(exist_ok=True)
    release = Path(tempfile.mkdtemp(prefix="qa-build-", dir=dist))

    subprocess.run(
        [
            sys.executable, "-m", "PyInstaller", "--onedir",
            "--contents-directory", ".", "--console", "--name", APP_NAME,
            "--paths", str(root), "--distpath", str(release),
            "--workpath", str(release / "work"), "--specpath", str(release / "spec"),
            "--hidden-import", "nmdb_seed.nmdb_bindings",
            "--collect-submodules", "app.models",
            "--collect-submodules", "sqlalchemy.dialects.postgresql",
            "--hidden-import", "psycopg2", "--copy-metadata", "polyfactory",
            "--add-data", f"{root / 'nmdb_seed/defaults.json'}:nmdb_seed",
            "--add-data", f"{root / 'app/schemas/xsd'}:app/schemas/xsd",
            str(root / "qa_seed_entry.py"),
        ],
        cwd=root, check=True,
    )

    package = release / APP_NAME
    for source, target in (
        ("run_nmdb_seed.bat", "run_nmdb_seed.bat"),
        ("README-windows-build.md", "README.md"),
        (".env.local.example", ".env.local"),
    ):
        shutil.copy2(root / source, package / target)

    for target in ("config.json", "app/config.json"):
        template = root / (target + ".example")
        if template.is_file():
            (package / target).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(template, package / target)

    subprocess.run([str(package / f"{APP_NAME}.exe"), "--help"], cwd=package, check=True)
    return Path(shutil.make_archive(str(release / APP_NAME), "zip", release, APP_NAME))


if __name__ == "__main__":
    if os.name != "nt":
        sys.exit("Run this build on Windows using the NMDB application virtual environment.")
    try:
        if version("PyInstaller").split(".")[0] != "6":
            sys.exit("Install PyInstaller 6 in the NMDB application virtual environment.")
        print(f"Give QA this ZIP: {build(ROOT)}")
    except PackageNotFoundError:
        sys.exit('Install the build dependency: python -m pip install "PyInstaller>=6,<7"')
    except (OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Build failed: {exc}")
