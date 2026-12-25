<#
.SYNOPSIS
  Keep the local Ollama API actually serving on 11434, across reboots.

.WHY
  On 2026-09-23 the whole local lane was dark on WhoArt: the tray process
  `ollama app` (PID 5796) was running, so every process-based check said Ollama
  was fine, but nothing was listening on 11434. /api/tags threw WebException,
  `coach check` reported ollama:false, and two separate agent sessions each
  burned time concluding "local models are unavailable" and reaching for a paid
  cloud route -- which Rule 0.3 forbids.

  The lesson is the invariant this script enforces: A RUNNING TRAY PROCESS IS NOT
  EVIDENCE THE API IS UP. Probe the port, never the process name.

.NOTES
  Idempotent and safe to run on a schedule. Takes no action when the API answers.
  Exits non-zero only when it tried to start the server and the port still did
  not come up, or when the install is broken -- so a scheduled-task "last result"
  of 0 genuinely means healthy (or an installer is mid-run and the guard stood down).

  Two more invariants, from the 2026-12-25 outage on WhoArt:
  1. NEVER START OLLAMA WHILE ITS INSTALLER IS RUNNING. A silent auto-update
     could not replace ollama.exe because a fresh copy had been started mid-install;
     it aborted, rolled back, and left the install without lib\ollama.
  2. /api/tags ANSWERING IS NOT PROOF INFERENCE WORKS. After that rollback the API
     listed every model while each call failed with "llama-server binary not
     found". The guard logged OK for half an hour. It now checks the runner
     folder and exits 5 when it is missing or empty.
#>
[CmdletBinding()]
param(
    [int]    $Port         = 11434,
    [int]    $TimeoutSec   = 4,
    [int]    $StartWaitSec = 30,
    [string] $LogPath      = "$env:USERPROFILE\.nougen\ollama_guard.log",
    [string] $InstallDir   = '',
    [switch] $DryRun,
    [switch] $Quiet
)

$ErrorActionPreference = 'Stop'

function Write-Log {
    param([string]$Level, [string]$Message)
    # Store UTC (fleet convention); render Eastern for operator when read back.
    $line = '{0} [{1}] {2}' -f (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'), $Level, $Message
    try {
        $dir = Split-Path -Parent $LogPath
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
        Add-Content -Path $LogPath -Value $line -Encoding utf8
    } catch { }
    if (-not $Quiet) { Write-Output $line }
}

function Test-OllamaApi {
    # The ONLY honest health check: a real HTTP response from the API.
    # Not Get-Process, not Test-NetConnection alone -- a listening socket that
    # never answers would still fail every real caller.
    try {
        $r = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/tags" -TimeoutSec $TimeoutSec
        return @{ Up = $true; Models = @($r.models).Count }
    } catch {
        return @{ Up = $false; Models = 0 }
    }
}

function Get-OllamaExe {
    $cmd = Get-Command ollama -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($p in @(
        "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe",
        "$env:ProgramFiles\Ollama\ollama.exe"
    )) { if (Test-Path $p) { return $p } }
    return $null
}

function Get-OllamaInstaller {
    # Inno Setup runs as OllamaSetup.exe plus a child OllamaSetup.tmp.
    return @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Name -like 'OllamaSetup*' })
}

function Test-OllamaRunners {
    # True when the install folder still has its runner libraries. A rolled-back
    # update leaves <install>\lib with no "ollama" folder (or an empty one).
    param([string]$Dir)
    if (-not $Dir -or -not (Test-Path $Dir)) { return $true }   # unknown layout: do not guess
    $lib = Join-Path $Dir 'lib\ollama'
    if (-not (Test-Path $lib)) { return $false }
    return [bool](Get-ChildItem -Path $lib -Recurse -File -ErrorAction SilentlyContinue | Select-Object -First 1)
}

$exe = Get-OllamaExe
if (-not $InstallDir -and $exe) { $InstallDir = Split-Path -Parent $exe }

$probe = Test-OllamaApi
if ($probe.Up) {
    if ((Get-OllamaInstaller).Count -eq 0 -and -not (Test-OllamaRunners -Dir $InstallDir)) {
        Write-Log 'FAIL' "api answers on $Port but runner folder is missing or empty: $InstallDir\lib\ollama. Every model call will fail. Re-run OllamaSetup.exe."
        exit 5
    }
    Write-Log 'OK' "api healthy on $Port ($($probe.Models) models); no action"
    exit 0
}

$installer = Get-OllamaInstaller
if ($installer.Count -gt 0) {
    Write-Log 'WAIT' "api DOWN on $Port but an Ollama installer is running (PID $(($installer | ForEach-Object { $_.Id }) -join ',')); standing down so it can replace ollama.exe"
    exit 0
}

if (-not $exe) {
    Write-Log 'FAIL' 'ollama.exe not found -- cannot start. Is Ollama installed?'
    exit 2
}

if ($DryRun) {
    Write-Log 'DRYRUN' "api DOWN on $Port; would start: $exe serve"
    exit 0
}

Write-Log 'WARN' "api DOWN on $Port (tray process presence is irrelevant); starting: $exe serve"
try {
    Start-Process -FilePath $exe -ArgumentList 'serve' -WindowStyle Hidden
} catch {
    Write-Log 'FAIL' "start threw: $($_.Exception.Message)"
    exit 3
}

$deadline = (Get-Date).AddSeconds($StartWaitSec)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 700
    $probe = Test-OllamaApi
    if ($probe.Up) {
        Write-Log 'RECOVERED' "api up on $Port ($($probe.Models) models)"
        exit 0
    }
}

Write-Log 'FAIL' "started serve but api did not answer on $Port within ${StartWaitSec}s"
exit 4
