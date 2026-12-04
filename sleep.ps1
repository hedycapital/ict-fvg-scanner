# ICT day-shift sleep: at 08:00, if the user has been idle for >= 10 minutes,
# stop the keep-awake task and put the system to sleep (GitHub Actions takes over).
# If the user is active, skip (protect against cutting off morning work); the
# keep-awake block auto-expires at ~08:10 and the power plan reclaims idle sleep.
# ASCII-only comments (ANSI-safe).
$idleMin = 10
$limitMs = $idleMin * 60 * 1000

Add-Type -Namespace Win32 -Name IdleCheck -MemberDefinition '
[DllImport("user32.dll")] public static extern bool GetLastInputInfo(ref LASTINPUTINFO plii);
[StructLayout(LayoutKind.Sequential)] public struct LASTINPUTINFO { public uint cbSize; public uint dwTime; }'

$info = New-Object Win32.IdleCheck+LASTINPUTINFO
$info.cbSize = [System.Runtime.InteropServices.Marshal]::SizeOf($info)
[Win32.IdleCheck]::GetLastInputInfo([ref]$info) | Out-Null
# Unsigned delta: safe across the 32-bit tick wrap-around
$idleMs = ([Environment]::TickCount - $info.dwTime) -band 0x7FFFFFFF

if ($idleMs -lt $limitMs) {
    Write-Output ("User active (idle {0:n1} min) - skip sleep." -f ($idleMs / 60000))
    exit 0
}

# Stop the keep-awake task first so it does not fight the sleep
schtasks /end /tn "ICT-KeepAwake" 2>$null | Out-Null

Add-Type -Namespace Win32 -Name Suspend -MemberDefinition '
[DllImport("powrprof.dll")] public static extern bool SetSuspendState(bool hibernate, bool forceCritical, bool disableWakeEvent);'
Write-Output ("User idle {0:n1} min - sleeping now." -f ($idleMs / 60000))
[Win32.Suspend]::SetSuspendState($false, $false, $false) | Out-Null
