import base64
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Task Scheduler script")
SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "autostart.ps1"


def powershell(command):
    encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
         "-EncodedCommand", encoded],
        capture_output=True, text=True, timeout=20, check=False,
    )


def test_autostart_status_is_read_only_and_works_when_absent():
    assert SCRIPT.is_file()
    result = powershell(f"""
        $ErrorActionPreference = 'Stop'
        function Get-ScheduledTask {{ param($TaskPath) }}
        function Register-ScheduledTask {{ throw 'unexpected registration' }}
        function Unregister-ScheduledTask {{ throw 'unexpected removal' }}
        function Set-Acl {{ throw 'unexpected ACL change' }}
        function New-Item {{ throw 'unexpected file creation' }}
        & '{str(SCRIPT).replace("'", "''")}' -Status
    """)
    assert result.returncode == 0, result.stderr
    assert "not installed" in result.stdout.lower()


def test_acl_replaces_old_file_permissions_and_is_inherited(tmp_path):
    private = tmp_path / "folder with spaces"
    existing = private / "nested" / "fixture.txt"
    existing.parent.mkdir(parents=True)
    existing.write_text("fixture")
    private_ps = str(private).replace("'", "''")
    script_ps = str(SCRIPT).replace("'", "''")
    result = powershell(f"""
        $ErrorActionPreference = 'Stop'
        $ast = [Management.Automation.Language.Parser]::ParseFile('{script_ps}', [ref]$null, [ref]$null)
        $protect = $ast.Find({{ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and
            $n.Name -eq 'Protect-DataDirectory' }}, $false)
        . ([scriptblock]::Create($protect.Extent.Text))
        $path = '{private_ps}'
        $fixture = Join-Path $path 'nested\\fixture.txt'
        $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        icacls.exe $fixture /grant '*S-1-1-0:(R)' /Q
        if ($LASTEXITCODE -ne 0) {{ throw 'Could not set up old permissions' }}
        Protect-DataDirectory $path $sid
        $new = Join-Path $path 'created-later.txt'
        [IO.File]::WriteAllText($new, 'new fixture')
        foreach ($entry in @($path, (Split-Path $fixture), $fixture, $new)) {{
            $acl = Get-Acl -LiteralPath $entry
            $rules = $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])
            $identities = @($rules | ForEach-Object {{ $_.IdentityReference.Value }} | Sort-Object -Unique)
            if ($identities.Count -ne 2 -or $sid -notin $identities -or 'S-1-5-18' -notin $identities) {{
                throw 'Unexpected ACL principals'
            }}
            if ($entry -eq $path) {{
                if (-not $acl.AreAccessRulesProtected) {{ throw 'The root inherits permissions' }}
            }} elseif ($rules | Where-Object {{ -not $_.IsInherited }}) {{
                throw 'Descendant permissions should be inherited'
            }}
        }}
    """)
    assert result.returncode == 0, result.stdout + result.stderr
    assert existing.read_text() == "fixture"


def test_install_and_uninstall_use_current_user_and_quote_paths(tmp_path):
    repo = tmp_path / "repo with spaces"
    script = repo / "tools" / SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT, script)
    python = repo / ".venv" / "Scripts" / "pythonw.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    result = powershell(f"""
        $ErrorActionPreference = 'Stop'
        $repo = '{str(repo).replace("'", "''")}'
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
        $expectedTask = "homeWatch-$($identity.User.Value)"
        $calls = @{{registered=$false; removed=$false}}
        function New-ScheduledTaskAction {{ param($Execute, $WorkingDirectory, $Argument) $PSBoundParameters }}
        function New-ScheduledTaskTrigger {{ param([switch]$AtLogOn, $User) $PSBoundParameters }}
        function New-ScheduledTaskPrincipal {{ param($UserId, $LogonType, $RunLevel) $PSBoundParameters }}
        function New-ScheduledTaskSettingsSet {{
            param($MultipleInstances, $ExecutionTimeLimit, [switch]$AllowStartIfOnBatteries,
                [switch]$DontStopIfGoingOnBatteries, $RestartCount, $RestartInterval)
            $PSBoundParameters
        }}
        function Register-ScheduledTask {{
            param($TaskName, $TaskPath, $Action, $Trigger, $Principal, $Settings, [switch]$Force)
            $expectedArgs = '-m homewatch --data-dir "{{0}}\\data" --log-file "{{0}}\\data\\homewatch.log"' -f $repo
            if ($TaskName -ne $expectedTask -or $TaskPath -ne '\\' -or -not $Force -or
                $Action.Execute -ne "$repo\\.venv\\Scripts\\pythonw.exe" -or
                $Action.WorkingDirectory -ne $repo -or $Action.Argument -ne $expectedArgs -or
                -not $Trigger.AtLogOn -or $Trigger.User -ne $identity.Name -or
                $Principal.UserId -ne $identity.Name -or $Principal.LogonType -ne 'Interactive' -or
                $Principal.RunLevel -ne 'Limited' -or $Settings.MultipleInstances -ne 'IgnoreNew' -or
                $Settings.ExecutionTimeLimit -ne [TimeSpan]::Zero -or -not $Settings.AllowStartIfOnBatteries -or
                -not $Settings.DontStopIfGoingOnBatteries -or $Settings.RestartCount -lt 1 -or
                $Settings.RestartInterval -ne [TimeSpan]::FromMinutes(1)) {{ throw 'Invalid task definition' }}
            $calls.registered = $true
        }}
        function Get-ScheduledTask {{ param($TaskPath) [pscustomobject]@{{TaskName=$expectedTask}} }}
        function Unregister-ScheduledTask {{
            param($TaskName, $TaskPath, [switch]$Confirm)
            if ($TaskName -ne $expectedTask -or $TaskPath -ne '\\' -or $Confirm) {{ throw 'Invalid task removal' }}
            $calls.removed = $true
        }}
        & (Join-Path $repo 'tools\\autostart.ps1') -Install
        [IO.File]::WriteAllText((Join-Path $repo 'data\\preserve.txt'), 'fixture')
        & (Join-Path $repo 'tools\\autostart.ps1') -Uninstall
        if (-not $calls.registered -or -not $calls.removed) {{ throw 'Missing scheduler call' }}
    """)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (repo / "data" / "preserve.txt").read_text() == "fixture"
