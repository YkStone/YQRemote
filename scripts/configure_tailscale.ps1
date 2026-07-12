[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$RuleName = "YQRemote FastAPI (Tailscale)"
$ProjectDir = Split-Path -Parent $PSScriptRoot
$NssmCandidates = @(
    (Join-Path $ProjectDir "tools\nssm.exe")
)
$NssmExe = $NssmCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1

function Test-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if (-not (Test-Administrator)) {
    $arguments = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", "`"$PSCommandPath`""
    )
    $process = Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList $arguments -Wait -PassThru
    exit $process.ExitCode
}

Remove-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
New-NetFirewallRule `
    -DisplayName $RuleName `
    -Direction Inbound `
    -Action Allow `
    -Protocol TCP `
    -LocalPort 8000 `
    -Profile Any `
    -RemoteAddress "100.64.0.0/10" | Out-Null

if ($NssmExe) {
    & $NssmExe set "YQRemote" AppParameters "-m uvicorn main:app --host 0.0.0.0 --port 8000 --log-level warning --no-access-log" | Out-Null
}

Restart-Service -Name "YQRemote"
Write-Host "Tailscale access enabled for 100.64.0.0/10 only." -ForegroundColor Green
