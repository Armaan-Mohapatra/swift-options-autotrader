# STATUS (2026-12-09)

Branch `autonomy/live-readiness` (from main e329968). Not merged, not installed.
Tests: 1201 passed, 2 skipped on the last full run (plus 4 fixture updates, verified in a targeted run).
CI: BLOCKED (GitHub runners do not start); local runs only.

## Done (see DIAGNOSIS.md)
1. c2e9a85 D5: owner rules, with $9,999 aggregate and $750 live daily stop as default-ON flags, plus a v4 receipt
2. d127b2e D1/D2: broker probe, stale-read fail-closed, in-process session rebuild, truthful health
3. 443677f D3/D6: diagnosable redacted logs, 110 MiB retention
4. (this commit) live_health reader degrades on broker evidence older than 300 s

## Next
- Approval/pause visibility in health; crash/restart audit; Telegram catch-up audit;
  kill-switch tests; release candidate and isolated -NoSchedule install test; AGENTS.md
  reconciliation; READINESS_MATRIX.md, HANDOFF.md, paper soak.
