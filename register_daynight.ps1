# ICT day-night shift - register wake/sleep tasks (run once, together with register_task.ps1).
#   ICT-KeepAwake : 20:00 daily, WakeToRun -> wakes the system, holds it awake ~12h (night shift).
#   ICT-Sleep     : 08:00 daily -> user-idle guard, stop keep-awake, sleep (day shift -> CI).
# Scan task itself: register_task.ps1 (ICT-FVG-Scan, 20:05-08:00 window, also WakeToRun).
# NOTE: no StartWhenAvailable here on purpose - a missed sleep/wake must never re-fire
# during the day (would sleep the machine while the user is working). ASCII-only comments.
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$keepawake = Join-Path $dir "keepawake.ps1"
$sleep = Join-Path $dir "sleep.ps1"

# ── ICT-KeepAwake: 20:00, wake system, hold awake 12h10m ────────────────────
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $keepawake + '"')
$trigger = New-ScheduledTaskTrigger -Daily -At 20:00
$settings = New-ScheduledTaskSettingsSet -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Hours 12 -Minutes 15) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "ICT-KeepAwake" `
    -Action $action -Trigger $trigger -Settings $settings `
    -Description "ICT night shift: wake system at 20:00 and hold awake until ICT-Sleep ends it at 08:00" -Force | Out-Null

# ── ICT-Sleep: 08:00, idle guard -> sleep ───────────────────────────────────
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $sleep + '"')
$trigger = New-ScheduledTaskTrigger -Daily -At 08:00
$settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "ICT-Sleep" `
    -Action $action -Trigger $trigger -Settings $settings `
    -Description "ICT day shift: at 08:00 sleep the system (idle >= 10min guard) to hand over to GitHub Actions" -Force | Out-Null

Write-Output "Day-night tasks registered: ICT-KeepAwake (20:00 wake) + ICT-Sleep (08:00 sleep)."
