# ICT day-night tasks - register (run once, together with register_task.ps1).
# 2026-12-15: day-night split restored - local owns 21:00-08:00 (night shift),
# GitHub Actions dual-cron owns 08:05-20:42 (day shift, see fvg-scan.yml).
#   ICT-KeepAwake : 21:00 daily, WakeToRun -> wakes the system, holds it awake
#                   ~11h10m until the 08:00 sleep handover (auto-expire fallback).
#   ICT-Sleep     : 08:00 daily, if user idle >= 10 min -> stop keep-awake and
#                   sleep (day handover to CI). Skips if user is active.
# NOTE: no StartWhenAvailable here on purpose - a missed sleep/wake must never
# re-fire unexpectedly. ASCII-only comments.
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$keepawake = Join-Path $dir "keepawake.ps1"
$sleep = Join-Path $dir "sleep.ps1"

# ── ICT-KeepAwake: 21:00, wake system, hold awake 11h10m ────────────────────
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $keepawake + '"')
$trigger = New-ScheduledTaskTrigger -Daily -At 21:00
$settings = New-ScheduledTaskSettingsSet -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Hours 11 -Minutes 15) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "ICT-KeepAwake" `
    -Action $action -Trigger $trigger -Settings $settings `
    -Description "ICT night-shift power guard: wake system at 21:00, hold awake 11h10m" -Force | Out-Null

# ── ICT-Sleep: 08:00, idle-guard sleep -> hand over to CI day shift ─────────
$action2 = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $sleep + '"')
$trigger2 = New-ScheduledTaskTrigger -Daily -At 08:00
$settings2 = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "ICT-Sleep" `
    -Action $action2 -Trigger $trigger2 -Settings $settings2 `
    -Description "ICT day handover: idle >=10min -> sleep (CI takes over the day shift)" -Force | Out-Null

Write-Output "Registered: ICT-KeepAwake (21:00 wake guard, 11h10m) + ICT-Sleep (08:00 idle handover)."
