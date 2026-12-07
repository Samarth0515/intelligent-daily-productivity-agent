# Intelligent Daily Productivity Agent

An agentic AI application that turns everyday tasks into a structured daily plan, sends timely email reminders, interprets completion feedback, and generates versioned productivity reports.

Built with Python, LangChain, Groq, and SQLite, the application combines LLM-driven language understanding with deterministic scheduling, human-in-the-loop approval, and durable background automation. The model interprets user intent; validated application services control scheduling, persistence, and external side effects.

## Features

| Capability | Description |
| --- | --- |
| Conversational planning | Add, retrieve, update, and delete tasks in natural language. Collect missing durations, resolve ambiguous times, and retain explicit preferences across conversational turns. |
| Deterministic scheduling | Generate non-overlapping, same-day schedules using available time windows, task durations, and preferred start times. Detect conflicts and preserve valid preferences. |
| Human-in-the-loop approval | Review a draft before confirming it through the UI or CLI. Confirmed schedules are structurally locked; the LLM cannot bypass approval. |
| Memory and persistence | Maintain session working memory separately from durable tasks, preferences, planning windows, schedules, feedback, delivery records, and reports in SQLite. |
| Autonomous reminders | Send an email 10 minutes before each scheduled task, with relevant progress and feedback requests. Request final feedback after the last task ends. |
| Asynchronous feedback | Process replies in known email threads, support feedback on multiple tasks and corrections, and record an immutable audit history without sending acknowledgment emails. |
| Productivity reporting | Calculate completion rates, feedback coverage, planned time, and task outcomes; generate reports, email meaningful revisions, and finalize the day at the configured local cutoff. |
| Reliability and safety | Use validated tool contracts, bounded retries, transactional operation receipts, worker leases, durable events, an email outbox, and reconciliation of uncertain sends. |

## How it works

1. **Plan:** describe tasks, estimated durations, preferred start times, and your available time window. The agent asks for missing information rather than inventing it.
2. **Review:** the scheduling engine reserves preferred slots, allocates flexible tasks, and validates the resulting schedule. Modify the draft if necessary.
3. **Approve:** explicitly confirm the reviewed schedule and enroll it in reminder automation.
4. **Execute:** a separate background worker processes durable events, sends reminders, tracks scheduled task windows, and requests feedback.
5. **Reflect:** reply to an agent email with task outcomes. The system records validated feedback and generates the first report after the final task ends when eligible feedback is available, or after a 15-minute grace period.
6. **Finalize:** meaningful feedback changes before 23:59 local time create new report versions. At 23:59, feedback and the report are frozen. Pending report emails can still be delivered after finalization.

No feedback is treated as **unconfirmed**, not as incomplete. A task being within its scheduled time window does not prove that the user is working on it.

### Engineering design

- **Single-agent orchestration:** a custom bounded tool-calling loop with 12 registered planning and read-only reporting tools, structured tool results, response grounding, and error recovery.
- **Hybrid intelligence:** deterministic Python services own schedule allocation, state transitions, metric calculations, and deadline enforcement. The LLM never directly executes SQL, sends arbitrary email, or approves a schedule.
- **Isolated execution contexts:** interactive planning, restricted tool-free feedback interpretation, and optional tool-free report narration have separate responsibilities. Strict-format feedback and deterministic report prose work without the optional email/report LLM calls.
- **Durable automation:** SQLite is the source of truth for events, worker health, email delivery state, feedback ordering, and immutable report versions. APScheduler drives the independent worker rather than running inside Streamlit.
- **Transactional consistency:** WAL mode, explicit write transactions, versioned migrations, unique identifiers, and database triggers protect committed state. Network calls are separated from write locks.
- **Safe retries:** operation receipts prevent repeated committed mutations; uncertain Gmail sends are reconciled rather than blindly retried. External email delivery is not guaranteed to be exactly once.

## Tech stack

| Layer | Technology |
| --- | --- |
| Language | Python 3.10+ |
| LLM and agent framework | Groq (`openai/gpt-oss-120b` by default), LangChain, ChatGroq |
| Validation | Pydantic v2 |
| Database | SQLite, WAL, transactional migrations |
| Automation | APScheduler 3.x |
| Email integration | Gmail API, Google Auth, OAuth 2.0 |
| Interface | Streamlit, CLI |
| Configuration and time | python-dotenv, zoneinfo, tzdata |
| Testing | Pytest, deterministic fake mail transport, scripted models, injectable clocks |

