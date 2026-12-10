# Swift Windows PAPER deployment package — Phase 6

All scripts are authored for Windows PowerShell 5.1 or newer and run as the ordinary logged-in Windows user. They **have not been installed on the owner's computer**. By default, `setup.ps1` previews all operations and changes nothing. The only real deployment entrypoint requires `-Apply` AND a reviewed full Git commit SHA. An isolated `-NoSchedule` option supports Windows CI without registering tasks.

| Script | Role |
|---|---|
| `setup.ps1` | Dry-run-first isolated installer, locked dependency install, SQLite migration, Task Scheduler logon task |
| `manage.ps1` | Start, stop, restart, status, health, logs, backup, restore, code rollback, protected uninstall |
| `service.ps1` | Per-user Task Scheduler entry, paper-only environment and DPAPI secret decrypt |
| `secrets.ps1` | Manual local DPAPI API hash/token entry and authorized Telegram `.session` import |
| `healthcheck.ps1` | Safe metadata-only health query |
| `common.ps1` | Strict path guard, manifest, ACL, config and Python helpers |

Read [the beginner Windows runbook](../../docs/WINDOWS_RUNBOOK.md), [operations](../../docs/OPERATIONS.md), and [rollback](../../docs/ROLLBACK.md) before using Codex for a later installation. The package does **not** enable a live brokerage, automatically connect to private accounts or automatically execute paper trades. No cloud hosting costs. GitHub Actions status remains an independent required acceptance gate.


## Emergency controls (PAPER or LIVE)

These write only the install's SQLite DB, work even with expired broker credentials, and take
effect on the running service's next cycle without a restart. Exits are never blocked.

| Command | Effect |
| --- | --- |
| `manage.ps1 -Mode Live -Action PauseEntries` | Block new entries now (kill switch ON). |
| `manage.ps1 -Mode Live -Action EntriesStatus` | Show whether entries are allowed, paused or emergency-stopped. |
| `manage.ps1 -Mode Live -Action ResumeEntries` | Allow entries again (refused after an emergency stop). |
| `manage.ps1 -Mode Live -Action Flatten` | EMERGENCY: block entries, cancel resting entries, and sell 100% of every owned position at a fresh bid. Cleared only by the manual emergency-stop reset. |
| `manage.ps1 -Mode Live -Action ResetEmergencyStop` | Owner-only: clear an emergency stop or flatten. Entries stay paused until ResumeEntries. |
| `manage.ps1 -Mode Live -Action Stop` | Stop the service (writes `state\stop.request`, then stops the task). |

## Local recovery diagnostics (PAPER or LIVE)

From the installed release's Python environment, substitute the actual managed
root; these commands do not start a worker or contact Robinhood:

```powershell
python -m swift_autotrader live-status --root 'E:\SwiftAutoTrader\install'
python -m swift_autotrader message-trace --root 'E:\SwiftAutoTrader\install' --last 20
```

`live-status` reports each local activation gate with PASS/FAIL and a reason,
including on already-LIVE installations. Exit 2 means at least one local gate
failed; a passing local report is not brokerage eligibility or authorization.
It never opens an OAuth session. `message-trace` uses the existing managed
control database and reports latest-revision metadata, not paid message text;
it cannot infer a missing per-message risk decision from a global failure.
Both are read-only SQLite/file diagnostics. SQLite may need its normal WAL
sidecars for concurrent read access.

`manage.ps1 -Mode Live -Action Health` and `healthcheck.ps1` evaluate the
last completed dispatcher cycle; a missing or >120-second-old completion
reports UNHEALTHY even if the process still exists. While a managed Robinhood
session is held, another session opener is refused; use the local status
commands instead.
