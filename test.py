"""Build the Windows QA distribution from the NMDB application checkout."""

import os
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
APP_NAME = "NMDB-QA"


def build(script_dir: Path) -> Path:
    script_dir = script_dir.resolve()
    root = script_dir.parent if script_dir.name.casefold() == "nmdb_seed" else script_dir
    seed = root / "nmdb_seed"
    schemas = root / "app" / "schemas" / "xsd"
    entry = script_dir / "qa_seed_entry.py"
    defaults = seed / "defaults.json"

    inputs = (
        entry,
        defaults,
        seed / "__main__.py",
        seed / "seed_environment.py",
        seed / "nmdb_bindings.py",
        root / "app/core/database.py",
        schemas / "tech.xsd",
        schemas / "tact.xsd",
    )
    missing = [str(path) for path in inputs if not path.is_file()]
    if missing:
        raise FileNotFoundError("Missing build inputs:\n  " + "\n  ".join(missing))

    dist = root / "dist"
    dist.mkdir(exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="qa-build-", dir=dist) as tmp:
        work = Path(tmp)
        data = [(defaults, "nmdb_seed"), (schemas, "app/schemas/xsd")]

        # Include distributable application config templates when present.
        for relative in (Path("config.json"), Path("app/config.json")):
            template = root / (str(relative) + ".example")
            if template.is_file():
                staged = work / "resources" / relative
                staged.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(template, staged)
                data.append((staged, relative.parent.as_posix()))

        data_args = []
        for source, destination in data:
            data_args.extend(["--add-data", f"{source}:{destination}"])

        subprocess.run(
            [
                sys.executable, "-m", "PyInstaller",
                "--onefile",
                "--console",
                "--name", APP_NAME,
                "--paths", str(root),
                "--distpath", str(work / "out"),
                "--workpath", str(work / "work"),
                "--specpath", str(work / "spec"),
                "--hidden-import", "nmdb_seed.nmdb_bindings",
                "--collect-submodules", "app.models",
                "--collect-submodules", "sqlalchemy.dialects.postgresql",
                "--hidden-import", "psycopg2",
                "--copy-metadata", "polyfactory",
                *data_args,
                str(entry),
            ],
            cwd=root,
            check=True,
        )

        exe = work / "out" / f"{APP_NAME}.exe"
        subprocess.run([str(exe), "--help"], cwd=work, check=True)
        return exe.replace(dist / exe.name)


if __name__ == "__main__":
    if os.name != "nt":
        sys.exit("Run this build on Windows using the NMDB application virtual environment.")

    try:
        if version("PyInstaller").split(".")[0] != "6":
            sys.exit("Install PyInstaller 6 in the NMDB application virtual environment.")
        print(f"Give QA this executable: {build(SCRIPT_DIR)}")
    except PackageNotFoundError:
        sys.exit('Install the build dependency: python -m pip install "PyInstaller>=6,<7"')
    except (OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Build failed: {exc}")


"""Windows entry point. Keep a report for double-click runs."""

import multiprocessing
import sys
import traceback
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import NamedTemporaryFile


def start() -> int:
    from nmdb_seed.__main__ import main

    if not getattr(sys, "frozen", False) or len(sys.argv) > 1:
        return main()

    reports = Path(sys.executable).resolve().parent / "seed-reports"
    reports.mkdir(exist_ok=True)

    with NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="run-",
        suffix=".log",
        dir=reports,
        delete=False,
    ) as log:
        print(f"Running NMDB QA. Report: {log.name}", file=sys.stderr)

        with redirect_stdout(log), redirect_stderr(log):
            try:
                code = main()
            except Exception:
                traceback.print_exc()
                code = 1

    with open(log.name, encoding="utf-8") as report:
        for line in report:
            print(line, end="")

    return code


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(start())




def install_if_missing(source: Path, target: Path) -> None:
    if target.exists():
        return

    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temporary = Path(stream.name)

    try:
        shutil.copyfile(source, temporary)
        try:
            if os.name == "nt":
                temporary.rename(target)
            else:
                os.link(temporary, target)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)


def use_bundled_schemas(config: dict, bundle: Path) -> None:
    schema_dir = Path("app/schemas/xsd")
    options = config.get("features", {}).get("nrd", {}).get("options", {})

    for kind in ("technical", "tactical"):
        settings = options.get(kind, {})
        if settings.get("xsd"):
            path = Path(settings["xsd"])
            if path.is_relative_to(schema_dir) and not path.is_file():
                settings["xsd"] = str(bundle / path)





    args = parser.parse_args()
    try:
        config_path = args.config.resolve() if args.config is not None else DEFAULTS
        local_env = args.env_file.resolve() if args.env_file is not None else LOCAL_ENV
        frozen = getattr(sys, "frozen", False)

        if frozen:
            home = Path(sys.executable).resolve().parent
            bundle = DEFAULTS.parent.parent
            os.chdir(home)

            if args.config is None:
                config_path = home / "defaults.json"
                install_if_missing(DEFAULTS, config_path)

            for relative in ("config.json", "app/config.json"):
                if (bundle / relative).is_file():
                    install_if_missing(bundle / relative, home / relative)

            if args.env_file is None:
                local_env = home / ".env.local"

            if not local_env.is_file():
                raise ValueError(
                    f"Place the staging environment file at {local_env} and run again."
                )

        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
        if frozen:
            use_bundled_schemas(config, DEFAULTS.parent.parent)

        # Continue with the existing expected_database = None line here.


