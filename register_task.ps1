# ICT Liquidity scan - register scheduled task (24/7: every 30 min, unlimited repetition)
# 2026-12-14起 本地全天接管：GitHub Actions schedule 实测每天仅成功 ~1 次（其余被
# GitHub 高负载丢弃/延迟），"CI 白班"从未真正运行 -> 白天班移交本地，CI 退役为
# workflow_dispatch 手动诊断兜底（见 .github/workflows/fvg-scan.yml）。
# 实现：单个 -Once 触发器 + 30min 无限重复（省略 -RepetitionDuration = 无限期）。
#   - StartBoundary 对齐到下一个 :05/:35（错开整点 K 线收盘瞬间拉数）；
#   - 重注册断档自愈不再需要：StartBoundary 恒为未来下一槽，天然无断档；
#   - 机器睡眠错过槽位 -> StartWhenAvailable 唤醒补跑 + scanner --catchup-hours 1
#     钳制防积压轰炸（宁重勿漏）。
# 配套：register_daynight.ps1 仅注册 ICT-KeepAwake（20:00 唤醒兜底）；
#   ICT-Sleep 已退役（全天接管后不再 08:00 睡眠移交）。ASCII-only comments.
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
    -Description "ICT liquidity radar 24/7 (every 30 min at :05/:35, FVG + sweep, Telegram push; catch-up clamp guards sleep gaps)" -Force | Out-Null
Write-Output ("Task registered. 24/7 window, every 30 min from " + $start.ToString("yyyy-MM-dd HH:mm") + ". NextRun: " + (Get-ScheduledTaskInfo -TaskName "ICT-FVG-Scan").NextRunTime.ToString("yyyy-MM-dd HH:mm:ss"))
