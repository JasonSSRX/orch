[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Package,
    [switch]$KeepTemp
)

$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $false
Set-StrictMode -Version Latest

$script:TempRoot = $null
$script:OrchCmd = $null
$script:PythonExe = $null
$script:OriginalLocation = $null
$script:ExitCode = 0
$script:Verified = $false
$script:EnvNames = @("ORCH_HOME", "ORCH_PYTHON", "LOCALAPPDATA", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "ORCH_FLOW_DIR", "ORCH_FLOW_ROUTING", "ORCH_FLOW_ACCEPT_DIR", "ORCH_CMD")
$script:EnvBackup = @{}

function Fail([string]$Message) {
    throw [System.InvalidOperationException]::new($Message)
}

function Write-Step([string]$Message) {
    Write-Host ""
    Write-Host "== $Message ==" -ForegroundColor Cyan
}

function Write-Utf8File([string]$Path, [string]$Text) {
    $parent = Split-Path -Parent $Path
    if ($parent) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding($false)))
}

function ConvertTo-TomlString([string]$Value) {
    return '"' + $Value.Replace('\', '\\').Replace('"', '\"') + '"'
}

function Save-EnvBackup {
    foreach ($name in $script:EnvNames) {
        $script:EnvBackup[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
    }
}

function Restore-EnvBackup {
    foreach ($name in $script:EnvNames) {
        $value = $script:EnvBackup[$name]
        if ($null -eq $value) {
            [Environment]::SetEnvironmentVariable($name, $null, "Process")
        } else {
            [Environment]::SetEnvironmentVariable($name, $value, "Process")
        }
    }
}

function Remove-TempTree([string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Path) -or -not (Test-Path -LiteralPath $Path)) {
        return $true
    }
    try {
        Get-ChildItem -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue | ForEach-Object {
            if (-not $_.PSIsContainer) {
                try { $_.Attributes = [System.IO.FileAttributes]::Normal } catch {}
            }
        }
    } catch {
    }
    $lastError = $null
    try {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
    } catch {
        $lastError = $_.Exception.Message
    }
    if (Test-Path -LiteralPath $Path) {
        try {
            Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
        } catch {
            $lastError = $_.Exception.Message
        }
    }
    if (Test-Path -LiteralPath $Path) {
        if ([string]::IsNullOrWhiteSpace($lastError)) {
            $lastError = "directory still exists after Remove-Item"
        }
        Write-Host "WARNING: failed to remove temp directory: $Path ($lastError)" -ForegroundColor Yellow
        return $false
    }
    return $true
}

function Get-ObjectProperty([object]$Object, [string]$Name) {
    if ($null -eq $Object) {
        return $null
    }
    $prop = $Object.PSObject.Properties[$Name]
    if ($null -eq $prop) {
        return $null
    }
    return $prop.Value
}

function Has-ObjectProperty([object]$Object, [string]$Name) {
    if ($null -eq $Object) {
        return $false
    }
    return $null -ne $Object.PSObject.Properties[$Name]
}

function Resolve-PythonExe {
    $candidates = New-Object System.Collections.Generic.List[object]
    if (-not [string]::IsNullOrWhiteSpace($env:ORCH_PYTHON)) {
        $candidates.Add([pscustomobject]@{ Exe = $env:ORCH_PYTHON; Prefix = @() }) | Out-Null
    }
    $pythonCmd = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $pythonCmd) {
        $candidates.Add([pscustomobject]@{ Exe = $pythonCmd.Source; Prefix = @() }) | Out-Null
    }
    $pyCmd = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $pyCmd) {
        $candidates.Add([pscustomobject]@{ Exe = $pyCmd.Source; Prefix = @("-3") }) | Out-Null
    }
    $probeCode = "import sys; print(sys.executable); sys.exit(0 if sys.version_info >= (3, 11) else 1)"
    foreach ($candidate in $candidates) {
        if ([string]::IsNullOrWhiteSpace($candidate.Exe) -or -not (Test-Path -LiteralPath $candidate.Exe)) {
            continue
        }
        try {
            $probeArgs = @($candidate.Prefix) + @("-c", $probeCode)
            $out = & $candidate.Exe @probeArgs 2>$null
            $code = $LASTEXITCODE
            if ($code -ne 0) {
                continue
            }
            $lines = @($out | Where-Object { $null -ne $_ -and "$_".Trim() -ne "" })
            if ($lines.Count -eq 0) {
                continue
            }
            $resolved = "$($lines[$lines.Count - 1])".Trim()
            if ($resolved -and (Test-Path -LiteralPath $resolved -PathType Leaf)) {
                return $resolved
            }
        } catch {
            continue
        }
    }
    return $null
}

