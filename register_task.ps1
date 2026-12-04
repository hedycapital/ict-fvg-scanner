# ICT Liquidity scan - register scheduled task (night window only: 20:05 -> 08:00 next day, every 30 min at :05/:35)
# Day-night handover: local task owns 20:00-08:00, GitHub Actions cron owns 08:00-20:00 (see fvg-scan.yml).
# Unicode-safe: build paths from this script's own directory. ASCII-only comments (ANSI-safe).
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$vbs = Join-Path $dir "run_scan_hidden.vbs"

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument ('"' + $vbs + '"')
# First fire: next 20:05 (30m K-line close 20:00 + 5min data settle buffer)
$nextRun = (Get-Date).Date.AddHours(20).AddMinutes(5)
if ((Get-Date) -ge $nextRun) { $nextRun = $nextRun.AddDays(1) }
# Repetition window ends 08:00 next day (11h55m) -> last fire 07:35, then ICT-Sleep takes over at 08:00
$trigger = New-ScheduledTaskTrigger -Once -At $nextRun `
    -RepetitionInterval (New-TimeSpan -Minutes 30) `
    -RepetitionDuration (New-TimeSpan -Hours 11 -Minutes 55)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 8) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "ICT-FVG-Scan" `
    -Action $action -Trigger $trigger -Settings $settings `
    -Description "ICT liquidity radar night shift (20:05-08:00, FVG + sweep, Telegram push; wakes system via keep-awake task)" -Force | Out-Null
Write-Output ("Task registered. Night window 20:05-08:00. First run: " + $nextRun.ToString("yyyy-MM-dd HH:mm:ss"))
