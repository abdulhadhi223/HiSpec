# Build and run NMDB QA on Windows

QA runs the seeder by double-clicking `NMDB-QA.exe`. The EXE includes Python, the application dependencies, the XML schemas, and a starter configuration. Edit `defaults.json` beside the EXE to change counts between runs.

## Developer build

From the repository root, use the Windows virtual environment that already runs the NMDB application. Install the build dependencies once. Run the second command for each new build.

```powershell
python -m pip install -r .\nmdb_seed\requirements-seeding.txt "PyInstaller>=6,<7"
python .\nmdb_seed\build.py
```

The build takes its starter settings from `nmdb_seed\defaults.json`. It opens both entry schemas and their dependencies using the new EXE. After `Schema check passed (2 entry files).`, the build publishes `dist\NMDB-QA.exe`. Distribute that EXE as the release artifact. Keep `dist/` and `.env.local` out of Git.

If the application reads `config.json` or `app/config.json` at runtime, the builder accepts the corresponding distributable `.example` template. Keep deployment credentials in the environment file.

For a local run, **keep your existing `.env.local` at the repository root** and double-click `dist\NMDB-QA.exe`. If an older `dist\.env.local` still exists, it takes priority. The run report shows the selected path on the `Environment file:` line.

## QA setup and first run

1. Place `NMDB-QA.exe` in a writable folder on the QA machine. Put the staging `.env.local` beside it once. Keep this file when replacing the EXE.
2. Check the settings below. The database and API URLs must refer to the same staging deployment. For staging, omit `TESTING=1`.
3. To control the **first run's counts**, place an edited copy of `defaults.json` beside the EXE before launching. Otherwise, the first double-click creates that file from the embedded defaults and immediately starts seeding.
4. Double-click the EXE. Open the newest `seed-reports\run-*.log` beside it to see the dataset name, completed features, or the first failure.

| Setting in `.env.local` | Value for staging |
| --- | --- |
| `DATABASE_URL` | PostgreSQL connection URL for the target NMDB database |
| `NMDB_API_BASE_URL` | Base URL of the NMDB API connected to that database |
| `NMDB_QA_USERNAME` | QA username used for API requests |
| `NMDB_SEED_ACTOR_ID` | Existing QA actor ID for features that require a creator |

## Change counts or run one feature

Edit the existing count in `defaults.json`, for example `features.sensor_catalog.options.count`. Save and double-click again to create a new dataset with a four-digit suffix. Each run reads the current file. Replacing the EXE preserves QA's edited JSON.

Run these commands in PowerShell from the folder containing the EXE.

```powershell
# Run one configured feature and its prerequisites.
.\NMDB-QA.exe --feature sensor_catalog

# Check the configured schemas without connecting to staging or ingesting data.
.\NMDB-QA.exe --check-schemas
```

Commands with arguments print to the terminal. To select another environment file, pass `--env-file "C:\QA\staging\.env.local"`. An explicit path takes priority, followed by the file beside the EXE, then the repository-root file when running from the checkout's `dist` folder.

If several QA folders or machines seed the same database concurrently, set `NMDB_SEED_RUNS_DIR` in each `.env.local` to the same writable, persistent directory. This lets the launchers reserve dataset suffixes in one place.
