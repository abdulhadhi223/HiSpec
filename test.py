"""Run the packaged QA configuration with python -m nmdb_seed."""

import argparse
import hashlib
import importlib
import json
import os
import secrets
import shutil
import sys
import tempfile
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


def install_if_missing(source: Path, target: Path) -> None:
    """On Windows, rename publishes the complete file only if the target is absent."""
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


def resolve_schemas(config: dict, home: Path, bundle: Path | None) -> list[Path]:
    """Resolve the paths passed to the reader, retaining custom schema locations."""
    features = config.get("features", {})
    if "nrd" not in features:
        return []

    options = features["nrd"].get("options", {})
    resolved = []
    for kind, filename in (("technical", "tech.xsd"), ("tactical", "tact.xsd")):
        entry = options.get(kind, {})
        raw = entry.get("xsd")
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"Set features.nrd.options.{kind}.xsd in the selected config.")

        relative = Path("app", "schemas", "xsd", filename)
        path = (home / raw).resolve()
        if bundle is not None and path == (home / relative).resolve():
            path = bundle / relative

        print(f"{kind} XSD: {path}", file=sys.stderr)
        if not path.is_file():
            raise FileNotFoundError(f"Cannot find {kind} XSD: {path} (configured as {raw!r})")
        entry["xsd"] = str(path)
        resolved.append(path)
    return resolved


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed a configured sample dataset")
    parser.add_argument("--config", type=Path, help="Seed configuration (default: defaults.json)")
    parser.add_argument("--bindings", default=DEFAULT_BINDINGS,
                        help="Python module exporting HANDLERS and SESSIONS (default: nmdb_seed.nmdb_bindings)")
    parser.add_argument("--env-file", type=Path,
                        help="Override the default .env.local. The EXE checks its folder first, then the checkout root when run from dist.")
    parser.add_argument("--feature", choices=sorted(FEATURES), action="append",
                        help="Select a feature and its prerequisites. Repeat to select several.")
    parser.add_argument("--check-schemas", action="store_true",
                        help="Read the configured XSDs and their dependencies, then exit.")
    args = parser.parse_args()
    try:
        config_path = args.config.resolve() if args.config is not None else DEFAULTS
        local_env = args.env_file.resolve() if args.env_file is not None else LOCAL_ENV
        frozen = getattr(sys, "frozen", False)
        home = Path.cwd()
        bundle = None
        if frozen:
            home = Path(sys.executable).resolve().parent
            bundle = Path(sys._MEIPASS)
            os.chdir(home)
            if args.config is None:
                config_path = home / "defaults.json"
                if args.check_schemas and not config_path.exists():
                    config_path = DEFAULTS
                else:
                    install_if_missing(DEFAULTS, config_path)
            if args.env_file is None:
                local_env = home / ".env.local"
                if (
                    not local_env.exists()
                    and home.name.casefold() == "dist"
                    and (home.parent / "nmdb_seed" / "__main__.py").is_file()
                ):
                    local_env = home.parent / ".env.local"

        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
        if frozen or args.check_schemas:
            print(f"Config: {config_path}", file=sys.stderr)
            paths = resolve_schemas(config, home, bundle)
            if args.check_schemas:
                if not paths:
                    raise ValueError("The selected config has no nrd feature to check.")
                from .xsd_fixture_generator.fixture_schema import Schema
                from lxml.etree import LxmlError

                for path in paths:
                    try:
                        Schema(path)
                    except (OSError, ValueError, LxmlError) as exc:
                        raise ValueError(f"Failed to load schema {path}: {exc}") from exc
                print(f"Schema check passed ({len(paths)} entry files).")
                return 0

        if frozen:
            for relative in ("config.json", "app/config.json"):
                if (bundle / relative).is_file():
                    install_if_missing(bundle / relative, home / relative)
            if not local_env.is_file():
                raise ValueError(f"Missing environment file: {local_env}. Set --env-file to its location.")
        expected_database = None
        if args.env_file is not None or local_env.exists():
            print(f"Environment file: {local_env}", file=sys.stderr)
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
