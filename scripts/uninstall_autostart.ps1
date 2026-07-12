[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $PSScriptRoot
$ServiceName = "YQRemote"
$AgentTaskName = "YQRemote_Agent"
$FirewallRuleName = "YQRemote FastAPI (Private Wi-Fi)"
$TailscaleFirewallRuleName = "YQRemote FastAPI (Tailscale)"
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

Stop-ScheduledTask -TaskName $AgentTaskName -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName $AgentTaskName -Confirm:$false -ErrorAction SilentlyContinue

if ($NssmExe) {
    & $NssmExe stop $ServiceName | Out-Null
    & $NssmExe remove $ServiceName confirm | Out-Null
} else {
    Stop-Service -Name $ServiceName -Force -ErrorAction SilentlyContinue
    sc.exe delete $ServiceName | Out-Null
}

Remove-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue
Remove-NetFirewallRule -DisplayName $TailscaleFirewallRuleName -ErrorAction SilentlyContinue
Write-Host "YQRemote autostart removed." -ForegroundColor Green
