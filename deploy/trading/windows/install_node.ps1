<#
.SYNOPSIS
    Install or roll back a verified Windows autonomous trading node release into %LOCALAPPDATA%\sbw-node.
.DESCRIPTION
    Windows PowerShell 5.1 compatible installer for acer-pc autonomous nodes.
    - Strictly scoped to %LOCALAPPDATA%\sbw-node with restricted NTFS ACL (current user, SYSTEM, Administrators).
    - Verifies host name, fixed local IPv4, pre-provisioned isolated venv, bundle absolute path, and SHA-256.
    - Refuses running upgrades and refuses overwriting a task owned by another user or pointing elsewhere.
    - Supports same-bundle reinstall and rollback without deleting state, public, private, or STOP markers.
    - Registers restricted interactive logon task SBW-Autonomous-Node without starting the node.
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('acer')]
    [string]$HostId,

    [Parameter(Mandatory = $true)]
    [ValidateNotNullOrEmpty()]
    [string]$Bundle,

    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[0-9a-fA-F]{64}$')]
    [string]$Sha256
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$TaskName = 'SBW-Autonomous-Node'
$HostSpec = @{
    acer = @{ Hostname = 'acer-pc'; Ip = '192.168.0.200' }
}

function Assert-NotReparsePoint {
    param([Parameter(Mandatory = $true)][string]$LiteralPath)
    if (Test-Path -LiteralPath $LiteralPath) {
        $item = Get-Item -LiteralPath $LiteralPath -Force
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw ("Refusing reparse point / symlink path: " + $LiteralPath)
        }
    }
}

function Set-PrivateAcl {
    param(
        [Parameter(Mandatory = $true)][string]$DirectoryPath,
        [Parameter(Mandatory = $true)][string]$CurrentUser
    )
    Assert-NotReparsePoint -LiteralPath $DirectoryPath
    $out = & C:\Windows\System32\icacls.exe $DirectoryPath /inheritance:r /grant:r "${CurrentUser}:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw ("icacls failed on " + $DirectoryPath + ": " + (($out | Out-String).Trim()))
    }
}

function Test-SameLocalUser {
    param(
        [string]$TaskUserId,
        [string]$CurrentFullName,
        [string]$CurrentShortName
    )
    if ([string]::IsNullOrWhiteSpace($TaskUserId)) {
        return $false
    }
    $norm = $TaskUserId.Trim()
    return ($norm.Equals($CurrentFullName, [System.StringComparison]::OrdinalIgnoreCase) -or
            $norm.Equals($CurrentShortName, [System.StringComparison]::OrdinalIgnoreCase))
}

