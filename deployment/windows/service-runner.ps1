# Local wrapper keeps runtime temp files on the dedicated Swift E: installation.
[CmdletBinding()]
param([string]$InstallRoot = '')
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
Assert-SwiftWindows
$root = Resolve-SwiftInstallRoot -InstallRoot $InstallRoot
$temp = Join-Path $root 'tools\temp'
$env:TEMP = $temp
$env:TMP = $temp
$env:TMPDIR = $temp
& (Join-Path $PSScriptRoot 'service.ps1') -InstallRoot $root
exit $LASTEXITCODE