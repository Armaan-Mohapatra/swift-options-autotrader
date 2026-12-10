"""Static deployment assertions run on Linux/Windows, no OS or account changes."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WINDOWS = ROOT / "deployment" / "windows"


def test_legacy_windows_settings_are_normalized_without_enabling_live():
    # A fresh PAPER install has no live account/journal fields. PowerShell
    # StrictMode must not crash simply because those optional keys are missing.
    common = (WINDOWS / "common.ps1").read_text(encoding="utf-8")
    assert "$cfg.PSObject.Properties[$name]" in common
    assert "'live_journal_path', 'telegram_enabled'" in common  # optional fields normalized
    assert "$config.mode -eq 'LIVE'" in common
    assert "Invalid or unsafe live installation manifest." in common
    # The dedicated account comes from the DPAPI pin, never from plaintext settings.json.
    assert "live_account_number" not in common
    assert "Live execution requires live_journal_path" in common


def test_required_scripts_are_present_and_readable():
    for script in ("common.ps1", "setup.ps1", "manage.ps1", "service.ps1",
                   "secrets.ps1", "healthcheck.ps1"):
        code = (WINDOWS / script).read_text(encoding="utf-8")
        assert "#requires -Version 5.1" in code or script == "common.ps1"
        assert len(code) > 100


def test_preview_branch_precedes_installer_write_actions():
    code = (WINDOWS / "setup.ps1").read_text(encoding="utf-8")
    assert code.index("if (-not $Apply -or $DryRun -or $WhatIfPreference)") < code.index(
        "New-Item -ItemType Directory -Path $root"
    )
    assert "-NoSchedule" in code
    assert "--locked --no-dev --extra telegram" in code
    assert "ExpectedCommit" in code


def test_phase6_preserves_paper_only_no_unapproved_order_worker():
    source = (ROOT / "src" / "swift_autotrader" / "windows_runtime.py").read_text()
    assert '"paper-dashboard"' in source
    assert '"telegram-listen"' in source
    assert '"paper-cycle"' not in source
    assert '"parse-replay"' not in source
    # The PAPER supervisor never reports or enables writes; live runs only in live-dispatch.
    assert '"mode": "PAPER_ONLY", "live_enabled": False,' in source
    assert '"broker_writes_enabled": False,' in source


def test_task_user_only_and_bounded_restarts():
    setup = (WINDOWS / "setup.ps1").read_text()
    assert "-AtLogOn" in setup
    assert "-LogonType Interactive -RunLevel Limited" in setup
    assert "-RestartCount 3" in setup
    assert "-MultipleInstances IgnoreNew" in setup


def test_uninstall_guards_and_backups():
    manage = (WINDOWS / "manage.ps1").read_text()
    assert "IUnderstandDataLoss" in manage
    assert "Stop-SwiftTask" in manage
    assert "Unregister-ScheduledTask" in manage
    assert "-confirm-offline" in manage
    assert "BACKED_UP" not in manage or "Backup" in manage


def test_task_identity_prevents_collisions_and_reinstall_is_idempotent():
    manage = (WINDOWS / "manage.ps1").read_text()
    setup = (WINDOWS / "setup.ps1").read_text()
    assert "Task name collision" in manage
    assert "ALREADY_INSTALLED" in setup
    assert "--no-managed-python" in setup


@pytest.mark.skipif(sys.platform != "win32" or not shutil.which("powershell.exe"),
                    reason="needs Windows PowerShell 5.1")
def test_setup_dry_run_works_under_windows_powershell_5_1(tmp_path):
    """PS 5.1 leaves $PSScriptRoot empty in param defaults of CmdletBinding scripts."""
    r = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
         "-File", str(WINDOWS / "setup.ps1"), "-DryRun", "-InstallRoot", str(tmp_path / "inst")],
        capture_output=True, text=True, timeout=120)
    assert "empty string" not in r.stderr, r.stderr
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (tmp_path / "inst").exists()


def test_setup_upgrade_keeps_existing_live_mode():
    setup = (WINDOWS / "setup.ps1").read_text(encoding="utf-8")
    # A LIVE install must not be validated as PAPER_ONLY (that refused every LIVE upgrade).
    assert "$installedMode = 'PAPER_ONLY'" in setup
    assert "Set-SwiftEnvironment -InstallRoot $root -Mode $installedMode" in setup
    assert "$installedCfg.mode -eq 'LIVE'" in setup


def test_foreign_task_blocks_scheduler_actions_but_never_emergency_controls():
    manage = (WINDOWS / "manage.ps1").read_text(encoding="utf-8")
    guard = manage[manage.index("Refuse to operate a colliding task"):manage.index("if ($DryRun")]
    blocked = guard[guard.index("$Action -in @("):guard.index("))")]
    for action in ("Start", "Stop", "Restart", "Uninstall", "RegisterLiveTask"):
        assert f"'{action}'" in blocked
    for action in ("PauseEntries", "Flatten", "EntriesStatus", "Backup", "Rollback"):
        assert f"'{action}'" not in blocked
    assert "$task = $null" in guard
