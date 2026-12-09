# DIAGNOSIS — Swift AutoTrader live readiness (2026-12-09)

Evidence was gathered read-only. Installed files were copied to a scratch dir; nothing was written
into `E:\SwiftAutoTrader`. No secrets, account numbers or Telegram text are reproduced here.

## State

| Item | Value |
|---|---|
| Installed release | `63a5d7f568f3` at `E:\SwiftAutoTrader\install-837aec03` (mode LIVE, writes configured) |
| GitHub `main` | `e329968` (not installed) |
| Working branch | `autonomy/live-readiness` (from `e329968`) |
| Baseline suite on `e329968` | 1171 passed, 2 skipped, 0 failed (205 s, Py 3.11) |
| Ruff | clean |
| Engine control (live DB) | `paused=1`, reason `OPERATOR_PAUSE_SWIFT_LIVE_REPAIR` since 2026-11-19 22:39Z (owner-only) |
| Unattended approval | expired 2026-11-26 17:56Z (`UNATTENDED_APPROVAL_EXPIRED`, owner-only) |
| Telegram ingestion | working: last message seen 2026-12-09 15:43Z, runtime state CONNECTED |
| Orders ever placed by the bot | 0 (`order_intents` is empty in the live DB) |
| Missed alerts while paused | 8 ENTRY decisions SKIPPED, 88 `ALERT_STALE_EXPIRED` (owner pause, expected) |

## Issues

### D1 — P0 — Broker session dies and is never rebuilt
- **Evidence:** the installed `live_dispatch.py@63a5d7f:436-447` calls `refresh_daily_risk` every
  cycle. The live DB has `DAILY_PNL_UNVERIFIED` raised once at 2026-11-20 20:57:29Z and never
  resolved. The log shows exactly one WARNING per ~5.5 s cycle (7,854 per 12 h file) ever since:
  that step fails every cycle.
- **Root cause:** `live_service.run_live_service` opens ONE `authenticated_mcp_client` at startup
  (`live_service.py:296`) and loops on it forever. Every broker failure is caught per step
  (`_broker_housekeeping` logs and continues; a snapshot failure returns `MARKET_DATA_UNAVAILABLE`),
  so the process never exits, the supervisor never restarts it (`restart_counts.live-dispatch=0`)
  and nothing re-creates the MCP session or re-runs OAuth refresh.
- **Made worse on `main`:** `e329968` removed `refresh_daily_risk` from housekeeping, so an idle bot
  makes no broker read at all. A dead session would only surface when an alert arrives and the
  snapshot fails: a **missed trade**.
- **Fix:** probe the broker every cycle with a read-only call, track `last_successful_broker_read`,
  rebuild the MCP client in-process with bounded backoff after consecutive failures, and never
  resubmit an order (the journal's existing reconciliation stays authoritative).

### D2 — P0 — False health: RUNNING/HEALTHY while broker reads are dead
- **Evidence:** `state/live-health.json` reads `status: RUNNING`, `last_dispatch_status:
  LIVE_CYCLE_COMPLETED` and `supervisor-health.json` reads `HEALTHY`, while D1 fails every cycle.
- **Root cause:** `run_once` returns `LIVE_CYCLE_COMPLETED` even when housekeeping failed
  (`live_dispatch.py:438-446`). `write_live_health` only degrades on a non-completed status. The
  supervisor reports process liveness only.
- **Fix:** health is DEGRADED while broker reads are stale, with an exact
  `last_successful_broker_read_at_utc` field; entries fail closed while stale; exits and cancels
  stay allowed; raise a metadata-only `BROKER_READ_STALE` notification.

### D3 — P1 — Logs are unreadable: every non-Telegram event is `redacted_event`
- **Evidence:** 100% of 12,188 live-dispatch lines in the current file are `redacted_event`.
- **Root cause:** `logging_config.SafeJsonFormatter` allowlists 7 Telegram event names; it drops
  everything else, including fixed safe reason codes and exception class names.
- **Fix:** emit a stable, non-secret `event` code (a snake_case identifier given by the caller) and,
  for exceptions, the class name only (never text, never args).

### D4 — P1 — Notification dedup hides ongoing failure
- `DAILY_PNL_UNVERIFIED` was recorded once and never resolved for 19 days; operators see one old row.
- **Fix:** the stale-read status lives in health with a timestamp, so it cannot age out of view.

### D5 — P1 — Owner rules not encoded (mission 2026-12-09 vs repo)
- The repo hard-codes "no aggregate cap" and "LIVE has no daily loss stop" (Issue #42).
- **Fix:** `LIVE_TOTAL_EXPOSURE_USD` (default 9999, ON) and `LIVE_DAILY_LOSS_LIMIT_USD` (default 750,
  ON), never above those maxima. The owner can turn either off explicitly (`off`); documented in
  OWNER_ACTIONS.md. $999 premium and 1 contract per alert stay always-on.

### D6 — P2 — Log retention ~36 h
- `RotatingFileHandler(2 MiB × 3)` at ~4 MiB/day of cycle noise keeps barely 1.5 days.

### D7 — P2 — Telegram worker restarted 57 times; its log stopped 2026-12-07 08:17Z
- Ingestion still works (messages through today). Restart cause unknown because of D3.

### D8 — Owner-only (see OWNER_ACTIONS.md)
- Pause clear, approval renewal (expired 2026-11-26), live config, install of a new release,
  and a possible interactive OAuth re-consent if the refresh token is dead.

### D9 — CI BLOCKED
- GitHub Actions runners do not start. Evidence is local full-suite runs only.
