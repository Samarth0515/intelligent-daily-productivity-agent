# Intelligent Daily Productivity Agent (Phase 4)

A single-user, local-first daily task planner, deterministic schedule builder, and autonomous reminder automation engine powered by Python, LangChain, ChatGroq, Pydantic v2, SQLite (WAL), APScheduler 3.x, Gmail API, and Streamlit (plus CLI).

## Key Capabilities

### Phase 3 (Preserved)
- **Task & Exact Preference Persistence:** Collects tasks with strict minute durations (`1–1440`) and optional exact preferred start times (`tasks.preferred_start_time`), keeping task names clean and separate from times.
- **Session Working Memory:** Tracks incomplete tasks, ambiguous/vague time expressions (`at night`, bare `6`), and partial available windows across multi-turn conversations, committing ready items atomically without re-adding committed tasks.
- **Deterministic Same-Day Scheduling:** Pure Python `SchedulingEngine` reserves fixed preferences first, checks overlaps/bounds with actionable conflict messages, uses first-fit plus bounded memoized gap packing, and verifies final schedule invariants.
- **Trusted Approval & Structural Locking:** Draft schedules are confirmed only via the Streamlit **Confirm Schedule** button or CLI `confirm` command with expected reviewed ID and date checks.

### Phase 4 (New — Autonomous Reminder Automation)
- **Durable Enrollment & Snapshots (Schema v2):** Explicit opt-in enrollment (`AUTOMATION_ENABLED=true`) atomically snapshots the confirmed day (`automation_days`, `automation_tasks`) with frozen timezone, UTC task windows, immutable `feature_level=4`, `23:59:00` local cutoff, and idempotent `automation_events` (`REMINDER`, `TASK_START`, `TASK_END`, `FINAL_FEEDBACK_REQUEST`, `DAY_CUTOFF`). Historical or draft days are never auto-enrolled.
- **Standalone APScheduler Worker:** `python -m worker` runs `BlockingScheduler` (`coalesce=True`, `max_instances=1`) independently from Streamlit/CLI with a renewable SQLite singleton lease and monotonic fencing token.
- **10-Minute Reminders, Lifecycle & Final Check-In:**
  - Sends one plain-text reminder 10 minutes before each task (`REMINDER`). The first reminder is introductory only; subsequent reminders display daily progress and request feedback only on earlier tasks that have ended without terminal feedback (adjacent running tasks are labelled in their scheduled window, never falsely overdue).
  - Transitions task statuses (`pending -> in_progress -> awaiting_feedback`) and marks the schedule `ended` at the last actual task end while preserving structural locks.
  - Enqueues one final feedback check-in at the last scheduled task end (before `23:59:00` local cutoff) and freezes the day at cutoff.
- **Durable Outbox & Conservative Gmail Delivery:** Persists a stable RFC `Message-ID` before sending; retries definite transient rejections with bounded exponential backoff (honoring `Retry-After` and skipping stale reminders at/after task start); marks timeouts/5xx as `unknown` and reconciles via Gmail `Sent` search (`rfc822msgid:`) without blind resending.
- **Fake Transport Default:** Defaults to `AUTOMATION_ENABLED=false` and `MAIL_TRANSPORT=fake` so local planning, testing, and demos work safely without Gmail credentials or real emails.

## Setup

1. Create/activate a Python 3.10+ virtual environment and install dependencies:
   ```powershell
   python -m pip install -r requirements.txt -r requirements-dev.txt
   ```
2. Copy `.env.example` to `.env` and configure your keys:
   ```powershell
   Copy-Item .env.example .env
   ```
   Core environment variables:
   - `GROQ_API_KEY`: required when invoking the live Groq planning model
   - `GROQ_MODEL`: defaults to `openai/gpt-oss-120b`
   - `APP_TIMEZONE`: IANA timezone, defaults to `Asia/Kolkata`
   - `DATABASE_PATH`: optional SQLite path override (defaults to `data/productivity.db`)
   Automation variables:
   - `AUTOMATION_ENABLED`: `false` (default) or `true`
   - `MAIL_TRANSPORT`: `fake` (default) or `gmail`
   - `GMAIL_CREDENTIALS_PATH`: path to Google Cloud Desktop OAuth client JSON (`credentials.json`)
   - `GMAIL_TOKEN_PATH`: path where OAuth token JSON is stored locally (`token.json`)
   - `GMAIL_ACCOUNT`: sender Gmail address (must match authorized OAuth profile)
   - `PRODUCTIVITY_USER_EMAIL`: fixed destination email address
   - `WORKER_TICK_INTERVAL_SECONDS`: worker tick interval (default `5`)
   - `MAIL_TIMEOUT_SECONDS`: bounded network timeout (default `15`)
   - `MAIL_MAX_ATTEMPTS`: bounded retry cap for definite transient failures (default `5`)

