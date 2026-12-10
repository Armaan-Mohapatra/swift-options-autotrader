# OWNER ACTIONS (only the owner can do these, in this order)

Agents did none of these. Exact commands are in HANDOFF.md.

1. **Review the merge.** `autonomy/live-readiness` was merged to `main` after the full local
   suite passed (authorized for this run). CI is BLOCKED, so the evidence is local only.
2. **Install the release candidate** listed in HANDOFF.md: `setup.ps1 -DryRun` first, then
   `-Apply`. The installed 63a5d7f has the dead-broker-session bug (D1) and false health (D2).
   Rollback: `manage.ps1 -Mode Live -Action Rollback`.
3. **Re-consent Robinhood OAuth if needed.** If `live-account-check` fails, the refresh token is
   dead. Only an interactive owner step can fix that.
4. **Run the 24 h soak** (HANDOFF.md step 4). An agent could not run it safely: a second client
   on the bot's Telegram session or pinned OAuth while the service runs can revoke the session
   or rotate the refresh token, and that would break the running service.
5. **Renew the unattended approval** with a v4 receipt (maximum 7 days). The v3 receipt
   expired on 2026-11-26, and v3 is now refused. Health shows `approval_hours_left`.
6. **Clear the pause** `OPERATOR_PAUSE_SWIFT_LIVE_REPAIR` (`manage.ps1 -Mode Live -Action ResumeEntries`).
7. **Confirm the live config** (`LIVE_ENABLED`, `ALLOW_BROKER_WRITES`, `PAPER_ONLY=false`) and the
   optional risk flags:
   - `live_daily_loss_limit_usd`: default 750; set "off" to disable.
   - `live_total_exposure_usd`: default 9999; set "off" to disable.
8. **Arm** live (`activate-live.ps1`).

## Owner decisions (not changed by agents)

- **Recovered exits:** an exit callout posted while the bot was offline is backfilled and
  raises a CRITICAL `EXIT_MISSED_DURING_DOWNTIME` alert, but it does NOT auto-sell. Auto-selling
  would act on a stale callout at a different price. Decide whether you want it, or flatten
  manually.
- **Power settings (24/7 laptop):** the bot prevents idle sleep while it runs. You must still
  set "When I close the lid (plugged in): Do nothing" and disable hibernate on AC. Agents may
  not change system settings.
- **External "bot stopped" alert:** if the whole supervisor dies, nothing inside it can alert
  you. Optionally schedule `healthcheck.ps1` every 15 min via Task Scheduler. Agents may not
  create scheduled tasks.
- **Entry price policy:** entries use the exact alert limit, plus a rejection when the ask is
  more than 10% above it. The "10% slippage tolerance" rule is implemented as this rejection
  guard, not as a higher limit. Change it only by explicit decision.
