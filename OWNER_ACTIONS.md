# OWNER ACTIONS (only the owner can do these)

1. Review and merge `autonomy/live-readiness`, which is not merged yet (the full suite must be green first).
2. Install the new release with the installer's -DryRun first. The installed 63a5d7f has the dead-session bug (D1).
3. Issue a new v4 unattended approval receipt. The v3 receipt expired on 2026-11-26, and v3 is now refused.
4. Optional: in settings.json, set `live_daily_loss_limit_usd` / `live_total_exposure_usd` to "off" or a
   lower value. Both default to ON ($750 / $9,999).
5. If the Robinhood refresh token is dead, re-consent OAuth interactively. The service cannot do this.
6. Clear OPERATOR_PAUSE_SWIFT_LIVE_REPAIR and arm live.
