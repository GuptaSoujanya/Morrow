#Requires -Version 5.1
<#
.SYNOPSIS
    Install Morrow on Windows 10/11, connect an AI assistant, and open the dashboard.
.DESCRIPTION
    Installs Python 3.11+, Node.js 24, Poppler (pdftotext), Chrome, and the AI
    CLI if missing, creates the Python venv, installs locked dependencies, installs
    the morrow command in %USERPROFILE%\.local\bin, and starts the dashboard.

    Run with:  powershell -ExecutionPolicy Bypass -File setup.ps1

    On macOS or Linux run:  bash setup.sh
.PARAMETER Provider
    Choose the AI assistant: claude, kiro or opencode-go.
.PARAMETER SkipLogin
    Keep your existing AI login; do not open a sign-in flow.
.PARAMETER NoStart
    Install only. Later: morrow start
.PARAMETER NoOpen
    Print the dashboard link without opening a browser.
.PARAMETER Check
    Check prerequisites only; do not install or start anything.
.PARAMETER Help
    Show this help.
#>
[CmdletBinding()]
param(
    [ValidateSet('claude', 'kiro', 'opencode-go', '')]
    [string]$Provider = '',
    [switch]$SkipLogin,
    [switch]$NoStart,
    [switch]$NoOpen,
    [switch]$Check,
    [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$MorrowRoot = $PSScriptRoot
Push-Location $MorrowRoot

# Node runtime installed in-workspace; prepend for this session.
$env:PATH = "$MorrowRoot\.runtime\node;$env:USERPROFILE\.local\bin;$env:PATH"

# --- Helpers --------------------------------------------------------------
function Show-Usage {
    @'
Usage: powershell -ExecutionPolicy Bypass -File setup.ps1 [options]

Installs the dashboard and Python dependencies, guides AI sign-in, and starts
the local dashboard and bot API at http://127.0.0.1:8100.
Supported: Windows 10/11 (x64 and ARM64).  Your saved profile and answers
are kept on reruns.  On macOS or Linux, run bash setup.sh instead.

-Provider claude|kiro|opencode-go  Choose the AI assistant to configure.
                       OpenCode Go uses a direct subscription API for text (no CLI).
                       At https://opencode.ai/console select the subscribed workspace, then open
                       Account > Personal API keys for OPENCODE_GO_API_KEY.
-SkipLogin             Keep your existing AI login; do not open a sign-in flow.
-NoStart               Install only. Later: morrow start
-NoOpen                Print the dashboard link without opening a browser.
-Check                 Check prerequisites only; do not install or start anything.
-Help                  Show this help.
'@
}

function Test-Command([string]$Name) {
    return $null -ne (Get-Command $Name -ErrorAction SilentlyContinue)
}

function Find-Python {
    foreach ($candidate in @('python3.12', 'python3.11', 'python3', 'python')) {
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if ($null -eq $cmd) { continue }
        $ver = & $cmd.Source -c 'import sys; print(1 if sys.version_info >= (3,11) else 0)' 2>$null
        if ($ver -eq '1') { return $cmd.Source }
    }
    # Windows py launcher resolves to the actual interpreter path
    if (Test-Command 'py') {
        $ver = & py -3 -c 'import sys; print(1 if sys.version_info >= (3,11) else 0)' 2>$null
        if ($ver -eq '1') {
            $exe = & py -3 -c 'import sys; print(sys.executable)' 2>$null
            if ($exe) { return $exe.Trim() }
        }
    }
    return $null
}

function Test-NodeOk {
    if (-not (Test-Command 'node')) { return $false }
    & node -e 'const [a,b]=process.versions.node.split(".").map(Number);process.exit(a>22||a===22&&b>=19?0:1)' 2>$null
    return $LASTEXITCODE -eq 0
}

function Invoke-Winget([string]$Id) {
    if (-not (Test-Command 'winget')) {
        Write-Warning "winget is not available. Install $Id manually and rerun setup.ps1."
        return
    }
    & winget install --id $Id --accept-source-agreements --accept-package-agreements -e
    # winget exit codes vary (already-installed, reboot-required) — not checked here
}

function Refresh-Path {
    $env:PATH = [System.Environment]::GetEnvironmentVariable('PATH', 'Machine') + ';' +
                [System.Environment]::GetEnvironmentVariable('PATH', 'User') + ';' +
                "$MorrowRoot\.runtime\node"
}

# --- Argument validation --------------------------------------------------
if ($Help) { Show-Usage; exit 0 }
function Get-SavedProvider {
    if ((Test-Path '.env') -and (Test-Path 'venv\Scripts\python.exe')) {
        & venv\Scripts\python.exe -c @'
from dotenv import dotenv_values
print({'claude-cli':'claude','kiro-cli':'kiro','opencode-go':'opencode-go'}.get(dotenv_values('.env').get('LLM_BACKEND'), ''))
'@
    }
}

# --- Architecture ---------------------------------------------------------
# PROCESSOR_ARCHITECTURE is AMD64 for x64, ARM64 for ARM on Windows
$Arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'x64' }

# ==========================================================================
# --check mode
# ==========================================================================
if ($Check) {
    $failed = 0
    foreach ($tool in @('git', 'pdftotext')) {
        if (Test-Command $tool) { Write-Host "Ready: $tool" }
        else { Write-Host "Missing: $tool"; $failed = 1 }
    }
    $pyBin = Find-Python
    if ($pyBin) { Write-Host "Ready: $pyBin" }
    else { Write-Host 'Missing: Python 3.11+'; $failed = 1 }
    if (Test-NodeOk) { Write-Host 'Ready: Node.js 22.19+' }
    else { Write-Host 'Missing: Node.js 22.19+'; $failed = 1 }
    if (-not $Provider) { $Provider = [string](Get-SavedProvider) }
    if ($Provider -eq 'opencode-go') {
        if (Test-Path 'venv\Scripts\python.exe') { $pyBin = 'venv\Scripts\python.exe' }
        if ($pyBin) {
            & $pyBin scripts\setup_defaults.py opencode-go --check
            if ($LASTEXITCODE -ne 0) { $failed = 1 }
        }
    } elseif ((Test-Command 'claude') -or (Test-Command 'kiro-cli')) {
        Write-Host 'Ready: AI assistant installed (sign-in checked when preparing answers)'
    } else {
        Write-Host 'Missing: Claude or Kiro CLI'; $failed = 1
    }
    exit $failed
}

Write-Host 'Morrow · local setup (Windows)'

# ==========================================================================
# 1/5 · Checking system tools
# ==========================================================================
Write-Host '1/5 · Checking system tools'

if (-not (Test-Command 'git')) {
    Write-Host 'Installing Git…'
    Invoke-Winget 'Git.Git'
    Refresh-Path
}

if (-not (Test-Command 'pdftotext')) {
    Write-Host 'Installing Poppler (pdftotext)…'
    # winget ID oschwartz10612.Poppler (unverified — see https://github.com/oschwartz10612/poppler-windows
    # for the community winget manifest; if winget cannot find it, install Poppler from that URL and add
    # its Library/bin folder to PATH, then rerun setup.ps1).
    Invoke-Winget 'oschwartz10612.Poppler'
    Refresh-Path
}

$PythonBin = Find-Python
if ($null -eq $PythonBin) {
    Write-Host 'Installing Python 3.12…'
    Invoke-Winget 'Python.Python.3.12'
    Refresh-Path
    $PythonBin = Find-Python
    if ($null -eq $PythonBin) {
        Write-Error 'Python 3.11+ is required. Install Python 3.12, then run setup.ps1 again.'
        exit 1
    }
}

New-Item -ItemType Directory -Force -Path '.runtime\downloads' | Out-Null

if (-not (Test-NodeOk)) {
    $nodeVer     = 'v24.14.0'
    $nodeArchive = "node-$nodeVer-win-$Arch.zip"
    Write-Host 'Installing Node.js inside this workspace…'
    $dlBase = "https://nodejs.org/dist/$nodeVer"

    Invoke-WebRequest -Uri "$dlBase/$nodeArchive"   -OutFile ".runtime\downloads\$nodeArchive"        -UseBasicParsing -ErrorAction Stop
    Invoke-WebRequest -Uri "$dlBase/SHASUMS256.txt" -OutFile '.runtime\downloads\node-SHASUMS256.txt' -UseBasicParsing -ErrorAction Stop

    # Verify SHA256 — same logic as setup.sh
    $shasums  = Get-Content '.runtime\downloads\node-SHASUMS256.txt'
    $expected = ($shasums | Where-Object { $_ -match "\s+$([regex]::Escape($nodeArchive))$" } |
        Select-Object -First 1) -replace '\s.*', ''
    if (-not $expected) {
        Write-Error "Could not find $nodeArchive in SHASUMS256.txt. Run setup.ps1 again."
        exit 1
    }
    $actual = (Get-FileHash ".runtime\downloads\$nodeArchive" -Algorithm SHA256).Hash.ToLower()
    if ($actual -ne $expected.ToLower()) {
        Write-Error 'Node.js checksum failed. Run setup.ps1 again to retry the download.'
        exit 1
    }

    # Extract and strip the top-level folder (node-vX.Y.Z-win-ARCH)
    $tmpDir  = '.runtime\downloads\node-tmp'
    $nodeDir = '.runtime\node'
    New-Item -ItemType Directory -Force -Path $nodeDir | Out-Null
    Remove-Item $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
    Expand-Archive -Path ".runtime\downloads\$nodeArchive" -DestinationPath $tmpDir -Force
    $inner = Join-Path $tmpDir ($nodeArchive -replace '\.zip$', '')
    Get-ChildItem $inner | Move-Item -Destination $nodeDir -Force
    Remove-Item $tmpDir -Recurse -Force
    $env:PATH = "$MorrowRoot\$nodeDir;$env:PATH"
}

# ==========================================================================
# 2/5 · Installing the dashboard and bot dependencies
# ==========================================================================
Write-Host '2/5 · Installing the dashboard and bot dependencies'

if (-not (Test-Path 'froned-dashbord\package.json')) {
    & git submodule update --init -- froned-dashbord
    if ($LASTEXITCODE -ne 0) { throw 'git submodule update failed.' }
}

# Personal inputs, memory, and research are local folders, never fetched repos.
foreach ($dir in @('user\inputs', 'user\resume', 'user\db', 'user\logs', 'user\reports',
                   'user\worklists', 'user\memory', 'user\research', 'user\browser')) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
}

