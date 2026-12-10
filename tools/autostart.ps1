[CmdletBinding(DefaultParameterSetName = 'Status')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Install')][switch]$Install,
    [Parameter(Mandatory, ParameterSetName = 'Uninstall')][switch]$Uninstall,
    [Parameter(Mandatory, ParameterSetName = 'Status')][switch]$Status
)

$ErrorActionPreference = 'Stop'

function Protect-DataDirectory($Path, $UserSid) {
    $systemSid = 'S-1-5-18'
    $allowedOwners = @($UserSid, $systemSid)
    $root = [IO.Directory]::CreateDirectory($Path)
    $pending = [Collections.Generic.Stack[IO.FileSystemInfo]]::new()
    $pending.Push($root)
    while ($pending.Count) {
        $item = $pending.Pop()
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'Cannot protect a data directory that contains a symbolic link or junction.'
        }
        $acl = Get-Acl -LiteralPath $item.FullName
        if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin $allowedOwners) {
            throw 'The data directory and its contents must be owned by the current user or SYSTEM.'
        }
        if ($item -is [IO.DirectoryInfo]) {
            foreach ($child in $item.EnumerateFileSystemInfos()) { $pending.Push($child) }
        }
    }

    # Replace the root DACL atomically, including any pre-existing explicit entries.
    $acl = Get-Acl -LiteralPath $Path
    $acl.SetSecurityDescriptorSddlForm("D:P(A;OICI;FA;;;$UserSid)(A;OICI;FA;;;$systemSid)", 'Access')
    Set-Acl -LiteralPath $Path -AclObject $acl

    if (Get-ChildItem -LiteralPath $Path -Force | Select-Object -First 1) {
        icacls.exe (Join-Path $Path '*') /reset /T /L /Q
        if ($LASTEXITCODE -ne 0) { throw 'Could not reset permissions on existing data files.' }
    }
    icacls.exe $Path /verify /Q
    if ($LASTEXITCODE -ne 0) { throw 'Could not verify permissions on the data directory.' }
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$userSid = $identity.User.Value
$taskName = "homeWatch-$userSid"
$taskPath = '\'

if ($Install) {
    $repo = Split-Path -Parent $PSScriptRoot
    $python = Join-Path $repo '.venv\Scripts\pythonw.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'Create the project .venv before installing autostart.'
    }
    $data = Join-Path $repo 'data'
    $log = Join-Path $data 'homewatch.log'
    Protect-DataDirectory $data $userSid

    $action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $repo `
        -Argument ('-m homewatch --data-dir "{0}" --log-file "{1}"' -f $data, $log)
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
    $principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Action $action -Trigger $trigger `
        -Principal $principal -Settings $settings -Force | Out-Null
    Write-Output 'homeWatch autostart installed for the current user.'
    return
}

$task = Get-ScheduledTask -TaskPath $taskPath | Where-Object TaskName -eq $taskName
if (-not $task) {
    Write-Output 'homeWatch autostart is not installed for the current user.'
} elseif ($Uninstall) {
    Unregister-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Confirm:$false
    Write-Output 'homeWatch autostart removed for the current user.'
} else {
    Write-Output "homeWatch autostart is installed. State: $($task.State)."
}
