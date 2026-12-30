# One session only. Windows PowerShell 5.1. Run locally after release validation.
[CmdletBinding()]
param([Parameter(Mandatory)][ValidateSet('Clock','Capture','Smoke')][string]$Mode)
$ErrorActionPreference = 'Stop'
if ($env:COMPUTERNAME -ne 'ACER-PC' -or [TimeZoneInfo]::Local.Id -ne 'China Standard Time') {throw 'host'}
$day = [datetime]::new(2026,12,31)
if ((Get-Date) -ge $day.AddHours(9).AddMinutes(26)) {throw 'expired'}
$name = 'SBW-Auction-' + $Mode + '-20261231'
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {throw 'task already exists'}
$settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 25) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$trigger = @()
if ($Mode -eq 'Clock') {
    # SYSTEM must only run inline OS commands, never scripts or data under the user profile.
    $body = @'
$ErrorActionPreference = 'Stop'
function InWindow {
    $now = Get-Date
    return ($env:COMPUTERNAME -eq 'ACER-PC' -and [TimeZoneInfo]::Local.Id -eq 'China Standard Time' -and $now.ToString('yyyyMMdd') -eq '20261231' -and $now.ToString('HHmm') -ge '0830' -and $now.ToString('HHmm') -lt '0906')
}
if (-not (InWindow)) {exit 3}
$tool = Join-Path $env:SystemRoot 'System32\w32tm.exe'
if ((Get-Service w32time).Status -ne 'Running') { Start-Service w32time }
function Healthy {
    $r = @(& $tool /query /status /verbose | Where-Object {$_.Trim()} | ForEach-Object {($_ -split ':',2)[1].Trim()})
    return ($LASTEXITCODE -eq 0 -and $r.Count -eq 16 -and $r[0] -match '^0\b' -and $r[14] -match '^0\b' -and ($r[7] -split ',')[0] -in @('ntp.aliyun.com','ntp.tencent.com','time.cloudflare.com','time.windows.com') -and [math]::Abs([double]$r[9].TrimEnd('s')) -le 0.5 -and [double]$r[15].TrimEnd('s') -le 3600)
}
if (Healthy) {exit 0}
if (-not (InWindow)) {exit 3}
& $tool /resync /rediscover
Start-Sleep -Seconds 10
if (Healthy) {exit 0}
exit 2
'@
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($body))
    $action = New-ScheduledTaskAction -Execute (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') -Argument ('-NoProfile -NonInteractive -EncodedCommand ' + $encoded)
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $trigger = 515,541 | ForEach-Object {New-ScheduledTaskTrigger -Once -At $day.AddMinutes($_)}
} else {
    $root = Join-Path $env:LOCALAPPDATA 'sbw-node'
    $version = (Get-Content -Raw (Join-Path $root 'active.txt')).Trim()
    if ($version -cnotmatch '^[0-9a-f]{64}$') {throw 'release'}
    $script = Join-Path $root ('releases/'+$version+'/deploy/trading/windows/auction_probe.py')
    $python = Join-Path $root 'venv/Scripts/pythonw.exe'
    $node = Get-ScheduledTask -TaskName 'SBW-Autonomous-Node'
    if (!(Test-Path -LiteralPath $script -PathType Leaf) -or $node.Actions[0].Execute -ne $python -or $node.Principal.LogonType -ne 'Interactive') {throw 'installation'}
    $principal = New-ScheduledTaskPrincipal -UserId $node.Principal.UserId -LogonType Interactive -RunLevel Limited
    $action = New-ScheduledTaskAction -Execute $python -Argument ('-IB "'+$script+'" '+$Mode.ToLowerInvariant()) -WorkingDirectory $root
    if ($Mode -eq 'Capture') {
        # IgnoreNew and a local OS lock keep every recovery trigger single-instance.
        $trigger = 549,553,556,559,562,564 | ForEach-Object {New-ScheduledTaskTrigger -Once -At $day.AddMinutes($_)}
        $trigger += New-ScheduledTaskTrigger -AtLogOn -User $node.Principal.UserId
        $trigger[-1].StartBoundary = '2026-12-31T09:09:00'
        $trigger[-1].EndBoundary = '2026-12-31T09:26:05'
    }
}
$params = @{TaskName=$name; Principal=$principal; Settings=$settings; Action=$action}
if ($trigger.Count) { $params.Trigger=$trigger }
Register-ScheduledTask @params | Out-Null
$job = Get-ScheduledTask -TaskName $name
$info = Get-ScheduledTaskInfo -TaskName $name
if ($job.Actions[0].Arguments -cne $action.Arguments -or $job.Triggers.Count -ne $trigger.Count -or !$job.Settings.Enabled) {throw 'task mismatch'}
[pscustomobject]@{name=$name;next=[string]$info.NextRunTime;logon=[string]$job.Principal.LogonType;level=[string]$job.Principal.RunLevel;wake=$job.Settings.WakeToRun;enabled=$job.Settings.Enabled; triggers=@($job.Triggers | ForEach-Object {$_.StartBoundary})} | ConvertTo-Json -Compress