if (-not (Test-Path 'venv\Scripts\python.exe')) {
    & "$PythonBin" -m venv venv
    if ($LASTEXITCODE -ne 0) { throw 'Failed to create the Python venv.' }
}
& venv\Scripts\python.exe -m pip install --upgrade pip
& venv\Scripts\python.exe -m pip install --require-hashes -r requirements.lock
if ($LASTEXITCODE -ne 0) { throw 'pip install failed.' }

& npm --prefix froned-dashbord ci
if ($LASTEXITCODE -ne 0) { throw 'npm ci failed for the dashboard.' }

Write-Host 'Checking the browser used by your job-site connections…'
& venv\Scripts\python.exe -c 'from common.connections import chrome_binary; import sys; sys.exit(0 if chrome_binary() else 1)' 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Installing Google Chrome…'
    Invoke-Winget 'Google.Chrome'
    Refresh-Path
}
& venv\Scripts\python.exe -c 'from common.connections import chrome_binary; import sys; sys.exit(0 if chrome_binary() else 1)'
if ($LASTEXITCODE -ne 0) {
    Write-Error 'Chrome is unavailable. Install it from https://www.google.com/chrome/ , then retry setup.ps1.'
    exit 1
}

# ==========================================================================
# 3/5 · Connecting your AI assistant
# ==========================================================================
Write-Host '3/5 · Connecting your AI assistant'

