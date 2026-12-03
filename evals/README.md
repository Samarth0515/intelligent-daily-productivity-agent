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