## Getting started

### Prerequisites

- Python 3.10 or later and Git.
- A [Groq API key](https://console.groq.com/keys) for live conversational planning.
- A Google Cloud project with Gmail API access and desktop OAuth credentials **only if using real email automation**.

### 1. Clone and install

```bash
git clone https://github.com/Samarth0515/intelligent-daily-productivity-agent.git
cd intelligent-daily-productivity-agent
python -m venv .venv
```

Activate the environment:

**Windows PowerShell**

```powershell
.\.venv\Scripts\Activate.ps1
```

**macOS / Linux**

```bash
source .venv/bin/activate
```

Install the dependencies:

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

### 2. Configure environment variables

Copy [`.env.example`](.env.example) to `.env` (`Copy-Item .env.example .env` in PowerShell or `cp .env.example .env` in Bash). Add your Groq API key and review the settings.

```dotenv
GROQ_API_KEY=your_groq_api_key_here
GROQ_MODEL=openai/gpt-oss-120b
APP_TIMEZONE=Asia/Kolkata
DATABASE_PATH=data/productivity.db

AUTOMATION_ENABLED=false
MAIL_TRANSPORT=fake
EMAIL_LLM_ENABLED=false
REPORT_LLM_ENABLED=false
```

Never commit `.env`, OAuth credentials, tokens, personal databases, or mailbox dumps.

| Variable | Default | Purpose |
| --- | --- | --- |
| `GROQ_API_KEY` | Unset | Required when invoking the live model |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Configurable planning and language model |
| `APP_TIMEZONE` | `Asia/Kolkata` | IANA timezone for daily planning and cutoff |
| `DATABASE_PATH` | `data/productivity.db` | Local SQLite database |
| `AUTOMATION_ENABLED` | `false` | Enable enrollment and background automation |
| `MAIL_TRANSPORT` | `fake` | Simulated or real (`gmail`) email transport |
| `GMAIL_ACCOUNT` | Unset | Authorized Gmail sender |
| `PRODUCTIVITY_USER_EMAIL` | Unset | Recipient and expected feedback sender |
| `GMAIL_CREDENTIALS_PATH` | `credentials.json` | Desktop OAuth client configuration |
| `GMAIL_TOKEN_PATH` | `token.json` | Local OAuth token storage |
| `EMAIL_LLM_ENABLED` | `false` | Opt in to Groq-based natural-language email interpretation |
| `REPORT_LLM_ENABLED` | `false` | Opt in to Groq-based report narration |
| `WORKER_TICK_INTERVAL_SECONDS` | `5` | Worker processing interval |
| `WORKER_POLL_INTERVAL_SECONDS` | `30` | Feedback polling interval |
| `AUTOMATION_STORE_REPLY_EXCERPT` | `false` | Opt in to storing bounded reply excerpts |

See [`.env.example`](.env.example) for timeout, retry, lease, logging, and inbound-message limits.

### 3. Run the application

For interactive planning without email automation:

```bash
python -m streamlit run app.py
```

Open [http://localhost:8501](http://localhost:8501).

Alternatively, use the command-line interface:

```bash
python main.py
```

The database is initialized automatically and existing supported schemas are migrated on startup.

### 4. Enable reminder automation safely

To try automation without sending real email, configure the following in `.env` **before starting both processes**:

```dotenv
DATABASE_PATH=data/demo.db
AUTOMATION_ENABLED=true
MAIL_TRANSPORT=fake
EMAIL_LLM_ENABLED=false
REPORT_LLM_ENABLED=false
```

Start the application and worker from two terminals, using the same repository, environment, database, timezone, and transport settings.

**Terminal 1 — application**

```bash
python -m streamlit run app.py
```

**Terminal 2 — background worker**

```bash
python -m worker
```

Plan tasks with future start times, generate a schedule, and select enrollment when confirming it. Inspect simulated delivery in **Automation & Delivery**. Fake transport does not send real mail; its simulated mailbox is in memory. Live conversational planning still requires a Groq API key.

Worker commands:

```bash
python -m worker --status  # Inspect health, lease, enrollment and outbox
python -m worker --once    # Run one processing tick and exit
```

Run `--once` instead of, not alongside, the continuous worker. Stop the worker with `Ctrl+C`.

### 5. Configure real Gmail integration (optional)

1. Open [Google Cloud Console](https://console.cloud.google.com/), create or select a project, and enable the Gmail API.
2. Configure the OAuth consent screen and add your account as a test user if the application is in testing mode.
3. Create an OAuth client of type **Desktop app**, download its JSON, and save it as `credentials.json` in the project root (or set `GMAIL_CREDENTIALS_PATH`).
4. Stop the application and worker. Configure a separate database for real automation so previously simulated enrollments are not reused:

   ```dotenv
   DATABASE_PATH=data/productivity.db
   AUTOMATION_ENABLED=true
   MAIL_TRANSPORT=gmail
   GMAIL_ACCOUNT=your_email@gmail.com
   PRODUCTIVITY_USER_EMAIL=your_email@gmail.com
   GMAIL_CREDENTIALS_PATH=credentials.json
   GMAIL_TOKEN_PATH=token.json
   EMAIL_LLM_ENABLED=false
   REPORT_LLM_ENABLED=false
   ```

5. Authorize and verify the account:

   ```bash
   python -m integrations.gmail_auth setup
   python -m integrations.gmail_auth check
   ```

   Complete browser consent. The app requests `gmail.send` and `gmail.readonly`; it verifies the granted scopes and authorized account. Protect the generated token file. Testing-mode OAuth refresh tokens may expire and require reauthorization.

6. Restart the application and worker, review a new schedule, and explicitly enroll it in automation. Real reminders and report emails will be sent to the configured recipient when due. An already-confirmed eligible schedule for today can be activated using the trusted activation control.

For natural-language email feedback or AI-written report summaries, explicitly enable the respective consent setting in the UI or `.env`. These optional features send selected reply text or sanitized structured report data to Groq.

## Usage

### Conversational planning

Example requests:

```text
Add DSA practice for 2 hours, meditation for 15 minutes,
and an online class at 2 PM for 90 minutes.

Add gym at 6 PM for 1 hour.

Plan my day from 9 AM to 8 PM.

Move the gym to 6:30 PM.

Show my daily schedule.
```

Review the draft, then select **Confirm Schedule**. Enable enrollment if you want reminders. In the CLI, review with `schedule` and confirm with `confirm [id]`. Use `activate` to enroll an eligible already-confirmed schedule for today.

### Email feedback

Reply directly to a reminder or final feedback request using the actual task names. The deterministic parser supports strict feedback lines such as:

```text
DSA practice: completed
Online class: partially_completed (Finished the first half)
Gym: incomplete
```

Natural-language replies require email LLM consent. Only correlated, validated replies from the configured sender can update task outcomes. Duplicate or older feedback cannot overwrite newer observations, and late feedback cannot reopen a frozen day.

### Daily reports

Use the **Daily Report** tab to view live statistics, select stored report versions, and download Markdown reports. Alternatively, use the CLI commands `stats`, `report`, or `report 1`.

Reports distinguish fully completed, partially completed, incomplete, and unconfirmed tasks. Completion rate counts fully completed tasks only; completed planned minutes are scheduled block durations, not actual measured focus time. New substantive feedback creates a revised report before cutoff, with ordered email delivery and no duplicate version for an unchanged digest.

### CLI reference

| Command | Action |
| --- | --- |
| `tasks` | List today's tasks and preferences |
| `schedule` | Review today's schedule |
| `confirm [id]` | Confirm a reviewed draft through trusted CLI approval |
| `activate` | Enroll today's eligible confirmed schedule in automation |
| `automation` | Inspect automation and delivery state |
| `feedback` | Inspect incoming replies and feedback audit history |
| `stats` | Show live productivity metrics |
| `report [version]` | Read latest or selected report version |
| `new` | Start a new conversation without deleting stored data |
| `retry` | Retry the last eligible agent request |
| `exit` | Exit the CLI |

## Repository structure

```text
intelligent-daily-productivity-agent/
├── agent.py               # Custom LLM orchestration
├── prompts.py             # Runtime context-specific prompts
├── app.py                 # Streamlit interface
├── main.py                # CLI entry point
├── worker.py              # Standalone automation worker
├── config.py              # Runtime configuration
├── core/                  # Execution, service wiring, errors, logging, worker runtime
├── database/              # SQLite connections, transactions, migrations
├── models/                # Pydantic domain and tool contracts
├── repositories/          # Persistence and audit boundaries
├── services/              # Scheduling, lifecycle, feedback, delivery, reporting
├── integrations/          # Gmail OAuth, API client, fake mail transport
├── tools/                 # Agent-facing task, planning, schedule and report tools
├── utils/                 # Clock and time parsing utilities
├── tests/                 # Automated test suite
├── requirements.txt       # Runtime dependencies
├── requirements-dev.txt   # Development dependencies
└── .env.example           # Configuration template
```

## Security and privacy

- Explicit schedule approval and automation enrollment; confirmed schedules cannot be structurally modified through agent tools.
- Gmail OAuth scopes limited to sending and reading; application logic polls known correlated threads rather than scanning the full mailbox. The read-only OAuth scope itself is not limited to those threads.
- Defensive MIME parsing, sender and thread correlation checks, bounded message size, automated-reply rejection, and prompt-injection safeguards.
- Tool-free LLM interpretation with candidate-reference and evidence validation; deterministic report narration fallback.
- Transactional feedback audit, source-order cursors, immutable report versions, and cutoff enforcement.
- Local credential files, redacted logs, and optional email/report LLM processing. Local SQLite and OAuth files are not encrypted at rest; protect them with operating-system permissions.

## Testing and evaluation

Install development dependencies:

```bash
python -m pip install -r requirements-dev.txt
```

Run the tests available in a fresh clone:

```bash
python -m pytest -q -m "not live" --ignore=tests/test_evals_offline.py
```

The dedicated evaluation test module imports the locally maintained `evals/` package, which is not included in the published repository. If you have that package in your working copy, run the complete suite:

```bash
python -m pytest -q -m "not live"
```

The verification strategy covers domain validation, tool schemas, scheduling invariants, database migrations, concurrent operations, worker recovery, Gmail transport contracts, defensive email parsing, feedback interpretation, report finalization, and UI/CLI integration. Automated checks use temporary databases, fake mail transport, fixed clocks, and scripted models.

**Recorded local verification (December 2026):** 122 offline tests passed and 78/78 offline behavioral contract scenarios passed across planning, automation, feedback, and reporting. These are development-run results, not live model accuracy or a CI result for a clean clone. Live Groq behavioral evaluations and real Gmail OAuth/send/poll verification were not executed in the recorded final verification run.

## Database maintenance

SQLite is used intentionally for a single-user, local-first application. The current schema is version 4, with sequential migrations from previous supported versions. Back up an existing database before upgrading:

```bash
python -c "from database.connection import backup_database; backup_database('data/productivity.db', 'backups/productivity_backup.db')"
```

Use SQLite's Backup API instead of copying an active WAL-mode database. To restore, stop all application and worker processes, preserve the current database for investigation, remove stale WAL/SHM sidecars while stopped, and restore the intended backup. Never commit backups or personal data.

## Operational limitations

- The application is designed for a single trusted local user. It is not a multi-tenant service and does not provide public-facing user authentication.
- The machine and worker must remain running for timely reminders and feedback processing. Recovery reconciles durable state after a restart; missed reminders are skipped rather than sent after a task has started.
- The exclusive 23:59 local cutoff applies to both receipt and successful processing of feedback. Replies near the deadline may be excluded if polling or processing is delayed.
- Real Gmail and Groq usage depends on valid credentials, network availability, quotas, and provider behavior. Uncertain delivery may require operator reconciliation.
- Historical enrollments are not automatically upgraded to new automation capabilities or retrospectively emailed.

## Contributing

Bug reports and suggestions are welcome through [GitHub Issues](https://github.com/Samarth0515/intelligent-daily-productivity-agent/issues). Use a focused branch, keep changes small, run relevant offline tests, and avoid including secrets or personal data in commits and issue reports.

## Author

[Samarth Navale](https://github.com/Samarth0515)
