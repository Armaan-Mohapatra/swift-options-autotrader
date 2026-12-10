# HANDOFF: Swift AutoTrader live readiness (2026-12-09)

## Release candidate

| Item | Value |
|---|---|
| Code SHA (packaged) | `320bd46a847c7a3bb702020ef3ec8a41765dc27a` |
| Package | `C:\Users\dakin\swift-release\swift-320bd46a847c7a3bb702020ef3ec8a41765dc27a.zip` |
| SHA-256 | `87871d59195001722d6550b74dccc227e58b34c38d777f6205ebdeca355c9009` (also in `SHA256SUMS.txt`) |
| Suite on that SHA | 1217 passed, 2 skipped, 0 failed (Py 3.11, local); ruff clean; secret scan clean |
| CI | BLOCKED (GitHub runners never start) |
| Isolated install test | `-DryRun` wrote nothing; `-Apply -NoSchedule` installed; a re-run gave ALREADY_INSTALLED; Backup; PauseEntries; Flatten; ResetEmergencyStop; Resume; Rollback both ways; Start refused on a foreign task |

The commit that adds this file changes only docs. The package is built from the code SHA above.

## Owner steps, in order (agents did none of these)

1. **Back up the current live install** before upgrading:
   `& 'E:\SwiftAutoTrader\install-837aec03\scripts\manage.ps1' -InstallRoot 'E:\SwiftAutoTrader\install-837aec03' -Mode Live -Action Backup`
2. **Preview the install** (no changes):
   `& 'C:\Users\dakin\swift-review\deployment\windows\setup.ps1' -DryRun -InstallRoot 'E:\SwiftAutoTrader\install-837aec03' -PackageZip 'C:\Users\dakin\swift-release\swift-320bd46a847c7a3bb702020ef3ec8a41765dc27a.zip' -PackageSha256 87871d59195001722d6550b74dccc227e58b34c38d777f6205ebdeca355c9009 -ExpectedCommit 320bd46a847c7a3bb702020ef3ec8a41765dc27a`
3. **Install:** stop the service (`manage.ps1 ... -Mode Live -Action Stop`), run the same command
   with `-Apply` in place of `-DryRun`, then `-Action Start`.
   **Rollback:** `manage.ps1 ... -Mode Live -Action Stop`, then `-Action Rollback`, then
   `-Action Start`. Rollback is code-only, and no DB migrations were added in this release.
4. **Soak (24 h, entries still paused):** watch `manage.ps1 ... -Mode Live -Action Health`. It
   should show `broker_session` CONNECTED, a fresh `last_successful_broker_read_at_utc`, and no
   BROKER_READ_STALE. If `live-account-check` fails, re-consent Robinhood OAuth interactively.
5. **Renew approval:** `activate-live.ps1 -InstallRoot '<root>' -DryRun`, then run it with
   `-ValidityDays 7`. This writes a v4 receipt; v3 is refused.
6. **Clear the pause:** `manage.ps1 ... -Mode Live -Action ResumeEntries`
   (clears `OPERATOR_PAUSE_SWIFT_LIVE_REPAIR`).
7. **Confirm the live config and risk flags** in `config\settings.json`:
   `live_daily_loss_limit_usd` (750 or "off") and `live_total_exposure_usd` (9999 or "off").
8. **Arm:** type RESUME LIVE ENTRIES at the end of `activate-live.ps1`.

## Emergency controls

`PauseEntries`, `Flatten`, `ResetEmergencyStop`, `ResumeEntries`, `EntriesStatus` and `Stop`
are described in `deployment/windows/README.md`. Mobile: `/pause`, `/flatten` (two-step).

## Remaining risks

See READINESS_MATRIX.md: the live soak has not run; recovered exits alert but do not
auto-sell; nothing alerts you if the whole supervisor dies; the approval expires after 7 days.
