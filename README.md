# Intelligent Daily Productivity Agent (Phase 3)

A single-user, local-first daily task planner and deterministic schedule builder powered by Python, LangChain, ChatGroq, Pydantic v2, SQLite, and Streamlit (plus CLI).

## Key Capabilities (Phase 3)

- **Task & Exact Preference Persistence:** Collects tasks with strict minute durations (`1–1440`) and optional exact preferred start times (`tasks.preferred_start_time`), keeping task names clean and separate from times.
- **Session Working Memory:** Tracks incomplete tasks, ambiguous/vague time expressions (`at night`, bare `6`), and partial available windows across multi-turn conversations, committing ready items atomically without re-adding committed tasks.
- **Deterministic Same-Day Scheduling:** Pure Python `SchedulingEngine` reserves fixed preferences first, checks overlaps/bounds with actionable conflict messages, uses first-fit plus bounded memoized gap packing, and verifies final schedule invariants.
- **Trusted Approval & Structural Locking:** Draft schedules are confirmed only via the Streamlit **Confirm Schedule** button or CLI `confirm` command with expected reviewed ID and date checks. Confirmed schedules lock structural changes at both service and SQLite trigger levels while preserving a future Phase 5 status/feedback-only update path.
- **SQLite Persistence & Safe Migrations:** WAL-mode local SQLite with `BEGIN IMMEDIATE` write transactions, `PRAGMA user_version` migrations (`v0 -> v1`), `planning_days`, and `operation_receipts` for idempotent retries.

## Setup

1. Create/activate a Python 3.10+ virtual environment and install dependencies:
   ```powershell
   python -m pip install -r requirements.txt -r requirements-dev.txt
   ```
2. Copy `.env.example` to `.env` and configure your Groq API key:
   ```powershell
   Copy-Item .env.example .env
   ```
   Environment variables:
   - `GROQ_API_KEY`: required when invoking the live Groq model
   - `GROQ_MODEL`: defaults to `openai/gpt-oss-120b`
   - `APP_TIMEZONE`: IANA timezone, defaults to `Asia/Kolkata`
   - `DATABASE_PATH`: optional SQLite path override (defaults to `data/productivity.db`)

## Running Locally

- **Streamlit UI (recommended on a disposable DB first during review):**
  ```powershell
  $env:DATABASE_PATH="data/review_test.db"
  python -m streamlit run app.py
  ```
- **CLI:**
  ```powershell
  python main.py
  ```
  CLI commands: `tasks`, `schedule`, `confirm [id]`, `new`, `retry`, `exit`.

## Database Backup & Migration Procedure

Before running the v1 migration on an existing `data/productivity.db` file, create a consistent SQLite backup using Python's SQLite Backup API (safe with WAL mode; do **not** copy live WAL files with `cp`):

```powershell
python -c "from database.connection import backup_database; backup_database('data/productivity.db', 'backups/productivity_pre_v1.db')"
```

When the app starts (`initialize_database()`), `database/migrations.py` validates existing rows before altering tables, adds `preferred_start_time` and `legacy_unverified`, creates `planning_days` and `operation_receipts`, backfills day windows from existing schedules, flags any pre-existing v0 drafts as `legacy_unverified=1` (requiring regeneration before confirmation), and leaves existing confirmed/ended JSON snapshots untouched. To roll back, stop the app and restore the backup file via `backup_database('backups/productivity_pre_v1.db', 'data/productivity.db')` (removing stale `-wal`/`-shm` sidecars first if present while stopped).

## Testing & Evaluations

- **Offline test suite (no API key, network, or real DB required):**
  ```powershell
  python -m pytest --collect-only -q
  python -m pytest -q -m "not live"
  ```
- **Compile check:**
  ```powershell
  python -m compileall -q agent.py app.py main.py config.py prompts.py core database models repositories services tools utils evals
  ```
- **Offline behavioral contract check (24 scenarios):**
  ```powershell
  python -m evals.run_phase3
  ```
- **Opt-in live Groq evaluation (uses temporary DBs only):**
  ```powershell
  $env:LIVE_EVALS="1"
  python -m evals.run_phase3 --live
  ```

## Known Limitations & Phase 4 Boundary

- **Single-user local assumption:** Streamlit has no built-in user authentication or encryption at rest; do not expose directly to untrusted public networks.
- **No Phase 4–6 features implemented:** Automated reminders (10 minutes before tasks), APScheduler jobs, Gmail OAuth/email delivery, task completion feedback workflows, and daily report generation are deferred to Phases 4–6. `ScheduleService.get_confirmed_schedule_for_phase4()` exposes the confirmed schedule read boundary with UTC conversions for Phase 4.
