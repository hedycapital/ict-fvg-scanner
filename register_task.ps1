# ICT Liquidity scan - register scheduled task (24/7 intermittent wake: every 30 min at :05/:35).
# 2026-12-15 (v3): GitHub schedule proven unusable twice - v1 measured ~1 success/day
# (84 runs), v2 dual-cron pushed 4 consecutive slots with zero triggers (registration
# delay to next UTC hour + load-shed). Day-shift push must be reliable -> local takes
# 24/7 via WakeToRun intermittent wake: machine sleeps most of the day, wakes ~2min
# per slot for scan+push, falls back asleep (Windows wake-timer idle timeout).
#   - Single -Once trigger + 30min unlimited repetition (omit -RepetitionDuration);
#   - StartBoundary aligned to next :05/:35 -> re-register is gap-free by design;
#   - Sleep-missed slots -> StartWhenAvailable wakes & catch-up runs + scanner
#     --catchup-hours 1 clamp guards backlog bombing (prefer-duplicate-over-miss).
# Companions: register_daynight.ps1 registers ICT-KeepAwake (21:00 wake guard holds
# the night shift awake; expires 08:10) + ICT-Sleep (08:00 idle handover to day
# sleeping). fvg-scan.yml keeps workflow_dispatch only (manual dry-run diagnostics;
# real CI runs would duplicate pushes - state caches are independent).
# ASCII-only comments.
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$vbs = Join-Path $dir "run_scan_hidden.vbs"

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument ('"' + $vbs + '"')

# next :05/:35 slot (30m close :00/:30 + 5min buffer) = repetition anchor
$now = Get-Date
$start = $now.Date.AddHours($now.Hour)
if ($now.Minute -lt 5) { $start = $start.AddMinutes(5) }
elseif ($now.Minute -lt 35) { $start = $start.AddMinutes(35) }
else { $start = $start.AddHours(1).AddMinutes(5) }

# 30min unlimited repetition (no -RepetitionDuration = indefinite; PS 5.1 compatible)
$trigger = New-ScheduledTaskTrigger -Once -At $start `
    -RepetitionInterval (New-TimeSpan -Minutes 30)

$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 8) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "ICT-FVG-Scan" `
    -Action $action -Trigger $trigger -Settings $settings `
    -Description "ICT liquidity radar 24/7 intermittent wake (every 30 min at :05/:35, FVG + sweep, Telegram push; catch-up clamp guards sleep gaps)" -Force | Out-Null
Write-Output ("Task registered. 24/7 intermittent wake, every 30 min from " + $start.ToString("yyyy-MM-dd HH:mm") + ". NextRun: " + (Get-ScheduledTaskInfo -TaskName "ICT-FVG-Scan").NextRunTime.ToString("yyyy-MM-dd HH:mm:ss"))
