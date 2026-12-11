<#
.SYNOPSIS
Installs a private VQA runtime beside this project on Windows.

.DESCRIPTION
This is the manual-user entry point. It avoids virtual-environment activation
and pip commands. Python 3.11+ must be available through the Windows `py`
launcher.
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
$runtime = Join-Path $repoRoot '.vqa-runtime'
$tempRoot = Join-Path $repoRoot '.vqa-install-temp'

if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
    throw "Python 3.11 or newer is required. Install it from python.org, select 'Add Python to PATH', then run this script again."
}
New-Item -ItemType Directory -Force $tempRoot | Out-Null
$env:TEMP = $tempRoot
$env:TMP = $tempRoot
if (-not (Test-Path (Join-Path $runtime 'Scripts\python.exe'))) {
    & py -m venv $runtime
    if ($LASTEXITCODE -ne 0) { throw "Could not create the VQA runtime in $runtime." }
}
$python = Join-Path $runtime 'Scripts\python.exe'

# $ErrorActionPreference does not stop on a failing native command, so every
# step is checked explicitly: never print "VQA is installed" after a failure.
function Invoke-Step([string]$What, [scriptblock]$Command) {
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "$What failed (exit code $LASTEXITCODE). Fix the error above, then run this script again." }
}

$version = (& $python -c "import sys; print('{}.{}'.format(*sys.version_info[:2]))").Trim()
if ([version]$version -lt [version]'3.11') {
    throw "VQA needs Python 3.11 or newer, but the runtime in $runtime uses $version. Delete that folder, install a newer Python from python.org, then run this script again."
}
Invoke-Step 'Preparing pip' { & $python -m ensurepip --upgrade }
Invoke-Step 'Upgrading pip' { & $python -m pip install --upgrade pip }
Invoke-Step 'Installing VQA' { & $python -m pip install -e $repoRoot }
Invoke-Step 'Checking the VQA install' { & $python -m vqa.cli setup }

@"
@echo off
"$python" -m vqa.cli %*
"@ | Set-Content -Path (Join-Path $repoRoot 'vqa.cmd') -Encoding Ascii

Write-Host ""
Write-Host "VQA is installed. From this folder, run:"
Write-Host "  .\vqa.cmd connect ."
Write-Host "  .\vqa.cmd check ."
Write-Host "  .\vqa.cmd run ."
Write-Host "  .\vqa.cmd report ."
