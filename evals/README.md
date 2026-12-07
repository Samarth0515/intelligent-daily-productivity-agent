# Phase 3 Behavioral Regression Evaluations

`evals/phase3_cases.jsonl` encodes the 24 Phase 3 regression scenarios on disposable temporary SQLite databases.

## Modes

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

`R14`–`R16` (inbound reply correlation/parsing) are deferred to Phase 5. Live Gmail OAuth/send smoke tests are never executed automatically.
