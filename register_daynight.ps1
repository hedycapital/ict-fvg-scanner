# ICT day-night tasks - register (run once, together with register_task.ps1).
# 2026-12-14: LOCAL TAKES OVER 24/7 (GitHub schedule dropped most triggers, see
# register_task.ps1). ICT-Sleep is RETIRED - no more 08:00 sleep handover to CI;
# daytime coverage comes from ICT-FVG-Scan running 24/7. Machine may still sleep
# per Windows power plan when idle; StartWhenAvailable + catch-up clamp make up
# missed slots (prefer-duplicate-over-miss).
#   ICT-KeepAwake : 20:00 daily, WakeToRun -> wakes the system, holds it awake
#                   ~12h (night-shift power guard, unchanged).
# NOTE: no StartWhenAvailable here on purpose - a missed sleep/wake must never
# re-fire unexpectedly. ASCII-only comments.
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$keepawake = Join-Path $dir "keepawake.ps1"

# ── ICT-KeepAwake: 20:00, wake system, hold awake 12h10m ────────────────────
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $keepawake + '"')
$trigger = New-ScheduledTaskTrigger -Daily -At 20:00
$settings = New-ScheduledTaskSettingsSet -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Hours 12 -Minutes 15) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "ICT-KeepAwake" `
    -Action $action -Trigger $trigger -Settings $settings `
    -Description "ICT night-shift power guard: wake system at 20:00, hold awake 12h10m" -Force | Out-Null

# ── ICT-Sleep retired: unregister if still present ──────────────────────────
if (Get-ScheduledTask -TaskName "ICT-Sleep" -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName "ICT-Sleep" -Confirm:$false
    Write-Output "ICT-Sleep retired (24/7 local coverage; no 08:00 sleep handover)."
}

Write-Output "Registered: ICT-KeepAwake (20:00 wake guard). ICT-Sleep retired."
