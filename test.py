@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 2
call :build
set "build_exit=%ERRORLEVEL%"
popd
exit /b %build_exit%

:build

set "py=python.exe"
if defined VIRTUAL_ENV set "py=%VIRTUAL_ENV%\Scripts\python.exe"
if exist "venv\Scripts\python.exe" set "py=venv\Scripts\python.exe"
if exist ".venv\Scripts\python.exe" set "py=.venv\Scripts\python.exe"

for %%F in (app\core\database.py nmdb_seed\defaults.json nmdb_seed\seed_environment.py app\schemas\xsd\tech.xsd app\schemas\xsd\tact.xsd .env.local.example run_nmdb_seed.bat qa_seed_entry.py) do (
    if not exist "%%F" (
        echo Missing build input: %%F 1>&2
        exit /b 2
    )
)
"%py%" -c "import PyInstaller; assert PyInstaller.__version__.split('.')[0] == '6'" || goto needs_builder

if not exist "dist\" mkdir "dist"
:reserve
set "out=dist\qa-build-%RANDOM%-%RANDOM%"
mkdir "%out%" 2>nul
if errorlevel 1 (
    if exist "%out%\" goto reserve
    exit /b 2
)
"%py%" -m PyInstaller --onedir --contents-directory . --console ^
    --name NMDB-QA --paths "%CD%" --distpath "%out%" ^
    --workpath "%out%\work" --specpath "%out%\spec" ^
    --hidden-import nmdb_seed.nmdb_bindings --collect-submodules app.models ^
    --collect-submodules sqlalchemy.dialects.postgresql --hidden-import psycopg2 ^
    --copy-metadata polyfactory ^
    --add-data "%CD%\nmdb_seed\defaults.json:nmdb_seed" ^
    --add-data "%CD%\app\schemas\xsd:app/schemas/xsd" ^
    "%CD%\qa_seed_entry.py" || exit /b 1

set "pkg=%out%\NMDB-QA"
if exist "app\config.json.example" (
    copy /y "app\config.json.example" "%pkg%\app\config.json" >nul || exit /b 1
)
if exist "config.json.example" (
    copy /y "config.json.example" "%pkg%\config.json" >nul || exit /b 1
)
copy /y "README-windows-build.md" "%pkg%\README.md" >nul || exit /b 1
copy /y "run_nmdb_seed.bat" "%pkg%\" >nul || exit /b 1
copy /y ".env.local.example" "%pkg%\.env.local" >nul || exit /b 1

pushd "%pkg%" || exit /b 1
".\NMDB-QA.exe" --help >nul
set "rc=%ERRORLEVEL%"
popd
if not "%rc%"=="0" exit /b %rc%

"%py%" -m zipfile -c "%out%\NMDB-QA.zip" "%pkg%" || exit /b 1
echo Give QA this ZIP: "%CD%\%out%\NMDB-QA.zip"
exit /b 0

:needs_builder
echo Install PyInstaller 6 in the NMDB application virtual environment. 1>&2
exit /b 2


"""Windows executable entry point for the QA seeder."""

import multiprocessing

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from nmdb_seed.__main__ import main

    raise SystemExit(main())



    @echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 2

if not exist "seed-reports\" mkdir "seed-reports" 2>nul
if not exist "seed-reports\" goto log_error

:reserve_log
set "log_dir=seed-reports\run-%RANDOM%-%RANDOM%"
mkdir "%log_dir%" 2>nul
if errorlevel 1 (
    if exist "%log_dir%\" goto reserve_log
    goto log_error
)

set "log_file=%log_dir%\result.log"
echo Running NMDB QA seeder. Report: "%CD%\%log_file%"

set "seed_python=python.exe"
if defined VIRTUAL_ENV if exist "%VIRTUAL_ENV%\Scripts\python.exe" set "seed_python=%VIRTUAL_ENV%\Scripts\python.exe"
if exist "venv\Scripts\python.exe" set "seed_python=venv\Scripts\python.exe"
if exist ".venv\Scripts\python.exe" set "seed_python=.venv\Scripts\python.exe"

