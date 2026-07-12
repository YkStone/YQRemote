[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet("status", "start", "stop", "restart")]
    [string]$Command
)

$ErrorActionPreference = "Stop"
$ServiceName = "YQRemote"
$AgentTaskName = "YQRemote_Agent"

function Test-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if ($Command -ne "status" -and -not (Test-Administrator)) {
    $arguments = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", "`"$PSCommandPath`"",
        $Command
    )
    $process = Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList $arguments -Wait -PassThru
    exit $process.ExitCode
}

switch ($Command) {
    "start" {
        Start-Service -Name $ServiceName
        Start-ScheduledTask -TaskName $AgentTaskName -ErrorAction SilentlyContinue
    }
    "stop" {
        Stop-ScheduledTask -TaskName $AgentTaskName -ErrorAction SilentlyContinue
        Stop-Service -Name $ServiceName
    }
    "restart" {
        Stop-ScheduledTask -TaskName $AgentTaskName -ErrorAction SilentlyContinue
        Restart-Service -Name $ServiceName
        Start-ScheduledTask -TaskName $AgentTaskName -ErrorAction SilentlyContinue
    }
    "status" {
        $service = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
        $task = Get-ScheduledTask -TaskName $AgentTaskName -ErrorAction SilentlyContinue
        $listener = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue

        [pscustomobject]@{
            Service = if ($service) { $service.Status } else { "Not installed" }
            AgentTask = if ($task) { $task.State } else { "Not installed" }
            Port8000 = if ($listener) { "Listening" } else { "Not listening" }
        } | Format-List
    }
}
