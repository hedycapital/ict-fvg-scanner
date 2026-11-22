# ICT Liquidity scan - register scheduled task (every 30 min, at :05/:35 — 30m K-line closes at :00/:30 UTC, +5min buffer)
# Unicode-safe: build paths from this script's own directory.
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$vbs = Join-Path $dir "run_scan_hidden.vbs"

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument ('"' + $vbs + '"')
# Align first fire to next half-hour boundary + 5 min (30m close at :00/:30 + HL data settle buffer)
$nextRun = (Get-Date).Date.AddHours((Get-Date).Hour)
if ((Get-Date).Minute -ge 30) { $nextRun = $nextRun.AddMinutes(35) } else { $nextRun = $nextRun.AddMinutes(5) }
$trigger = New-ScheduledTaskTrigger -Once -At $nextRun `
    -RepetitionInterval (New-TimeSpan -Minutes 30) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 8) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "ICT-FVG-Scan" `
    -Action $action -Trigger $trigger -Settings $settings `
    -Description "ICT liquidity radar (Hyperliquid HIP-3 xyz 30m, FVG + sweep, Telegram push)" -Force | Out-Null
Write-Output ("Task registered. Next run: " + $nextRun.ToString("yyyy-MM-dd HH:mm:ss"))