function Find-InstallRoot([string]$SearchRoot) {
    $direct = Join-Path $SearchRoot "bin\orch.cmd"
    if (Test-Path -LiteralPath $direct -PathType Leaf) {
        return (Resolve-Path -LiteralPath $SearchRoot).Path
    }
    $candidates = @(
        Get-ChildItem -LiteralPath $SearchRoot -Directory -Force -ErrorAction SilentlyContinue |
            Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName "bin\orch.cmd") -PathType Leaf }
    )
    if ($candidates.Count -ne 1) {
        Fail "package must contain one top-level directory with bin\orch.cmd (found $($candidates.Count))"
    }
    return $candidates[0].FullName
}

function Assert-PackageClean([string]$Root) {
    foreach ($name in @("orch-data", "runs", "worktrees")) {
        $dirs = @(Get-ChildItem -LiteralPath $Root -Recurse -Force -Directory -Filter $name -ErrorAction SilentlyContinue)
        if ($dirs.Count -gt 0) {
            Fail "package directory contains a generated runtime directory: $($dirs[0].FullName)"
        }
    }
    $dbs = @(Get-ChildItem -LiteralPath $Root -Recurse -Force -File -Filter "state.db" -ErrorAction SilentlyContinue)
    if ($dbs.Count -gt 0) {
        Fail "package directory contains a generated state.db: $($dbs[0].FullName)"
    }
    $pycaches = @(Get-ChildItem -LiteralPath $Root -Recurse -Force -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue)
    if ($pycaches.Count -gt 0) {
        Fail "package directory contains generated __pycache__: $($pycaches[0].FullName)"
    }
    foreach ($pattern in @("*.pyc", "*.pyo")) {
        $bytecodes = @(Get-ChildItem -LiteralPath $Root -Recurse -Force -File -Filter $pattern -ErrorAction SilentlyContinue)
        if ($bytecodes.Count -gt 0) {
            Fail "package directory contains generated bytecode file: $($bytecodes[0].FullName)"
        }
    }
}

