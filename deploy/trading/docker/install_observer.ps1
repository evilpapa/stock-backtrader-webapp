# User-scoped observer. No stored Windows password and no external notification service.
$ErrorActionPreference = 'Stop'
$name = 'SBW-Drill-Observer'
$homeDir = Join-Path $env:USERPROFILE 'sbw-observer'
$python = (uv python find 3.14 --offline).Trim()
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Python 3.14 required' }
$script = Join-Path $homeDir 'drill_observer.py'
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) { throw 'Observer already installed' }
& $python -I -B $script probe
if ($LASTEXITCODE -ne 0) { throw 'Publisher unavailable' }
$action = New-ScheduledTaskAction -Execute $python -Argument ('-I -B "' + $script + '" watch') -WorkingDirectory $homeDir
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType S4U -RunLevel Limited
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal
Start-ScheduledTask -TaskName $name