if (-not $Provider) { $Provider = [string](Get-SavedProvider) }

if ($Provider -eq '') {
    if (Test-Command 'claude')       { $Provider = 'claude' }
    elseif (Test-Command 'kiro-cli') { $Provider = 'kiro' }
    else {
        $choice = Read-Host 'Choose your AI assistant [claude/kiro/opencode-go, default claude]'
        $Provider = if ($choice.Trim() -eq '') { 'claude' } else { $choice.Trim() }
    }
}

switch ($Provider) {
    'claude' { $binary = 'claude'   }
    'kiro'   { $binary = 'kiro-cli' }
    'opencode-go' { $binary = $null; $Provider = 'opencode-go' }
    default  { Write-Error 'Choose claude, kiro or opencode-go and run setup.ps1 again.'; exit 2 }
}

if ($binary -and -not (Test-Command $binary)) {
    switch ($Provider) {
        'claude' {
            # Windows PowerShell installer — https://code.claude.com/docs/en/setup
            Write-Host 'Installing Claude Code…'
            Invoke-Expression (Invoke-RestMethod 'https://claude.ai/install.ps1')
        }
        'kiro' {
            # Kiro CLI supports Windows (see https://kiro.dev/docs/getting-started/installation/)
            # but does not publish a one-liner PowerShell installer.
            # Download the Windows CLI installer from https://kiro.dev/downloads/ ,
            # install it, then rerun:  setup.ps1 -Provider kiro
            Write-Warning @'
kiro-cli does not publish a one-liner PowerShell installer.
Download the Windows CLI installer from https://kiro.dev/downloads/ ,
run it, then execute:  setup.ps1 -Provider kiro
'@
            exit 1
        }
    }
    Refresh-Path
    if (-not (Test-Command $binary)) {
        Write-Error "Open a new terminal, then run setup.ps1 -Provider $Provider again."
        exit 1
    }
}

