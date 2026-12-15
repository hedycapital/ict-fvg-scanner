# ICT keep-awake: hold the system awake during the night shift (21:00 -> ~08:10 next day).
# Launched by scheduled task ICT-KeepAwake with WakeToRun: firing at 21:00 wakes the
# system from sleep, then SetThreadExecutionState(ES_CONTINUOUS|ES_SYSTEM_REQUIRED)
# suppresses idle sleep until the day-shift ICT-Sleep task ends this task at 08:00.
# If ICT-Sleep is missed (e.g. system already asleep), the block auto-expires and the
# power plan reclaims control. ASCII-only comments (ANSI-safe).
Add-Type -Namespace Win32 -Name KernelPower -MemberDefinition '
[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint esFlags);'

$ES_CONTINUOUS       = 0x80000000
$ES_SYSTEM_REQUIRED  = 0x00000001

# Hold awake for 11h10m (21:00 -> 08:10; covers 08:00 sleep task; auto-expire is the fallback path)
[Win32.KernelPower]::SetThreadExecutionState($ES_CONTINUOUS -bor $ES_SYSTEM_REQUIRED) | Out-Null
Start-Sleep -Seconds ((11 * 3600) + (10 * 60))
[Win32.KernelPower]::SetThreadExecutionState($ES_CONTINUOUS) | Out-Null
