# Registers a per-user scheduled task "KokoroMynah" that runs start-gpu.ps1
# at logon, hidden, with output appended to logs\kokoro-service.log.
#
# Usage:
#   .\install-service.ps1            register only (starts at next logon)
#   .\install-service.ps1 -Start     register and start it now
#   .\install-service.ps1 -Uninstall remove the task
#
# Status/logs:
#   Get-ScheduledTask -TaskName KokoroMynah
#   Get-Content logs\kokoro-service.log -Tail 40 -Wait

param([switch]$Start, [switch]$Uninstall)

$taskName = "KokoroMynah"
$root = $PSScriptRoot

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed scheduled task '$taskName'."
    exit 0
}

$logs = Join-Path $root "logs"
New-Item -ItemType Directory -Force $logs | Out-Null
$worker = Join-Path $root "start-gpu.ps1"
$logFile = Join-Path $logs "kokoro-service.log"

# uv lives outside the default PATH; make sure the task can find it.
$cmd = "`$env:PATH = 'C:\Users\toren\.local\bin;C:\Users\toren\AppData\Local\hermes\bin;' + `$env:PATH; Set-Location '$root'; & '$worker' *> '$logFile'"

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command $cmd"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -Force | Out-Null
Write-Host "Registered '$taskName' (runs start-gpu.ps1 at logon)."

if ($Start) {
    Start-ScheduledTask -TaskName $taskName
    Write-Host "Started. Logs: $logFile"
} else {
    Write-Host "Start it now with: Start-ScheduledTask -TaskName $taskName"
}
