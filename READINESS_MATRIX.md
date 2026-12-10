# READINESS MATRIX (2026-12-09)

Code SHA and package: see HANDOFF.md. Evidence is local; CI is BLOCKED (no GitHub runners).

| # | Required outcome | State | Evidence |
|---|---|---|---|
| 1 | MCP session resilience | READY | d127b2e; tests/integration/test_broker_session_resilience.py (probe, reconnect, backoff, fatal setup fails fast) |
| 2 | Truthful health | READY | d127b2e, 161b900; live_health degrades on broker evidence older than 300 s; supervisor folds it in |
| 3 | Approval and pause visibility | READY | 439c9f6; tests/unit/test_health_visibility.py (hours left, 72 h warning, paused, emergency_stop) |
| 4 | Owner rules and boundaries | READY | c2e9a85; tests/unit/test_owner_rules.py ($999 vs $999.01, $9,999, $750 persistent, flags off), plus existing ADD/NEW AVG/exit/manual-inventory/expiry tests |
| 5 | Crash and restart recovery | READY | existing test_live_restart_recovery.py (crash before send, after accept), journal-first LiveBroker; flatten flag survives restart (5577f1f) |
| 6 | Telegram reconnect and catch-up | READY, with an owner decision | 089e06d backfill without re-trading (test_telegram_backfill.py); f2d9088 cooldown; flood: FloodWaitError is transient, with bounded backoff |
| 7 | 24/7 ops | READY, with owner power and alert steps | heartbeat and health (D2), logs 10 MiB x 10 (443677f), keep-awake (6598f16), breaker cooldown (f2d9088) |
| 8 | Kill switch: halt and flatten | READY | PauseEntries (test_live_rehearsal); Flatten (4b90dfe); fresh-bid flatten (test_engine_flatten.py); e2e scenario 4 |
| 9 | Release path | READY | isolated install with -NoSchedule in a scratch dir: DryRun wrote nothing, Apply, idempotent re-run (ALREADY_INSTALLED), Backup, PauseEntries, Flatten, Rollback both ways, Start refused on a foreign task |
| 10 | Docs reconciled | READY | f7c278b (AGENTS.md, CLAUDE.md, deployment README) |
| C1 | Full suite on final SHA | PASS | 1217 passed, 2 skipped on 320bd46; ruff and secret scan clean |
| C2 | Fault injection | READY | broker probe failures, session loss, Telegram crash loop, crash-before-send, stale quotes, missed exit |
| C3 | 24 h soak on live Telegram and real reads | BLOCKED: owner step | concurrent session use could break the running service (OWNER_ACTIONS 4) |
| C4 | Diff review | DONE | self-review of every commit; no write tool added; LiveBroker write guards unchanged |
| — | CI | BLOCKED | GitHub Actions runners never start |

Open P0/P1: none in code. Owner-only items: OWNER_ACTIONS.md.

## Remaining risks
- The live soak has not run. Behaviour against the real MCP schema rests on recorded fixtures.
- A recovered exit does not auto-sell (owner decision); the owner must act on the CRITICAL alert.
- If the whole supervisor dies, nothing inside it alerts you. Task Scheduler restarts it 3 times;
  external monitoring is an owner step.
- 7-day approval expiry: entries stop when the receipt expires. Health warns 72 h ahead.
- Rollback is code-only. DB migrations are not downgraded; none were added in this branch.