## Running Locally (Two Terminals)

### Fake Mode Demo (No Gmail Credentials or Real Emails)
Terminal 1 — Streamlit UI on a disposable database:
```powershell
$env:DATABASE_PATH="data/phase4_demo.db"
$env:AUTOMATION_ENABLED="true"
$env:MAIL_TRANSPORT="fake"
python -m streamlit run app.py
```
Terminal 2 — Standalone Reminder Worker against the same database:
```powershell
$env:DATABASE_PATH="data/phase4_demo.db"
$env:AUTOMATION_ENABLED="true"
$env:MAIL_TRANSPORT="fake"
python -m worker
# Or run a single bounded tick / inspect status:
python -m worker --once
python -m worker --status
```

### CLI Mode
```powershell
python main.py
```
CLI commands: `tasks`, `schedule`, `confirm [id] [--enroll|--no-enroll]`, `activate`, `automation`, `new`, `retry`, `exit`.

### One-Time Gmail Desktop OAuth Setup (Optional, Real Mail)
1. In Google Cloud Console, enable the **Gmail API** and create an **OAuth 2.0 Client ID** of type **Desktop app**. Download the JSON to `credentials.json` (gitignored).
2. Configure `.env` with `GMAIL_ACCOUNT`, `PRODUCTIVITY_USER_EMAIL`, `GMAIL_CREDENTIALS_PATH`, `GMAIL_TOKEN_PATH`.
3. Run the explicit local loopback OAuth setup command (never runs inside Streamlit or worker ticks):
   ```powershell
   python -m integrations.gmail_auth setup
   python -m integrations.gmail_auth check
   ```
4. **Operational notes:** Requested scopes are strictly minimal (`gmail.send` and `gmail.readonly`). Google Cloud apps in **Testing** mode issue refresh tokens that may expire after 7 days and require re-running `python -m integrations.gmail_auth setup`. On Windows, restrict NTFS file permissions on `.env`, `credentials.json`, and `token.json` to your user account.

## Database Backup & Migration Procedure

Before running the v2 migration on an existing `data/productivity.db` file, create a consistent SQLite backup using Python's SQLite Backup API (safe with WAL mode; do **not** copy live WAL files with `cp`):

```powershell
python -c "from database.connection import backup_database; backup_database('data/productivity.db', 'backups/productivity_pre_v2.db')"
```

`initialize_database()` runs forward sequential migrations (`v0 -> v1 -> v2`) inside a `BEGIN IMMEDIATE` transaction, adding `automation_days`, `automation_tasks`, `automation_events`, `mail_outbox`, `worker_lease`, `worker_health`, and v2 freeze/ended triggers while preserving all historical tasks and schedules (existing confirmed days are never auto-enrolled). To roll back, stop Streamlit/CLI/worker, remove stale `-wal`/`-shm` sidecars if present, and restore via `backup_database('backups/productivity_pre_v2.db', 'data/productivity.db')`.

## Testing & Evaluations

- **Compile check:**
  ```powershell
  python -m compileall -q agent.py app.py main.py config.py prompts.py core database models repositories services tools utils integrations evals worker.py
  ```
- **Offline test suite (temporary DBs, fake mail, no network):**
  ```powershell
  python -m pytest --collect-only -q
  python -m pytest -q -m "not live"
  ```
- **Phase 3 & Phase 4 behavioral contract evaluations:**
  ```powershell
  python -m evals.run_phase3
  python -m evals.run_phase4
  ```
- **Opt-in live Groq evaluation (Phase 3 planning only, temporary DBs):**
  ```powershell
  $env:LIVE_EVALS="1"
  python -m evals.run_phase3 --live
  ```

## Operational Constraints & Phase 5 Boundary

- **Local-only runtime:** The local machine and `python -m worker` must be running and connected for timely reminders; no reminders execute while powered off.
- **Misfire & cutoff policy:** Reminders whose due time passed before activation/recovery still send if before the task's scheduled start; reminders at or after task start (including queued retries) are skipped rather than sent stale. At `23:59:00` local time (`DAY_CUTOFF`), pending events are closed and task statuses/feedback are frozen.
- **No blind resend on `unknown`:** Network timeouts or 5xx responses during Gmail `send` mark the outbox item `unknown` and reconcile via `rfc822msgid:` Sent search; manual retry requires explicit operator duplicate-risk acknowledgment in the UI.
- **Phase 5–6 deferred:** Asynchronous email reply parsing/interpretation (`inbound_messages`, `feedback_events`) and daily productivity report generation/emails (`daily_reports`, `report_versions`) are NOT implemented in Phase 4. Phase 4 emails explicitly disclose that automated reply processing and reporting are not yet active.
