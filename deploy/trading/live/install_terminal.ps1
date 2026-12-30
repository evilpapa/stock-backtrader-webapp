# Fresh install only, from the verified release, as the logged-in terminal user.
$ErrorActionPreference = 'Stop'
$dir = Join-Path $env:USERPROFILE 'sbw-live'
$py = Join-Path $env:USERPROFILE '.pyenv\pyenv-win\versions\3.12.10\python.exe'
$name = 'SBW-Live-ReadOnly'
$source = Join-Path $PSScriptRoot 'terminal_read.py'
if ($env:COMPUTERNAME -ne 'acer-pc' -or !(Test-Path $py) -or
    (Get-FileHash $source).Hash -ne '6039c70ecedb9d0aac2dbbfb946de07d3901949c04caad8fc3ae597b0eb6fc1b' -or
    (Test-Path $dir) -or (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)) {
    throw 'Wrong host, unexpected release or existing installation'
}
$user = [Security.Principal.WindowsIdentity]::GetCurrent()
New-Item $dir -ItemType Directory | Out-Null
icacls.exe $dir /inheritance:r /grant:r ('*' + $user.User.Value + ':(OI)(CI)F') '*S-1-5-18:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Private directory ACL failed' }
Copy-Item $source $dir
& $py -I -B (Join-Path $dir 'terminal_read.py') --bind
if ($LASTEXITCODE -ne 0) { throw 'Binding failed' }
$action = New-ScheduledTaskAction -Execute $py -Argument '-I -B terminal_read.py' -WorkingDirectory $dir
$principal = New-ScheduledTaskPrincipal -UserId $user.Name -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Settings $settings | Out-Null
