# Intelligent Daily Productivity Agent (Phase 5)

A single-user, local-first daily task planner, deterministic schedule builder, autonomous reminder engine, and correlated email feedback processor powered by Python, LangChain, ChatGroq, Pydantic v2, SQLite (WAL), APScheduler 3.x, Gmail API, and Streamlit (plus CLI).

## Key Capabilities

### Phase 3 (Preserved)
- **Task & Exact Preference Persistence:** Collects tasks with strict minute durations (`1–1440`) and optional exact preferred start times (`tasks.preferred_start_time`), keeping task names clean and separate from times.
- **Session Working Memory:** Tracks incomplete tasks, ambiguous/vague time expressions (`at night`, bare `6`), and partial available windows across multi-turn conversations, committing ready items atomically without re-adding committed tasks.
- **Deterministic Same-Day Scheduling:** Pure Python `SchedulingEngine` reserves fixed preferences first, checks overlaps/bounds with actionable conflict messages, uses first-fit plus bounded memoized gap packing, and verifies final schedule invariants.
- **Trusted Approval & Structural Locking:** Draft schedules are confirmed only via the Streamlit **Confirm Schedule** button or CLI `confirm` command with expected reviewed ID and date checks.

### Phase 4 (Preserved — Autonomous Reminder Automation)
- **Durable Enrollment & Snapshots (Schema v2+):** Explicit opt-in enrollment (`AUTOMATION_ENABLED=true`) atomically snapshots the confirmed day (`automation_days`, `automation_tasks`) with frozen timezone, UTC task windows, immutable `feature_level` (`4` for Phase 4 days, `5` for Phase 5 days), `23:59:00` local cutoff, and idempotent `automation_events`. Historical or draft days are never auto-enrolled, and existing level-4 enrollments remain reminder-only without retroactive feedback ingestion.
- **Standalone APScheduler Worker:** `python -m worker` runs `BlockingScheduler` (`coalesce=True`, `max_instances=1`) independently from Streamlit/CLI with a renewable SQLite singleton lease and monotonic fencing token.
- **10-Minute Reminders, Lifecycle & Conservative Gmail Outbox:** Sends one plain-text reminder 10 minutes before each task, updates scheduled window statuses, enforces pre-send staleness checks, and reconciles `unknown` sends via `rfc822msgid:` Sent search without blind resending.

### Phase 5 (New — Intelligent Asynchronous Feedback Processing)
- **Known-Thread Polling & Defensive Correlation (Schema v3):** Polls only known sent notification threads (`provider_thread_id`) for unfrozen `feature_level >= 5` days. Excludes app-authored outbound mail via provider ID, RFC `Message-ID`, and `X-Productivity-Mail-Kind` while allowing human self-mail replies (`sender == recipient`). Rejects wrong senders, mismatched `Reply-To`, auto-replies, forwards, malformed MIME, oversize payloads, and ambiguous quote boundaries before calling any model.
- **Restricted Feedback Extraction & Privacy:** Supports deterministic strict syntax (`TaskName: completed (note)`) with zero LLM calls, and optional tool-free `ChatGroq` extraction when explicitly consented (`EMAIL_LLM_ENABLED=true` or UI consent toggle). Validates candidate refs, verbatim reply evidence quotes, future/uncertain phrasing, contradictions, and injection strings; stores only content hashes by default (`AUTOMATION_STORE_REPLY_EXCERPT=false`).
- **Atomic Updates, Audit Trail & `23:59:00` Cutoff:** Updates `tasks.status`/`tasks.feedback`, `task_feedback_cursors`, `feedback_events` (immutable audit), and `inbound_messages` in one `BEGIN IMMEDIATE` transaction. Enforces per-task source ordering (`internalDate` + message ID), preserves explicit early feedback across task end, sends zero acknowledgment/clarification emails, and enforces exclusive `23:59:00` local admission cutoff.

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
CLI commands: `tasks`, `schedule`, `confirm [id] [--enroll|--no-enroll]`, `activate`, `automation`, `feedback`, `new`, `retry`, `exit`.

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

Before running the v3 migration on an existing `data/productivity.db` file, create a consistent SQLite backup using Python's SQLite Backup API (safe with WAL mode; do **not** copy live WAL files with `cp`):

```powershell
python -c "from database.connection import backup_database; backup_database('data/productivity.db', 'backups/productivity_pre_v3.db')"
```

`initialize_database()` runs forward sequential migrations (`v0 -> v1 -> v2 -> v3`) inside a `BEGIN IMMEDIATE` transaction, adding `inbound_messages`, `feedback_events`, `task_feedback_cursors`, `automation_preferences`, and immutable audit/freeze triggers while preserving all historical tasks, schedules, and earlier level-4 enrollments untouched. To roll back, stop Streamlit/CLI/worker, remove stale `-wal`/`-shm` sidecars if present, and restore via `backup_database('backups/productivity_pre_v3.db', 'data/productivity.db')`.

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
- **Phase 3–5 behavioral contract evaluations:**
  ```powershell
  python -m evals.run_phase3
  python -m evals.run_phase4
  python -m evals.run_phase5
  ```
- **Opt-in live Groq evaluation (temporary DBs only, never connects to real mailbox):**
  ```powershell
  $env:LIVE_EVALS="1"
  python -m evals.run_phase3 --live
  python -m evals.run_phase5 --live
  ```

## Operational Constraints & Phase 6 Boundary

- **Local-only runtime:** The local machine and `python -m worker` must be running and connected for timely reminders and feedback polling; no background work executes while powered off.
- **Conservative cutoff policy:** `23:59:00` local time is an exclusive admission cutoff requiring both provider receipt (`internalDate`) and application commit before `23:59:00`. Messages arriving right before cutoff that are not polled/committed before `23:59:00` become `late`.
- **Phase 6 deferred:** Daily productivity report generation, immutable report versions (`daily_reports`, `report_versions`), and report emails are NOT implemented in Phase 5. Phase 5 emails disclose that automated reporting is not yet active.