set "module_args=-u -m nmdb_seed"
if exist ".\NMDB-QA.exe" (
    set "seed_python=.\NMDB-QA.exe"
    set "module_args="
)

"%seed_python%" %module_args% --env-file ".env.local" %* > "%log_file%" 2>&1
set "seed_exit=%ERRORLEVEL%"
type "%log_file%"
echo Report: "%CD%\%log_file%"
popd
exit /b %seed_exit%

:log_error
echo Could not create a report in "%CD%\seed-reports". 1>&2
popd
exit /b 2


# Copy to .env.local at the root of the NMDB application checkout.
# Fill these values with the staging settings used by your QA team.
# Example URL format: postgresql://qa_user:URL_ENCODED_PASSWORD@staging-db.example.invalid:5432/nmdb
DATABASE_URL=

# Example API URL: https://nmdb-staging.example.invalid
NMDB_API_BASE_URL=

# Value sent in the x-username header.
NMDB_QA_USERNAME=

# UUID of the existing QA user in the staging application.
NMDB_SEED_ACTOR_ID=

# Optional for concurrent runs from multiple checkouts sharing a database.
# Use the same persistent directory on every workstation in that case.
# NMDB_SEED_RUNS_DIR=//server/share/nmdb-seed-runs


# Build and run NMDB QA on Windows

## Developer

Use the full NMDB Windows checkout and the same virtual environment that runs the seeder. Keep the tested configuration at `nmdb_seed/defaults.json`. The build copies its actual counts and upload settings. If your application opens `config.json` or `app/config.json` at runtime, provide a reviewed, distributable sibling named `config.json.example`; the build copies it to its runtime name. Review defaults, schema data and templates for site-specific credentials before distributing them.

From the repository root, run once (use `.venv` in place of `venv` if applicable):

```bat
venv\Scripts\python.exe -m pip install -r nmdb_seed\requirements-seeding.txt "PyInstaller>=6,<7"
```

Run `build_nmdb_seed.bat`. It creates a fresh `dist\qa-build-…\NMDB-QA.zip` and prints the path after the executable passes its startup check. Distribute that ZIP to QA. The build must run on Windows with the application's dependencies, PostgreSQL driver, Python modules and schema files installed. Any additional runtime resource required only by your release must also be supplied.

## QA tester

Extract the entire ZIP to a writable folder. Enter the staging database URL, API URL, QA username and actor UUID in the supplied blank `.env.local`. Point the API and database at the same staging deployment and omit `TESTING=1`. Change counts in `nmdb_seed\defaults.json` when needed.

Double-click `run_nmdb_seed.bat` to run all configured features. To run one feature and its prerequisites from the extracted folder, use `.\run_nmdb_seed.bat --feature sensor_catalog`. View the result in `seed-reports\run-*\result.log`. The ZIP includes the Python runtime. For concurrent runs from separate extracted folders, set `NMDB_SEED_RUNS_DIR` to the same persistent reservation directory.

"""Run the packaged QA configuration with python -m nmdb_seed."""

import argparse
import hashlib
import importlib
import json
import os
import secrets
import sys
from pathlib import Path

from .runner import FEATURES, SeedError, run
from .seed_environment import load_seed_environment, verify_database_target


DEFAULTS = Path(__file__).with_name("defaults.json")
LOCAL_ENV = DEFAULTS.resolve().parent.parent / ".env.local"
DEFAULT_BINDINGS = "nmdb_seed.nmdb_bindings"


