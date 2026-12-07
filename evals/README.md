# Behavioral Regression & Contract Evaluations

## Phase 3 Planning Evaluations

`evals/phase3_cases.jsonl` encodes the 24 Phase 3 regression scenarios on disposable temporary SQLite databases.

1. **Offline orchestration contract verification (default, no network or API key):**
   ```powershell
   python -m evals.run_phase3
   ```
   Uses scripted deterministic responses to verify working memory, DB invariants, guardrails, grounding, and error paths. **This is NOT a measurement of live LLM accuracy.**

2. **Live Groq behavioral evaluation (opt-in, disposable DBs only):**
   ```powershell
   $env:LIVE_EVALS="1"
   python -m evals.run_phase3 --live
   ```
   Requires a configured `GROQ_API_KEY` in your environment or `.env`. Runs at `temperature=0` against temporary SQLite databases and reports exact `passed/total` and critical case pass counts. Never touches `data/productivity.db`.

## Phase 4 Reminder Automation Evaluations

`evals/phase4_cases.jsonl` and `evals/run_phase4.py` execute real Phase 4 services (`ScheduleService`, `AutomationService`, `LifecycleService`, `ReminderService`, `OutboxService`, `WorkerRuntime`) with `FixedClock` and `FakeMailTransport` on disposable temporary SQLite databases (`R01`–`R13`, `X01`, `X03`, `X05`–`X06`, and `P4-BOUNDARY`).

```powershell
python -m evals.run_phase4
```

`R14`–`R16` (inbound reply correlation/parsing) are evaluated in Phase 5. Live Gmail OAuth/send smoke tests are never executed automatically.

## Phase 5 Asynchronous Feedback Evaluations

`evals/phase5_cases.jsonl` and `evals/run_phase5.py` exercise real Phase 5 services (`FeedbackService`, `FeedbackInterpreter`, `mail_parser`, `WorkerRuntime`) with `FixedClock`, `FakeMailTransport`, and scripted models on disposable temporary SQLite databases (`R10-EARLY`, `R14`–`R16`, `F01`–`F12`, `X01-V3`, `X06-V3`).

```powershell
python -m evals.run_phase5
# Optional live synthetic Groq extraction check (never touches real mailbox):
$env:LIVE_EVALS="1"
python -m evals.run_phase5 --live
```

Phase 6 reporting (`P01`–`P12`) is deferred to Phase 6.
