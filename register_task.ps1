# ICT Liquidity scan - register scheduled task (night window only: 20:05 -> 08:00 next day, every 30 min at :05/:35)
# Daily trigger at 20:05 + 30min repetition bounded by duration 11h55m (window ends 08:00 next day).
# PS 5.1 workaround: -Daily has no usable -RepetitionInterval parameter -> build the
# repetition on a throwaway -Once trigger and transplant its Repetition CIM object.
# Self-healing: if re-registered DURING an active night window, the daily instance for
# tonight is already consumed -> an extra one-shot trigger anchors the remaining slots
# (00:05-07:35). The Once trigger expires naturally at window end; no cleanup needed.
# Day-night handover: local owns 20:00-08:00, GitHub Actions cron owns 08:00-20:00.
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$vbs = Join-Path $dir "run_scan_hidden.vbs"

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument ('"' + $vbs + '"')

# 30min repetition, window 20:05 -> 08:00 next day (11h55m -> last fire 07:35)
$rep = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 30) `
    -RepetitionDuration (New-TimeSpan -Hours 11 -Minutes 55)
$trigger = New-ScheduledTaskTrigger -Daily -At 20:05
$trigger.Repetition = $rep.Repetition

# ── tonight rescue: re-registering during the active window drops tonight's slots ──
$now = Get-Date
$windowEnd = $now.Date.AddDays(1).AddHours(7).AddMinutes(55)   # next 07:55 (duration bound)
# next :05/:35 slot (30m close :00/:30 + 5min buffer)
$next = $now.Date.AddHours($now.Hour)
if ($now.Minute -lt 5) { $next = $next.AddMinutes(5) }
elseif ($now.Minute -lt 35) { $next = $next.AddMinutes(35) }
else { $next = $next.AddHours(1).AddMinutes(5) }

if ($next -lt $windowEnd) {
    $rescue = New-ScheduledTaskTrigger -Once -At $next `
        -RepetitionInterval (New-TimeSpan -Minutes 30) `
        -RepetitionDuration (New-TimeSpan -Start $next -End $windowEnd)
    $triggers = @($trigger, $rescue)
    Write-Output ("Tonight rescue trigger added: " + $next.ToString("HH:mm") + " -> 07:55")
} else {
    $triggers = @($trigger)
}

$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 8) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "ICT-FVG-Scan" `
    -Action $action -Trigger $triggers -Settings $settings `
    -Description "ICT liquidity radar night shift (20:05-08:00 daily, FVG + sweep, Telegram push; wakes system via keep-awake task)" -Force | Out-Null
Write-Output ("Task registered. Night window 20:05-08:00 daily. " + (Get-ScheduledTaskInfo -TaskName "ICT-FVG-Scan").NextRunTime.ToString("yyyy-MM-dd HH:mm:ss"))