def next_dataset(name, directory):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("A nonempty dataset name is required")
    series = directory / hashlib.sha256(name.encode()).hexdigest()
    series.mkdir(parents=True, exist_ok=True)
    start = secrets.randbelow(10_000)
    for offset in range(10_000):
        suffix = f"{(start + offset) % 10_000:04d}"
        try:
            (series / suffix).mkdir()
        except FileExistsError:
            continue
        return f"{name}-{suffix}"
    raise ValueError(f"All 10,000 suffixes are reserved for {name!r}. Choose a new base name.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed a configured sample dataset")
    parser.add_argument("--config", type=Path, default=DEFAULTS,
                        help="Seed configuration (default: nmdb_seed/defaults.json)")
    parser.add_argument("--bindings", default=DEFAULT_BINDINGS,
                        help="Python module exporting HANDLERS and SESSIONS (default: nmdb_seed.nmdb_bindings)")
    parser.add_argument("--env-file", type=Path,
                        help="Load this dotenv file. By default, load the repository .env.local if present.")
    parser.add_argument("--feature", choices=sorted(FEATURES), action="append",
                        help="Select a feature and its prerequisites. Repeat to select several.")
    args = parser.parse_args()
    try:
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        local_env = args.env_file if args.env_file is not None else LOCAL_ENV
        expected_database = None
        if args.env_file is not None or local_env.exists():
            expected_database = load_seed_environment(local_env, config, staging=args.bindings == DEFAULT_BINDINGS)
        bindings = importlib.import_module(args.bindings)
        if expected_database is not None:
            verify_database_target(bindings.SESSIONS["nmdb"], expected_database)
        directory = Path(os.environ.get("NMDB_SEED_RUNS_DIR", ".nmdb-seed-runs"))
        config["dataset"] = next_dataset(config.get("dataset"), directory)
        print("Dataset:", config.get("dataset"), file=sys.stderr)
        report = run(config, bindings.HANDLERS, bindings.SESSIONS, args.feature)
    except SeedError as exc:
        print(json.dumps(exc.report, indent=2), file=sys.stderr)
        return 1
    except (AttributeError, ImportError, OSError, ValueError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())



"""Load the tester's configuration before the application constructs its engine."""

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.engine import URL


def load_seed_environment(path: Path, config: dict, *, staging: bool) -> "URL | None":
    from dotenv import dotenv_values

    with path.open(encoding="utf-8-sig") as stream:
        values = dotenv_values(stream=stream, interpolate=False)
    os.environ.update({key: value for key, value in values.items() if value is not None})
    if not staging:
        return None

    database_url = values.get("DATABASE_URL")
    if not database_url or not database_url.strip():
        raise ValueError(f"Set DATABASE_URL in {path} to the staging NMDB connection URL.")

    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    try:
        expected = make_url(database_url)
    except (ArgumentError, ValueError):
        raise ValueError(f"DATABASE_URL is invalid. Check the SQLAlchemy connection URL in {path}.") from None

    if os.environ.get("TESTING", "").strip().lower() not in {"", "0", "false", "no", "off"}:
        raise ValueError("Test mode is active. Remove TESTING=1 from the staging environment.")

    features = config.get("features", {})
    if "nrd" in features or "update_nominations" in features:
        if not (values.get("NMDB_API_BASE_URL") or "").strip():
            raise ValueError(f"Set NMDB_API_BASE_URL in {path} to the API using this staging database.")

    # Older configs sometimes pin the upload to a developer's local API.
    upload = features.get("nrd", {}).get("options", {}).get("upload")
    if isinstance(upload, dict):
        if values.get("NMDB_API_BASE_URL"):
            upload["base_url"] = values["NMDB_API_BASE_URL"]
        if values.get("NMDB_QA_USERNAME") is not None:
            upload["username"] = values["NMDB_QA_USERNAME"]
    return expected


def verify_database_target(session_factory, expected: "URL") -> None:
    with session_factory() as session:
        actual = session.get_bind().engine.url

    # Normalize the driver and default PostgreSQL port. Include query routing
    # parameters for installations that select the host or database via libpq.
    def target(url):
        routing_keys = ("host", "hostaddr", "port", "dbname", "service")
        return (
            url.get_backend_name(), (url.host or "").lower(), url.port or 5432, url.database,
            tuple(url.query.get(key) for key in routing_keys),
        )

    if target(actual) != target(expected):
        raise ValueError("The application's NMDB session points to a different database than DATABASE_URL. "
                         "Check TESTING and the application's database settings before retrying.")
    print("NMDB database target verified against DATABASE_URL.", file=sys.stderr)
    