function Remove-VerificationBytecode([string]$Root) {
    foreach ($dir in @(Get-ChildItem -LiteralPath $Root -Recurse -Force -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue)) {
        Remove-Item -LiteralPath $dir.FullName -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-Orch([string[]]$Arguments, [string]$Label) {
    $outFile = Join-Path $script:TempRoot ("orch-out-" + [Guid]::NewGuid().ToString("N") + ".txt")
    $errFile = Join-Path $script:TempRoot ("orch-err-" + [Guid]::NewGuid().ToString("N") + ".txt")
    try {
        & $script:OrchCmd @Arguments 1> $outFile 2> $errFile
        $code = $LASTEXITCODE
    } catch {
        Fail "$Label failed to launch: $($_.Exception.Message)"
    }
    $stdout = if (Test-Path -LiteralPath $outFile) {
        [System.IO.File]::ReadAllText($outFile, [System.Text.Encoding]::UTF8).Trim()
    } else {
        ""
    }
    $stderr = if (Test-Path -LiteralPath $errFile) {
        [System.IO.File]::ReadAllText($errFile, [System.Text.Encoding]::UTF8).Trim()
    } else {
        ""
    }
    Remove-Item -LiteralPath $outFile, $errFile -Force -ErrorAction SilentlyContinue
    return [pscustomobject]@{
        Label = $Label
        ExitCode = $code
        StdOut = $stdout
        StdErr = $stderr
    }
}

function ConvertFrom-OrchJson([object]$Result) {
    if ([string]::IsNullOrWhiteSpace($Result.StdOut)) {
        Fail "$($Result.Label) returned empty stdout (rc=$($Result.ExitCode), stderr=$($Result.StdErr))"
    }
    $lines = @($Result.StdOut -split "`r?`n" | Where-Object { $_.Trim() -ne "" })
    if ($lines.Count -ne 1) {
        Fail "$($Result.Label) expected one JSON object, got $($lines.Count) lines: $($Result.StdOut)"
    }
    try {
        return ($lines[0] | ConvertFrom-Json -ErrorAction Stop)
    } catch {
        Fail "$($Result.Label) returned invalid JSON: $($_.Exception.Message)"
    }
}

function Assert-OrchOk([object]$Result, [string]$Label) {
    $json = ConvertFrom-OrchJson $Result
    $ok = Get-ObjectProperty $json "ok"
    if ($Result.ExitCode -ne 0 -or $ok -ne $true) {
        Fail "$Label failed: rc=$($Result.ExitCode) stdout=$($Result.StdOut) stderr=$($Result.StdErr)"
    }
    return $json
}

function Wait-TaskTerminal([string]$TaskId, [string]$Label, [int]$TimeoutSec = 90) {
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSec)
    $lastStatus = $null
    while ([DateTime]::UtcNow -lt $deadline) {
        $result = Invoke-Orch -Arguments @("task", "status", $TaskId, "--json") -Label "$Label status"
        $status = Assert-OrchOk $result "$Label status"
        $lastStatus = [string](Get-ObjectProperty $status "status")
        if ($lastStatus -in @("done", "failed", "cancelled", "timeout")) {
            return $status
        }
        Start-Sleep -Milliseconds 200
    }
    Fail "$Label task $TaskId did not reach a terminal status within $TimeoutSec seconds (last=$lastStatus)"
}

Save-EnvBackup

try {
    $script:PythonExe = Resolve-PythonExe
    if (-not $script:PythonExe) {
        Fail "no usable Python 3.11+ interpreter found"
    }

    if ([System.IO.Path]::IsPathRooted($Package)) {
        $packagePath = [System.IO.Path]::GetFullPath($Package)
    } else {
        $packagePath = [System.IO.Path]::GetFullPath((Join-Path (Get-Location).Path $Package))
    }
    if (-not (Test-Path -LiteralPath $packagePath)) {
        Fail "package not found: $packagePath"
    }
    $isZipPackage = Test-Path -LiteralPath $packagePath -PathType Leaf
    $zipVersion = $null
    if ($isZipPackage) {
        $zipLeaf = [System.IO.Path]::GetFileName($packagePath)
        $zipVersionMatch = [System.Text.RegularExpressions.Regex]::Match(
            $zipLeaf,
            '^orch-v(.+)-win64\.zip$',
            [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
        )
        if (-not $zipVersionMatch.Success) {
            Fail "ZIP package filename must match 'orch-v<version>-win64.zip': $zipLeaf"
        }
        $zipVersion = $zipVersionMatch.Groups[1].Value
    }

    $script:TempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("orch_verify_" + [Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $script:TempRoot -Force | Out-Null

    Remove-Item Env:ORCH_HOME -ErrorAction SilentlyContinue
    Remove-Item Env:ORCH_PYTHON -ErrorAction SilentlyContinue
    Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
    Remove-Item Env:ORCH_FLOW_DIR -ErrorAction SilentlyContinue
    Remove-Item Env:ORCH_FLOW_ROUTING -ErrorAction SilentlyContinue
    Remove-Item Env:ORCH_FLOW_ACCEPT_DIR -ErrorAction SilentlyContinue
    Remove-Item Env:ORCH_CMD -ErrorAction SilentlyContinue
    $env:PYTHONDONTWRITEBYTECODE = "1"
    $localAppData = Join-Path $script:TempRoot "localappdata"
    New-Item -ItemType Directory -Path $localAppData -Force | Out-Null
    $env:LOCALAPPDATA = $localAppData

    if (-not $isZipPackage) {
        $installRoot = Find-InstallRoot $packagePath
    } else {
        $extractRoot = Join-Path $script:TempRoot "extract"
        New-Item -ItemType Directory -Path $extractRoot -Force | Out-Null
        try {
            Expand-Archive -LiteralPath $packagePath -DestinationPath $extractRoot -Force
        } catch {
            Fail "failed to extract package: $($_.Exception.Message)"
        }
        $installRoot = Find-InstallRoot $extractRoot
    }
    $script:OrchCmd = Join-Path $installRoot "bin\orch.cmd"
    if (-not (Test-Path -LiteralPath $script:OrchCmd -PathType Leaf)) {
        Fail "bin\orch.cmd not found in package: $installRoot"
    }
    $script:OriginalLocation = (Get-Location).Path
    Set-Location -LiteralPath $installRoot

    $packagedInit = Join-Path $installRoot "orch\__init__.py"
    if (-not (Test-Path -LiteralPath $packagedInit -PathType Leaf)) {
        Fail "orch\__init__.py not found in package: $packagedInit"
    }
    $packagedInitText = [System.IO.File]::ReadAllText($packagedInit, [System.Text.Encoding]::UTF8)
    $initVersionMatch = [System.Text.RegularExpressions.Regex]::Match(
        $packagedInitText,
        '__version__\s*=\s*["'']([^"'']+)["'']'
    )
    if (-not $initVersionMatch.Success) {
        Fail "could not read __version__ from packaged orch/__init__.py"
    }
    $expectedVersion = $initVersionMatch.Groups[1].Value.Trim()
    if ([string]::IsNullOrWhiteSpace($expectedVersion)) {
        Fail "packaged orch/__init__.py has empty __version__"
    }
    if ($isZipPackage -and $zipVersion -ne $expectedVersion) {
        Fail "package version mismatch: zip filename '$zipVersion' != orch/__init__.py '$expectedVersion'"
    }

    Write-Host "package: $packagePath"
    Write-Host "install root: $installRoot"
    Write-Host "python: $script:PythonExe"
    Write-Host "expected version: $expectedVersion"

    Write-Step "a. version"
    $versionResult = Invoke-Orch -Arguments @("--version") -Label "version"
    $expectedVersionOutput = "orch $expectedVersion"
    if ($versionResult.ExitCode -ne 0 -or $versionResult.StdOut.Trim() -ne $expectedVersionOutput) {
        Fail "version check failed: expected '$expectedVersionOutput', rc=$($versionResult.ExitCode) stdout=$($versionResult.StdOut) stderr=$($versionResult.StdErr)"
    }
    Write-Host $expectedVersionOutput

    Write-Step "b. doctor with default LOCALAPPDATA home"
    $doctorResult = Invoke-Orch -Arguments @("doctor", "--json") -Label "doctor"
    $doctor = Assert-OrchOk $doctorResult "doctor"
    foreach ($key in @("python", "home_writable", "sqlite", "git", "config", "agent_configs")) {
        $check = Get-ObjectProperty (Get-ObjectProperty $doctor "checks") $key
        if ($null -eq $check -or (Get-ObjectProperty $check "ok") -ne $true) {
            Fail "doctor core check failed: $key"
        }
    }
    $defaultHome = Join-Path $localAppData "orch-data"
    $stateDb = Join-Path $defaultHome "state.db"
    if (-not (Test-Path -LiteralPath $stateDb -PathType Leaf)) {
        Fail "doctor did not create default-home state.db at $stateDb"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $defaultHome "config.toml") -PathType Leaf)) {
        Fail "doctor did not create default-home config.toml"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $defaultHome "agents\mock.toml") -PathType Leaf)) {
        Fail "doctor did not create default-home agents\mock.toml"
    }
    Assert-PackageClean $installRoot
    Write-Host "doctor core checks ok; default home state.db created outside package"

    Write-Step "c. agent list defaults to mock only"
    $agentListResult = Invoke-Orch -Arguments @("agent", "list", "--json") -Label "agent list"
    $agentList = Assert-OrchOk $agentListResult "agent list"
    $agents = @(Get-ObjectProperty $agentList "agents")
    if ($agents.Count -ne 1 -or [string](Get-ObjectProperty $agents[0] "id") -ne "mock") {
        Fail "default agent list must contain only mock, got: $($agentListResult.StdOut)"
    }
    Write-Host "agents: mock"

    Write-Step "d1. packaged e2e/run_e2e.py"
    $e2eScript = Join-Path $installRoot "e2e\run_e2e.py"
    if (-not (Test-Path -LiteralPath $e2eScript -PathType Leaf)) {
        Fail "packaged e2e/run_e2e.py is missing"
    }
    $e2eOut = Join-Path $script:TempRoot "e2e.out"
    $e2eErr = Join-Path $script:TempRoot "e2e.err"
    & $script:PythonExe $e2eScript 1> $e2eOut 2> $e2eErr
    $e2eCode = $LASTEXITCODE
    $e2eText = if (Test-Path -LiteralPath $e2eOut) {
        [System.IO.File]::ReadAllText($e2eOut, [System.Text.Encoding]::UTF8).Trim()
    } else {
        ""
    }
    $e2eErrText = if (Test-Path -LiteralPath $e2eErr) {
        [System.IO.File]::ReadAllText($e2eErr, [System.Text.Encoding]::UTF8).Trim()
    } else {
        ""
    }
    if ($e2eCode -ne 0 -or $e2eText -notmatch "(?m)^E2E PASSED\s*$") {
        Fail "packaged e2e failed: rc=$e2eCode stdout=$e2eText stderr=$e2eErrText"
    }
    Write-Host $e2eText

    Write-Step "d1b. packaged orch-flow"
    $flowE2e = Join-Path $installRoot "e2e\orch_flow_e2e.py"
    if (-not (Test-Path -LiteralPath $flowE2e -PathType Leaf)) {
        Fail "packaged e2e\orch_flow_e2e.py is missing"
    }
    $flowOut = Join-Path $script:TempRoot "orch-flow-e2e.out"
    $flowErr = Join-Path $script:TempRoot "orch-flow-e2e.err"
    & $script:PythonExe $flowE2e 1> $flowOut 2> $flowErr
    $flowCode = $LASTEXITCODE
    $flowText = if (Test-Path -LiteralPath $flowOut) { [System.IO.File]::ReadAllText($flowOut, [System.Text.Encoding]::UTF8).Trim() } else { "" }
    $flowErrText = if (Test-Path -LiteralPath $flowErr) { [System.IO.File]::ReadAllText($flowErr, [System.Text.Encoding]::UTF8).Trim() } else { "" }
    if ($flowCode -ne 0 -or $flowText -notmatch "(?m)^orch-flow E2E PASSED\s*$") {
        Fail "packaged orch-flow e2e failed: rc=$flowCode stdout=$flowText stderr=$flowErrText"
    }
    $flowCmd = Join-Path $installRoot "bin\orch-flow.cmd"
    $env:ORCH_PYTHON = $script:PythonExe
    & $flowCmd --help 1> $flowOut 2> $flowErr
    if ($LASTEXITCODE -ne 0) {
        Fail "packaged bin\orch-flow.cmd --help failed: $LASTEXITCODE"
    }
    $flowProbe = & $script:PythonExe -c "import json; from orch_flow.common import default_orch_cmd, default_report_dir; print(json.dumps([default_orch_cmd(), str(default_report_dir())]))"
    if ($LASTEXITCODE -ne 0) {
        Fail "orch-flow default path probe failed"
    }
    $flowDefaults = ConvertFrom-Json -InputObject ($flowProbe -join "`n")
    if ($flowDefaults[0] -ne $script:OrchCmd -or $flowDefaults[1] -ne (Join-Path $localAppData "orch-flow\reports")) {
        Fail "orch-flow default paths mismatch: $($flowProbe -join ' ')"
    }
    Write-Host "orch-flow E2E, entry help, and default paths ok"

    Write-Step "d2. task prune entry point"
    $projectsParent = Join-Path $script:TempRoot "projects"
    New-Item -ItemType Directory -Path $projectsParent -Force | Out-Null
    $createProjectResult = Invoke-Orch -Arguments @(
        "project", "create", "--parent", $projectsParent, "--name", "prune_demo",
        "--kind", "git", "--json"
    ) -Label "prune project create"
    $createdProject = Assert-OrchOk $createProjectResult "prune project create"
    $projectId = [string](Get-ObjectProperty $createdProject "id")
    if ([string]::IsNullOrWhiteSpace($projectId)) {
        Fail "project create did not return a project id"
    }
    $prunePrompt = Join-Path $script:TempRoot "prune_prompt.md"
    Write-Utf8File $prunePrompt "MOCK_WRITE prune-demo.txt hello`nMOCK_FINAL PRUNE_DEMO_OK`n"
    $submitResult = Invoke-Orch -Arguments @(
        "task", "submit", "--project", $projectId, "--title", "prune demo",
        "--agent", "mock", "--prompt-file", $prunePrompt, "--json"
    ) -Label "prune mock submit"
    $submitted = Assert-OrchOk $submitResult "prune mock submit"
    $taskId = [string](Get-ObjectProperty $submitted "task_id")
    $taskStatus = Wait-TaskTerminal $taskId "prune mock"
    if ([string](Get-ObjectProperty $taskStatus "status") -ne "done") {
        Fail "prune mock task did not finish done: status=$((Get-ObjectProperty $taskStatus 'status'))"
    }
    $cleanupResult = Invoke-Orch -Arguments @("task", "cleanup", $taskId, "--json") -Label "task cleanup"
    $cleanup = Assert-OrchOk $cleanupResult "task cleanup"
    if ((Get-ObjectProperty $cleanup "cleaned") -ne $true) {
        Fail "task cleanup did not report cleaned=true"
    }
    $pruneResult = Invoke-Orch -Arguments @(
        "task", "prune", "--keep-latest", "0", "--older-than", "1d", "--json"
    ) -Label "task prune"
    $prune = Assert-OrchOk $pruneResult "task prune"
    if ((Get-ObjectProperty $prune "dry_run") -ne $true) {
        Fail "task prune default must be dry-run (dry_run=true)"
    }
    $policy = Get-ObjectProperty $prune "policy"
    if ($null -eq $policy) {
        Fail "task prune response is missing policy"
    }
    foreach ($field in @("candidates", "cleaned", "failed")) {
        if (-not (Has-ObjectProperty $prune $field)) {
            Fail "task prune response is missing field: $field"
        }
    }
    if ([int](Get-ObjectProperty $policy "keep_latest") -ne 0) {
        Fail "task prune policy did not reflect --keep-latest 0"
    }
    $candidateCount = @(Get-ObjectProperty $prune "candidates").Count
    Write-Host "task prune ok: dry_run=true candidates=$candidateCount"

    Write-Step "e. generic adapter with temporary fake CLI"
    $customHome = Join-Path $script:TempRoot "custom-home"
    $agentsDir = Join-Path $customHome "agents"
    New-Item -ItemType Directory -Path $agentsDir -Force | Out-Null
    $fakeScript = Join-Path $script:TempRoot "fake_agent.py"
    $fakeCode = @'
import json
import sys

MARKER = "FAKE_PROMPT_MARKER_123"
argv = sys.argv[1:]
if any(MARKER in arg for arg in argv):
    print("prompt leaked into argv", file=sys.stderr)
    sys.exit(2)
if "--version" in argv:
    print("fake-cli 1.0.0")
    sys.exit(0)

prompt = sys.stdin.read().strip()
session_id = "fake-session-001"
resumed = False
if "resume" in argv and "--session" in argv:
    index = argv.index("--session")
    if index + 1 < len(argv):
        session_id = argv[index + 1]
        resumed = True

if resumed:
    final = "FAKE_RESUMED:" + session_id + ":" + prompt
else:
    final = "FAKE_NEW:" + session_id + ":" + prompt

print(json.dumps({"type": "meta", "session": {"id": session_id}}))
print(json.dumps({"type": "result", "result": {"text": final}}))
'@
    Write-Utf8File $fakeScript $fakeCode

    $fakeToml = @'
id = "fake"
kind = "generic"
command = [__PYTHON__, __SCRIPT__]
enabled = true
capabilities = ["exec_json", "resume", "read_only", "workspace_write", "full_access"]
prompt_mode = "stdin"
args_new = ["run", "--cwd", "{cwd}", "{permission}"]
args_resume = ["resume", "--cwd", "{cwd}", "--session", "{session_id}", "{permission}"]
probe_args = ["--version"]
output_mode = "jsonl"
session_id_json = "session.id"
final_message_json = "result.text"

[permission_map]
read-only = ["--mode", "ro"]
workspace-write = ["--mode", "rw"]
full-access = ["--mode", "full"]
'@
    $fakeToml = $fakeToml.Replace("__PYTHON__", (ConvertTo-TomlString $script:PythonExe))
    $fakeToml = $fakeToml.Replace("__SCRIPT__", (ConvertTo-TomlString $fakeScript))
    Write-Utf8File (Join-Path $agentsDir "fake.toml") $fakeToml

    $env:ORCH_HOME = $customHome
    $probeResult = Invoke-Orch -Arguments @("agent", "probe", "fake", "--json") -Label "agent probe fake"
    $fakeProbe = Assert-OrchOk $probeResult "agent probe fake"
    if ((Get-ObjectProperty $fakeProbe "available") -ne $true) {
        Fail "fake agent probe is not available: $($probeResult.StdOut)"
    }
    if ([string](Get-ObjectProperty $fakeProbe "version") -notlike "fake-cli*") {
        Fail "fake agent probe returned unexpected version: $($probeResult.StdOut)"
    }

    $fakeProjectResult = Invoke-Orch -Arguments @(
        "project", "create", "--parent", $projectsParent, "--name", "fake_demo",
        "--kind", "git", "--json"
    ) -Label "fake project create"
    $fakeProject = Assert-OrchOk $fakeProjectResult "fake project create"
    $fakeProjectId = [string](Get-ObjectProperty $fakeProject "id")
    if ([string]::IsNullOrWhiteSpace($fakeProjectId)) {
        Fail "fake project create did not return a project id"
    }

    $fakePrompt = Join-Path $script:TempRoot "fake_prompt.md"
    Write-Utf8File $fakePrompt "FAKE_PROMPT_MARKER_123`nhello fake`n"
    $fakeSubmitResult = Invoke-Orch -Arguments @(
        "task", "submit", "--project", $fakeProjectId, "--title", "fake read-only",
        "--agent", "fake", "--prompt-file", $fakePrompt,
        "--permission", "read-only", "--json"
    ) -Label "fake submit"
    $fakeSubmit = Assert-OrchOk $fakeSubmitResult "fake submit"
    $fakeTaskId = [string](Get-ObjectProperty $fakeSubmit "task_id")
    $fakeStatus = Wait-TaskTerminal $fakeTaskId "fake task"
    if ([string](Get-ObjectProperty $fakeStatus "status") -ne "done") {
        Fail "fake agent task did not finish done: status=$((Get-ObjectProperty $fakeStatus 'status')) error=$((Get-ObjectProperty $fakeStatus 'error_code'))"
    }
    $fakeResultResult = Invoke-Orch -Arguments @(
        "task", "result", $fakeTaskId, "--full", "--json"
    ) -Label "fake result"
    $fakeResult = Assert-OrchOk $fakeResultResult "fake result"
    $fakeFinal = [string](Get-ObjectProperty $fakeResult "final_message")
    if ($fakeFinal -notmatch "^FAKE_NEW:fake-session-001:" -or $fakeFinal -notmatch "FAKE_PROMPT_MARKER_123") {
        Fail "fake agent result was unexpected: $fakeFinal"
    }
    $sessionId = [string](Get-ObjectProperty $fakeResult "agent_session_id")
    if ($sessionId -ne "fake-session-001") {
        Fail "fake agent session id was unexpected: $sessionId"
    }

    $fakeContinuePrompt = Join-Path $script:TempRoot "fake_continue_prompt.md"
    Write-Utf8File $fakeContinuePrompt "FAKE_CONTINUE_MARKER_456`nnext`n"
    $fakeContinueResult = Invoke-Orch -Arguments @(
        "task", "continue", $fakeTaskId, "--prompt-file", $fakeContinuePrompt, "--json"
    ) -Label "fake continue"
    $fakeContinue = Assert-OrchOk $fakeContinueResult "fake continue"
    if ([int](Get-ObjectProperty $fakeContinue "turn_no") -ne 2) {
        Fail "fake continue did not create turn 2"
    }
    $fakeStatus2 = Wait-TaskTerminal $fakeTaskId "fake continue"
    if ([string](Get-ObjectProperty $fakeStatus2 "status") -ne "done") {
        Fail "fake continue task did not finish done"
    }
    $fakeResult2Result = Invoke-Orch -Arguments @(
        "task", "result", $fakeTaskId, "--full", "--json"
    ) -Label "fake result after continue"
    $fakeResult2 = Assert-OrchOk $fakeResult2Result "fake result after continue"
    $fakeFinal2 = [string](Get-ObjectProperty $fakeResult2 "final_message")
    if ($fakeFinal2 -notmatch "^FAKE_RESUMED:fake-session-001:" -or $fakeFinal2 -notmatch "FAKE_CONTINUE_MARKER_456") {
        Fail "fake agent continue result was unexpected: $fakeFinal2"
    }
    if ([string](Get-ObjectProperty $fakeResult2 "agent_session_id") -ne $sessionId) {
        Fail "fake agent continue changed session id"
    }
    Write-Host "fake generic adapter probe/submit/result/continue ok"

    Write-Step "f. trusted local plugin adapter"
    $adaptersDir = Join-Path $customHome "adapters"
    New-Item -ItemType Directory -Path $adaptersDir -Force | Out-Null
    $pluginCode = @'
import sys

from orch.adapters.base import AgentAdapter

ADAPTER_API_VERSION = 1


class DemoPluginAdapter(AgentAdapter):
    kind = "demo_plugin"

    def map_permissions(self, permission):
        return permission

    def probe(self):
        return {"available": True, "version": "demo-plugin 0.1", "error": None}

    def build_new(self, task, turn, prompt, cwd):
        argv = [sys.executable, "-c", "import sys; print(sys.stdin.read().strip())"]
        return self._spec(argv, stdin=prompt)

    def parse_stream(self, raw_lines):
        text = "\n".join(raw_lines).strip()
        return {
            "events": [{"event": "message", "text": text}],
            "session_id": None,
            "final_message": text,
            "raw_text": text,
        }


ADAPTER_CLASS = DemoPluginAdapter
'@
    Write-Utf8File (Join-Path $adaptersDir "demo_plugin.py") $pluginCode
    $pluginToml = @'
id = "demo_plugin"
kind = "demo_plugin"
command = __PYTHON__
enabled = true
capabilities = ["exec_json", "read_only"]
'@
    $pluginToml = $pluginToml.Replace("__PYTHON__", (ConvertTo-TomlString $script:PythonExe))
    Write-Utf8File (Join-Path $agentsDir "demo_plugin.toml") $pluginToml

    $pluginProbeResult = Invoke-Orch -Arguments @(
        "agent", "probe", "demo_plugin", "--json"
    ) -Label "agent probe demo_plugin"
    $pluginProbe = Assert-OrchOk $pluginProbeResult "agent probe demo_plugin"
    if ((Get-ObjectProperty $pluginProbe "available") -ne $true) {
        Fail "plugin agent probe is not available: $($pluginProbeResult.StdOut)"
    }
    if ([string](Get-ObjectProperty $pluginProbe "version") -ne "demo-plugin 0.1") {
        Fail "plugin agent probe returned unexpected version: $($pluginProbeResult.StdOut)"
    }
    $pluginListResult = Invoke-Orch -Arguments @("agent", "list", "--json") -Label "agent list with plugin"
    $pluginList = Assert-OrchOk $pluginListResult "agent list with plugin"
    $pluginEntries = @(
        @(Get-ObjectProperty $pluginList "agents") | Where-Object {
            [string](Get-ObjectProperty $_ "id") -eq "demo_plugin"
        }
    )
    if ($pluginEntries.Count -ne 1 -or [string](Get-ObjectProperty $pluginEntries[0] "source") -ne "plugin") {
        Fail "plugin agent was not listed with source=plugin: $($pluginListResult.StdOut)"
    }
    Write-Host "plugin adapter probe/load ok"

    # Agent subprocesses run with a reduced environment that may not inherit
    # PYTHONDONTWRITEBYTECODE; remove caches generated by this verification run.
    Remove-VerificationBytecode $installRoot
    Assert-PackageClean $installRoot
    $script:Verified = $true
} catch {
    Write-Host ""
    Write-Host "VERIFY INSTALL FAILED: $($_.Exception.Message)" -ForegroundColor Red
    $script:ExitCode = 1
    $script:Verified = $false
} finally {
    if ($script:OriginalLocation) {
        Set-Location -LiteralPath $script:OriginalLocation
    }
    Restore-EnvBackup
    if ($script:TempRoot -and (Test-Path -LiteralPath $script:TempRoot)) {
        if ($KeepTemp) {
            Write-Host "Kept temp directory: $($script:TempRoot)"
        } else {
            $removed = Remove-TempTree $script:TempRoot
            if (-not $removed) {
                $script:ExitCode = 1
                $script:Verified = $false
            }
        }
    }
    if ($script:ExitCode -eq 0 -and $script:Verified) {
        Write-Host ""
        Write-Host "VERIFY INSTALL PASSED" -ForegroundColor Green
    }
}

exit $script:ExitCode
