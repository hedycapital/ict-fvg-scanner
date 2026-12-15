# ICT Liquidity scan - register scheduled task (night window only: 21:05 -> 08:00 next day, every 30 min at :05/:35)
# Daily trigger at 21:05 + 30min repetition bounded by duration 10h55m (window ends 08:00 next day).
# PS 5.1 workaround: -Daily has no usable -RepetitionInterval parameter -> build the
# repetition on a throwaway -Once trigger and transplant its Repetition CIM object.
# Self-healing: if re-registered DURING an active night window, the daily instance for
# tonight is already consumed -> an extra one-shot trigger anchors the remaining slots.
# The Once trigger expires naturally at window end; no cleanup needed.
# Day-night handover: local owns 21:00-08:00 (KeepAwake wakes at 21:00, Sleep hands over
# at 08:00), GitHub Actions dual-cron owns 08:05-20:42 (see .github/workflows/fvg-scan.yml).
# ASCII-only comments.
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$vbs = Join-Path $dir "run_scan_hidden.vbs"

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument ('"' + $vbs + '"')

# 30min repetition, window 21:05 -> 08:00 next day (10h55m -> last fire 07:35)
$rep = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 30) `
    -RepetitionDuration (New-TimeSpan -Hours 10 -Minutes 55)
$trigger = New-ScheduledTaskTrigger -Daily -At 21:05
$trigger.Repetition = $rep.Repetition

# ── tonight rescue: re-registering during the active window drops tonight's slots ──
# Window spans midnight: "in-window" = evening (>=21:05, end next 07:55) OR
# early morning (<07:55, end same-day 07:55). Daytime re-register adds NO rescue
# (CI owns the day; a stray local trigger would double-scan and duplicate pushes).
$now = Get-Date
$morningEnd = $now.Date.AddHours(7).AddMinutes(55)
if ($now -lt $morningEnd) {
    $inWindow = $true
    $windowEnd = $morningEnd
} else {
    $inWindow = ($now.Date.AddHours(21).AddMinutes(5) -le $now)
    $windowEnd = $now.Date.AddDays(1).AddHours(7).AddMinutes(55)
}
# next :05/:35 slot (30m close :00/:30 + 5min buffer)
$next = $now.Date.AddHours($now.Hour)
if ($now.Minute -lt 5) { $next = $next.AddMinutes(5) }
elseif ($now.Minute -lt 35) { $next = $next.AddMinutes(35) }
else { $next = $next.AddHours(1).AddMinutes(5) }

if ($inWindow -and ($next -lt $windowEnd)) {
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
    -Description "ICT liquidity radar night shift (21:05-08:00 daily, FVG + sweep, Telegram push; wakes system via keep-awake task)" -Force | Out-Null
Write-Output ("Task registered. Night window 21:05-08:00 daily. " + (Get-ScheduledTaskInfo -TaskName "ICT-FVG-Scan").NextRunTime.ToString("yyyy-MM-dd HH:mm:ss"))
