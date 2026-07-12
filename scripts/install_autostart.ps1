[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $PSScriptRoot
$PythonExe = Join-Path $ProjectDir "venv\Scripts\python.exe"
$PythonwExe = Join-Path $ProjectDir "venv\Scripts\pythonw.exe"
$NssmCandidates = @(
    (Join-Path $ProjectDir "tools\nssm.exe")
)
$NssmExe = $NssmCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1

$ServiceName = "YQRemote"
$AgentTaskName = "YQRemote_Agent"
$FirewallRuleName = "YQRemote FastAPI (Private Wi-Fi)"
$TailscaleFirewallRuleName = "YQRemote FastAPI (Tailscale)"
$LogsDir = Join-Path $ProjectDir "logs"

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

if (-not (Test-Path -LiteralPath $PythonExe)) {
    throw "Python virtual environment not found: $PythonExe. Create venv and install requirements first."
}
if (-not (Test-Path -LiteralPath $PythonwExe)) {
    throw "pythonw.exe not found: $PythonwExe"
}
if (-not $NssmExe) {
    throw "nssm.exe not found. Put a trusted copy in '$ProjectDir\tools\nssm.exe'."
}

New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null

Write-Host "[1/6] Removing legacy console autostart task..."
# Older installations used a scheduled task named YQRemote that ran
# cmd.exe -> activate.bat -> python main.py. It opened a console window and
# also conflicts with the Windows service on TCP port 8000.
cmd.exe /c 'schtasks.exe /End /TN "\YQRemote" >NUL 2>NUL'
cmd.exe /c 'schtasks.exe /Delete /TN "\YQRemote" /F >NUL 2>NUL'
Start-Sleep -Seconds 2

Write-Host "[2/6] Checking FastAPI import..."
Push-Location $ProjectDir
try {
    & $PythonExe -c "from main import app; assert app is not None; print('FastAPI app: main:app')"
} finally {
    Pop-Location
}
if ($LASTEXITCODE -ne 0) {
    throw "Cannot import main:app with $PythonExe"
}

Write-Host "[3/6] Installing NSSM service '$ServiceName'..."
& $NssmExe stop $ServiceName | Out-Null
& $NssmExe remove $ServiceName confirm | Out-Null

& $NssmExe install $ServiceName $PythonExe | Out-Null
& $NssmExe set $ServiceName AppDirectory $ProjectDir | Out-Null
& $NssmExe set $ServiceName AppParameters "-m uvicorn main:app --host 0.0.0.0 --port 8000 --log-level warning --no-access-log" | Out-Null
& $NssmExe set $ServiceName DisplayName "YQRemote FastAPI Server" | Out-Null
& $NssmExe set $ServiceName Description "YQRemote local Wi-Fi web server" | Out-Null
& $NssmExe set $ServiceName Start SERVICE_DELAYED_AUTO_START | Out-Null
& $NssmExe set $ServiceName AppExit Default Restart | Out-Null
& $NssmExe set $ServiceName AppRestartDelay 5000 | Out-Null
& $NssmExe set $ServiceName AppStdout (Join-Path $LogsDir "out.log") | Out-Null
& $NssmExe set $ServiceName AppStderr (Join-Path $LogsDir "err.log") | Out-Null
& $NssmExe set $ServiceName AppRotateFiles 1 | Out-Null
& $NssmExe set $ServiceName AppRotateOnline 1 | Out-Null
& $NssmExe set $ServiceName AppRotateBytes 10485760 | Out-Null
& $NssmExe set $ServiceName AppEnvironmentExtra "PYTHONUNBUFFERED=1" | Out-Null

Write-Host "[4/6] Installing hidden user agent task '$AgentTaskName'..."
$UserId = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$Action = New-ScheduledTaskAction `
    -Execute $PythonwExe `
    -Argument "`"$ProjectDir\agent\agent.py`"" `
    -WorkingDirectory $ProjectDir
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
$Principal = New-ScheduledTaskPrincipal `
    -UserId $UserId `
    -LogonType Interactive `
    -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 10 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries

Unregister-ScheduledTask -TaskName $AgentTaskName -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask `
    -TaskName $AgentTaskName `
    -Description "YQRemote interactive Windows agent (hidden)" `
    -Action $Action `
    -Trigger $Trigger `
    -Principal $Principal `
    -Settings $Settings `
    -Force | Out-Null

Write-Host "[5/6] Opening TCP port 8000 for Private Wi-Fi and Tailscale only..."
Remove-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue
Remove-NetFirewallRule -DisplayName $TailscaleFirewallRuleName -ErrorAction SilentlyContinue
New-NetFirewallRule `
    -DisplayName $FirewallRuleName `
    -Direction Inbound `
    -Action Allow `
    -Protocol TCP `
    -LocalPort 8000 `
    -Profile Private `
    -RemoteAddress LocalSubnet | Out-Null
New-NetFirewallRule `
    -DisplayName $TailscaleFirewallRuleName `
    -Direction Inbound `
    -Action Allow `
    -Protocol TCP `
    -LocalPort 8000 `
    -Profile Any `
    -RemoteAddress "100.64.0.0/10" | Out-Null

Write-Host "[6/6] Starting backend and agent..."
& $NssmExe start $ServiceName | Out-Null
Start-ScheduledTask -TaskName $AgentTaskName
Start-Sleep -Seconds 3

$service = Get-Service -Name $ServiceName
$port = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue
if ($service.Status -ne "Running") {
    throw "Service '$ServiceName' is not running. Check '$LogsDir\err.log'."
}
if (-not $port) {
    Write-Warning "Service is running, but port 8000 is not listening yet. Check logs in '$LogsDir'."
}

Write-Host ""
Write-Host "YQRemote autostart installed." -ForegroundColor Green
Write-Host "Service: $($service.Status)"
Write-Host "Local URL: http://localhost:8000"
Write-Host "Phone URL: http://<PC-Wi-Fi-IP>:8000"