if ($binary -and -not $SkipLogin) {
    if ($Provider -eq 'claude') {
        & claude auth status 2>$null
        if ($LASTEXITCODE -ne 0) { & claude auth login }
    } else {
        & kiro-cli whoami 2>$null
        if ($LASTEXITCODE -ne 0) { & kiro-cli login }
    }
}

if ($Provider -eq 'opencode-go' -and $SkipLogin) {
    & venv\Scripts\python.exe scripts\setup_defaults.py $Provider --no-prompt
} else {
    & venv\Scripts\python.exe scripts\setup_defaults.py $Provider
}
if ($LASTEXITCODE -ne 0) { throw 'setup_defaults.py failed.' }

# Install morrow.cmd in %USERPROFILE%\.local\bin via the launcher's install command.
& venv\Scripts\python.exe scripts\morrow_launcher.py install
if ($LASTEXITCODE -ne 0) { throw 'morrow install failed.' }

# Ensure %USERPROFILE%\.local\bin is on the user PATH so `morrow start` works from any directory.
$localBin = "$env:USERPROFILE\.local\bin"
$userPath  = [System.Environment]::GetEnvironmentVariable('PATH', 'User')
$pathParts = $userPath -split ';' | ForEach-Object { $_.TrimEnd('\') }
if (-not ($pathParts -contains $localBin.TrimEnd('\'))) {
    [System.Environment]::SetEnvironmentVariable('PATH', "$localBin;$userPath", 'User')
    Write-Host "Added $localBin to your user PATH. Open a new terminal to use the morrow command."
} else {
    Write-Host "morrow command installed in $localBin"
}

# ==========================================================================
# 4/5 · Building your dashboard
# ==========================================================================
Write-Host '4/5 · Building your dashboard'

if ($NoStart) {
    & npm --prefix froned-dashbord run build
    if ($LASTEXITCODE -ne 0) { throw 'Dashboard build failed.' }
}

# ==========================================================================
# 5/5 · Opening your workspace
# ==========================================================================
Write-Host '5/5 · Opening your workspace'

if (-not $NoStart) {
    if ($env:MORROW_PORT) {
        & venv\Scripts\python.exe scripts\morrow_launcher.py start --port $env:MORROW_PORT
    } else {
        & venv\Scripts\python.exe scripts\morrow_launcher.py start
    }
    if ($LASTEXITCODE -ne 0) { throw 'morrow start failed.' }
    if (-not $NoOpen) {
        $dashPort = if ($env:MORROW_PORT) { $env:MORROW_PORT } else { '8100' }
        Start-Process "http://127.0.0.1:$dashPort/#/onboarding"
    }
} else {
    Write-Host 'Installed. Start later with: morrow start'
}

Write-Host 'Finish the guided setup in your browser. Morrow will prepare answers.txt for you.'