function Test-NoReparsePointsUnder {
    param([Parameter(Mandatory = $true)][string]$RootPath)
    $items = Get-ChildItem -LiteralPath $RootPath -Recurse -Force -ErrorAction Stop
    foreach ($it in $items) {
        if (($it.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw ("Extracted archive contains forbidden reparse point: " + $it.FullName)
        }
    }
}

# 1. Verify current user & host identity (hostname + fixed local IPv4)
$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$CurrentShortUser = $env:USERNAME
if ([string]::IsNullOrWhiteSpace($CurrentUser) -or [string]::IsNullOrWhiteSpace($CurrentShortUser)) {
    throw 'Cannot determine current Windows user identity.'
}

$expected = $HostSpec[$HostId]
$actualHost = [System.Net.Dns]::GetHostName()
if (-not $actualHost.Equals($expected.Hostname, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw ("Host mismatch: expected " + $expected.Hostname + " for HostId=" + $HostId + ", got " + $actualHost)
}

$localIps = @()
try {
    $localIps = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop | Select-Object -ExpandProperty IPAddress)
} catch {
    $localIps = @([System.Net.Dns]::GetHostAddresses($actualHost) |
        Where-Object { $_.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork } |
        ForEach-Object { $_.IPAddressToString })
}
if (-not ($localIps -contains $expected.Ip)) {
    throw ("Fixed IPv4 mismatch: expected " + $expected.Ip + " on " + $actualHost)
}

# 2. Validate Bundle path (absolute zip) and SHA-256
if (-not ($Bundle -match '^[A-Za-z]:\\') -or -not [System.IO.Path]::IsPathRooted($Bundle)) {
    throw ("Bundle must be an absolute drive-rooted path: " + $Bundle)
}
if (-not $Bundle.EndsWith('.zip', [System.StringComparison]::OrdinalIgnoreCase)) {
    throw ("Bundle must be a .zip file: " + $Bundle)
}
if (-not (Test-Path -LiteralPath $Bundle -PathType Leaf)) {
    throw ("Bundle file not found: " + $Bundle)
}
Assert-NotReparsePoint -LiteralPath $Bundle
$BundleFullPath = (Get-Item -LiteralPath $Bundle).FullName

$Hash = $Sha256.ToLowerInvariant()
$ActualHash = (Get-FileHash -LiteralPath $BundleFullPath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($ActualHash -ne $Hash) {
    throw ("Bundle SHA-256 mismatch: expected " + $Hash + ", got " + $ActualHash)
}

# 3. Validate target root %LOCALAPPDATA%\sbw-node and pre-provisioned isolated venv
if ([string]::IsNullOrWhiteSpace($env:LOCALAPPDATA) -or -not [System.IO.Path]::IsPathRooted($env:LOCALAPPDATA)) {
    throw 'LOCALAPPDATA environment variable is missing or invalid.'
}
Assert-NotReparsePoint -LiteralPath $env:LOCALAPPDATA

$NodeRoot = Join-Path $env:LOCALAPPDATA 'sbw-node'
Assert-NotReparsePoint -LiteralPath $NodeRoot
if (-not (Test-Path -LiteralPath $NodeRoot -PathType Container)) {
    New-Item -ItemType Directory -Path $NodeRoot | Out-Null
}
Set-PrivateAcl -DirectoryPath $NodeRoot -CurrentUser $CurrentUser

$VenvDir = Join-Path $NodeRoot 'venv'
$VenvPy = Join-Path $VenvDir 'Scripts\python.exe'
$TaskPy = Join-Path $VenvDir 'Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $TaskPy -PathType Leaf)) { throw 'Missing pythonw' }
$VenvCfg = Join-Path $VenvDir 'pyvenv.cfg'
Assert-NotReparsePoint -LiteralPath $VenvDir
Assert-NotReparsePoint -LiteralPath $VenvPy
if (-not (Test-Path -LiteralPath $VenvPy -PathType Leaf) -or -not (Test-Path -LiteralPath $VenvCfg -PathType Leaf)) {
    throw ("Pre-provisioned isolated venv not found at " + $VenvPy)
}

$ReleasesDir = Join-Path $NodeRoot 'releases'
$StateDir = Join-Path $NodeRoot 'state'
$PublicDir = Join-Path $NodeRoot 'public'
$PrivateDir = Join-Path $NodeRoot 'private'
foreach ($sub in @($ReleasesDir, $StateDir, $PublicDir, $PrivateDir)) {
    Assert-NotReparsePoint -LiteralPath $sub
    if (-not (Test-Path -LiteralPath $sub -PathType Container)) {
        New-Item -ItemType Directory -Path $sub | Out-Null
    }
    Set-PrivateAcl -DirectoryPath $sub -CurrentUser $CurrentUser
}

# 4. Refuse overwriting someone else's task & refuse upgrade while node is running
$existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -ne $existingTask) {
    if ($existingTask.State -eq 'Running') {
        throw ("Refusing upgrade while scheduled task " + $TaskName + " is Running.")
    }
    if (-not (Test-SameLocalUser -TaskUserId $existingTask.Principal.UserId -CurrentFullName $CurrentUser -CurrentShortName $CurrentShortUser)) {
        throw ("Refusing to overwrite task " + $TaskName + " owned by another principal: " + $existingTask.Principal.UserId)
    }
    if ($existingTask.Actions.Count -ne 1) {
        throw ("Refusing to overwrite task " + $TaskName + " with unexpected action count.")
    }
    $act0 = $existingTask.Actions[0]
    $execMatch = ($null -ne $act0.Execute) -and $act0.Execute.Trim().Equals($TaskPy, [System.StringComparison]::OrdinalIgnoreCase)
    $cwdMatch = ($null -ne $act0.WorkingDirectory) -and $act0.WorkingDirectory.Trim().TrimEnd('\').Equals($NodeRoot.TrimEnd('\'), [System.StringComparison]::OrdinalIgnoreCase)
    $argsMatch = ($null -ne $act0.Arguments) -and ($act0.Arguments -match 'deploy\\trading\\windows\\autonomous\.py')
    if (-not ($execMatch -and $cwdMatch -and $argsMatch)) {
        throw ("Refusing to overwrite unrelated task " + $TaskName + " (action/workdir mismatch).")
    }
}

$runningNode = @(Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue | Where-Object {
    ($null -ne $_.CommandLine) -and
    ($_.CommandLine -match 'sbw-node') -and
    ($_.CommandLine -match 'autonomous\.py')
})
if ($runningNode.Count -gt 0) {
    $pids = ($runningNode | ForEach-Object { $_.ProcessId }) -join ','
    throw ("Refusing upgrade while autonomous node process is running (PIDs: " + $pids + ").")
}

# 5. Extract release into new releases\<sha256> (or verify existing release for reinstall / rollback)
$ReleaseDir = Join-Path $ReleasesDir $Hash
$EntryRel = 'deploy\trading\windows\autonomous.py'
$EntryScript = Join-Path $ReleaseDir $EntryRel
$ReleaseMarker = Join-Path $ReleaseDir '.release-sha256'
$ReusedExisting = $false

if (Test-Path -LiteralPath $ReleaseDir) {
    Assert-NotReparsePoint -LiteralPath $ReleaseDir
    if (-not (Test-Path -LiteralPath $ReleaseDir -PathType Container)) {
        throw ("Release path exists and is not a directory: " + $ReleaseDir)
    }
    if (-not (Test-Path -LiteralPath $EntryScript -PathType Leaf)) {
        throw ("Existing release directory is incomplete (missing " + $EntryRel + "): " + $ReleaseDir)
    }
    if (Test-Path -LiteralPath $ReleaseMarker -PathType Leaf) {
        $marked = (Get-Content -LiteralPath $ReleaseMarker -Raw).Trim().ToLowerInvariant()
        if ($marked -ne $Hash) {
            throw ("Existing release marker mismatch in " + $ReleaseDir)
        }
    }
    Test-NoReparsePointsUnder -RootPath $ReleaseDir
    & $VenvPy -IB -c 'import pathlib,sys,zipfile; z=zipfile.ZipFile(sys.argv[1]); p=pathlib.Path(sys.argv[2]); sys.exit(int(any((p/n).read_bytes()!=z.read(n) for n in z.namelist())))' $BundleFullPath $ReleaseDir
    if ($LASTEXITCODE -ne 0) { throw 'Existing release changed' }
    $ReusedExisting = $true
} else {
    $StageDir = Join-Path $ReleasesDir ('.staging-' + $Hash.Substring(0, 12) + '-' + $PID)
    if (Test-Path -LiteralPath $StageDir) {
        throw 'Staging path already exists'
    }
    try {
        $prevOmp = $env:OMP_NUM_THREADS
        $env:OMP_NUM_THREADS = '1'
        & $VenvPy -IB -m zipfile -e $BundleFullPath $StageDir
        $zipRc = $LASTEXITCODE
        if ($null -eq $prevOmp) { Remove-Item Env:OMP_NUM_THREADS -ErrorAction SilentlyContinue } else { $env:OMP_NUM_THREADS = $prevOmp }
        if ($zipRc -ne 0) {
            throw ("zipfile extraction failed with exit code " + $zipRc)
        }
        Test-NoReparsePointsUnder -RootPath $StageDir
        $StageEntry = Join-Path $StageDir $EntryRel
        if (-not (Test-Path -LiteralPath $StageEntry -PathType Leaf)) {
            throw ("Extracted bundle missing required entrypoint: " + $EntryRel)
        }
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText((Join-Path $StageDir '.release-sha256'), ($Hash + "`n"), $utf8NoBom)
        Move-Item -LiteralPath $StageDir -Destination $ReleaseDir
    } catch {
        if (Test-Path -LiteralPath $StageDir) {
            Remove-Item -LiteralPath $StageDir -Recurse -Force -ErrorAction SilentlyContinue
        }
        throw
    }
    Set-PrivateAcl -DirectoryPath $ReleaseDir -CurrentUser $CurrentUser
}

# 6. Atomically activate active.txt (single line lowercase 64-char hash; preserve state/public/private/STOP)
$ActiveFile = Join-Path $NodeRoot 'active.txt'
Assert-NotReparsePoint -LiteralPath $ActiveFile
$PreviousHash = ''
if (Test-Path -LiteralPath $ActiveFile -PathType Leaf) {
    $PreviousHash = (Get-Content -LiteralPath $ActiveFile -Raw).Trim().ToLowerInvariant()
}

# 7. Register restricted interactive logon Scheduled Task SBW-Autonomous-Node (do NOT start)
$TaskArgs = '-IB "' + $EntryScript + '" serve --host ' + $HostId
$action = New-ScheduledTaskAction -Execute $TaskPy -Argument $TaskArgs -WorkingDirectory $NodeRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
$principal = New-ScheduledTaskPrincipal -UserId $CurrentUser -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)
$settings.AllowDemandStart = $true
$settings.WakeToRun = $false
$settings.StartWhenAvailable = $false

$desc = "Windows autonomous trading node (" + $HostId + ", restricted interactive logon, release " + $Hash.Substring(0, 12) + ")"
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description $desc -Force | Out-Null

$ActiveTmp = Join-Path $NodeRoot ('.active.tmp.' + $PID)
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($ActiveTmp, ($Hash + "`n"), $utf8NoBom)
if (Test-Path -LiteralPath $ActiveFile -PathType Leaf) {
    [System.IO.File]::Replace($ActiveTmp, $ActiveFile, ($ActiveFile + '.previous'))
} else {
    [System.IO.File]::Move($ActiveTmp, $ActiveFile)
}

$ActiveLines = @(Get-Content -LiteralPath $ActiveFile)
if ($ActiveLines.Count -ne 1 -or $ActiveLines[0] -cne $Hash) {
    throw 'active.txt readback verification failed.'
}

$regTask = Get-ScheduledTask -TaskName $TaskName
$stopRootExists = Test-Path -LiteralPath (Join-Path $NodeRoot 'STOP') -PathType Leaf
$stopStateExists = Test-Path -LiteralPath (Join-Path $StateDir 'STOP') -PathType Leaf

$summary = [PSCustomObject]@{
    ok = $true
    host_id = $HostId
    hostname = $actualHost
    node_root = $NodeRoot
    release_sha256 = $Hash
    previous_sha256 = $PreviousHash
    reused_existing_release = $ReusedExisting
    active_txt_verified = $true
    task_name = $TaskName
    task_state = [string]$regTask.State
    task_logon_type = [string]$regTask.Principal.LogonType
    task_run_level = [string]$regTask.Principal.RunLevel
    task_started_by_installer = $false
    stop_root_preserved = $stopRootExists
    stop_state_preserved = $stopStateExists
}
$summary | ConvertTo-Json -Compress
