[CmdletBinding()]
param(
    [string]$Version = "0.2.7",
    [string]$OutDir = "",
    [switch]$NoHash
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$script:StagingRoot = $null
$script:ExitCode = 0

function Throw-ReleaseError([string]$Message) {
    throw [System.InvalidOperationException]::new($Message)
}

function Test-BlockedRelativePath([string]$RelPath) {
    $native = ($RelPath -replace '/', '\').TrimStart('\')
    $segments = @($native -split '\\' | Where-Object { $_ -ne "" })
    foreach ($segment in $segments) {
        if ($script:BlockedSegments -contains $segment) {
            return $true
        }
    }
    $name = if ($segments.Count -gt 0) { $segments[$segments.Count - 1] } else { "" }
    foreach ($pattern in $script:BlockedNamePatterns) {
        if ($name -match $pattern) {
            return $true
        }
    }
    return $false
}

function Copy-ReleaseFile([string]$SourcePath, [string]$RepoRoot, [string]$DestRoot) {
    $fullSource = [System.IO.Path]::GetFullPath($SourcePath)
    $rel = ($fullSource.Substring($RepoRoot.Length) -replace '^[\\/]+', '')
    if (Test-BlockedRelativePath $rel) {
        return $false
    }
    $dest = Join-Path $DestRoot ($rel -replace '/', '\')
    $destParent = Split-Path -Parent $dest
    if ($destParent) {
        New-Item -ItemType Directory -Path $destParent -Force | Out-Null
    }
    [System.IO.File]::Copy($fullSource, $dest, $true)
    return $true
}

try {
    $repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
    $initPath = Join-Path $repoRoot "orch\__init__.py"
    if (-not (Test-Path -LiteralPath $initPath -PathType Leaf)) {
        Throw-ReleaseError "missing orch/__init__.py; cannot determine code version"
    }
    $initText = [System.IO.File]::ReadAllText($initPath, [System.Text.Encoding]::UTF8)
    $versionMatch = [System.Text.RegularExpressions.Regex]::Match(
        $initText,
        '__version__\s*=\s*["'']([^"'']+)["'']'
    )
    if (-not $versionMatch.Success) {
        Throw-ReleaseError "could not read __version__ from orch/__init__.py"
    }
    $codeVersion = $versionMatch.Groups[1].Value.Trim()
    if ([string]::IsNullOrWhiteSpace($codeVersion) -or $codeVersion -notmatch '^[0-9A-Za-z][0-9A-Za-z._-]*$') {
        Throw-ReleaseError "invalid __version__ in orch/__init__.py: '$codeVersion'"
    }
    if ($PSBoundParameters.ContainsKey("Version")) {
        if ([string]::IsNullOrWhiteSpace($Version) -or $Version -notmatch '^[0-9A-Za-z][0-9A-Za-z._-]*$') {
            Throw-ReleaseError "invalid -Version '$Version'; use letters, digits, '.', '_' or '-'"
        }
        if ($Version -ne $codeVersion) {
            Throw-ReleaseError "version mismatch: -Version '$Version' does not match orch/__init__.py __version__ '$codeVersion'"
        }
    } else {
        $Version = $codeVersion
    }

    if ([string]::IsNullOrWhiteSpace($OutDir)) {
        $outDirPath = Join-Path $repoRoot "dist"
    } elseif ([System.IO.Path]::IsPathRooted($OutDir)) {
        $outDirPath = [System.IO.Path]::GetFullPath($OutDir)
    } else {
        $outDirPath = [System.IO.Path]::GetFullPath((Join-Path (Get-Location).Path $OutDir))
    }

    $packageName = "orch-v$Version"
    $zipName = "$packageName-win64.zip"
    $zipPath = Join-Path $outDirPath $zipName
    $sumsPath = Join-Path $outDirPath "SHA256SUMS"

    $dirWhitelist = @(
        "bin", "orch", "tests", "e2e", "scripts", "docs", "examples", "prompts",
        ".githooks", ".github", "orch_flow"
    )
    $fileWhitelist = @(
        "LICENSE", "README.md", "CONTRIBUTING.md", "SECURITY.md", "CHANGELOG.md",
        "pyproject.toml", "project_guard.json", "VISION.md", "AGENTS.md", ".gitignore",
        "CLAUDE.md", "routing.toml"
    )
    $requiredFiles = @(
        "LICENSE", "README.md", "CONTRIBUTING.md", "SECURITY.md", "CHANGELOG.md",
        "pyproject.toml", "project_guard.json", "VISION.md", "AGENTS.md", ".gitignore",
        "CLAUDE.md",
        "bin\orch.cmd", "orch\__init__.py", "docs\ADAPTERS.md",
        "docs\MAIN_AGENT.md", "prompts\mainagent-bootstrap.md",
        "examples\agents\codex.toml", "examples\agents\generic.toml",
        "examples\agents\claude.toml", "examples\agents\workbuddy.toml",
        "e2e\run_e2e.py", "e2e\e2e_support.py", "scripts\check.ps1", "scripts\build_release.ps1",
        "scripts\verify_install.ps1", ".githooks\pre-commit",
        ".github\workflows\ci.yml", ".github\workflows\release.yml",
        "tests\test_portability.py", "tests\test_repo_guards.py",
        "scripts\run_tests_parallel.py", "prompts\task-context-packet.md",
        "tests\test_run_tests_parallel.py", "tests\test_mainagent_prompt_contract.py",
        "bin\orch-flow.cmd", "routing.toml", "docs\ORCH_FLOW.md", "e2e\orch_flow_e2e.py",
        "orch_flow\__init__.py", "orch_flow\__main__.py", "orch_flow\cli.py", "orch_flow\common.py",
        "orch_flow\land.py", "orch_flow\precheck.py", "orch_flow\review.py", "orch_flow\router.py",
        "tests\orch_flow_support.py", "tests\test_orch_flow_cli.py", "tests\test_orch_flow_common.py",
        "tests\test_orch_flow_e2e.py", "tests\test_orch_flow_guards.py", "tests\test_orch_flow_land.py",
        "tests\test_orch_flow_land_selfguard.py", "tests\test_orch_flow_precheck.py",
        "tests\test_orch_flow_review.py", "tests\test_orch_flow_router.py"
    )

    $script:BlockedSegments = @(
        ".git", "dist", "orch-data", ".orch-data", "secrets", ".ssh", ".aws",
        ("_" + "handoff"), ("_" + "backup"),
        "__pycache__", ".pytest_cache", ".venv", "venv", "runs", "worktrees",
        "runtime", "artifacts", "logs"
    )
    $script:BlockedNamePatterns = @(
        '^state\.db(?:-.*)?$',
        '^\.env(?:\..*)?$',
        '\.(?:pyc|pyo|key|pem|p12|pfx|token|secret)$',
        '^(?:id_rsa|id_ed25519|credentials?)(?:\..*)?$',
        '^key(?:\.[^.]+)?$',
        '(?:^|[._-])(?:token|secret|password|credential)(?:[._-]|$)',
        '(?:^|[._-])(?:api[_-]?key|apikey|access[_-]?key|private[_-]?key|ssh[_-]?key|key)(?:[._-]|$)'
    )

    $script:StagingRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("orch_release_" + [Guid]::NewGuid().ToString("N"))
    $packageDir = Join-Path $script:StagingRoot $packageName
    New-Item -ItemType Directory -Path $packageDir -Force | Out-Null

    $copied = New-Object System.Collections.Generic.List[string]

    foreach ($dir in $dirWhitelist) {
        $sourceDir = Join-Path $repoRoot $dir
        if (-not (Test-Path -LiteralPath $sourceDir -PathType Container)) {
            Throw-ReleaseError "required whitelist directory is missing: $dir"
        }
        $files = @(Get-ChildItem -LiteralPath $sourceDir -Recurse -Force -File -ErrorAction Stop)
        foreach ($file in $files) {
            if (Copy-ReleaseFile $file.FullName $repoRoot $packageDir) {
                $rel = ($file.FullName.Substring($repoRoot.Length) -replace '^[\\/]+', '')
                $copied.Add($rel) | Out-Null
            }
        }
    }

    foreach ($file in $fileWhitelist) {
        $sourcePath = Join-Path $repoRoot $file
        if (-not (Test-Path -LiteralPath $sourcePath -PathType Leaf)) {
            Throw-ReleaseError "required whitelist file is missing: $file"
        }
        if (Copy-ReleaseFile $sourcePath $repoRoot $packageDir) {
            $copied.Add($file) | Out-Null
        } else {
            Throw-ReleaseError "required whitelist file was blocked by exclusion rules: $file"
        }
    }

    foreach ($required in $requiredFiles) {
        $requiredPath = Join-Path $packageDir $required
        if (-not (Test-Path -LiteralPath $requiredPath -PathType Leaf)) {
            Throw-ReleaseError "staged package is missing required file: $required"
        }
    }

    $blockedTokens = @(
        ("E:" + "\" + "Doubao"),
        ("E:" + "/" + "Doubao"),
        ("_" + "handoff"),
        ("@" + "qq.com"),
        ("skills" + "\" + "orch"),
        ("skills" + "/" + "orch"),
        ("_" + "backup")
    )
    $scanHits = New-Object System.Collections.Generic.List[string]
    $stagedFiles = @(Get-ChildItem -LiteralPath $packageDir -Recurse -Force -File -ErrorAction Stop)
    foreach ($stagedFile in $stagedFiles) {
        $rel = ($stagedFile.FullName.Substring($packageDir.Length) -replace '^[\\/]+', '')
        $relSlash = $rel -replace '\\', '/'
        $blockedOnPath = Test-BlockedRelativePath $rel
        if ($blockedOnPath) {
            $scanHits.Add("$rel (blocked path)") | Out-Null
        }
        $pathTokenHit = $false
        for ($i = 0; $i -lt $blockedTokens.Count; $i++) {
            $token = $blockedTokens[$i]
            if (
                $rel.IndexOf($token, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 -or
                $relSlash.IndexOf($token, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
            ) {
                $scanHits.Add("$rel (sensitive path pattern $($i + 1))") | Out-Null
                $pathTokenHit = $true
                break
            }
        }
        if ($blockedOnPath -or $pathTokenHit) {
            continue
        }
        $text = [System.IO.File]::ReadAllText($stagedFile.FullName, [System.Text.Encoding]::UTF8)
        for ($i = 0; $i -lt $blockedTokens.Count; $i++) {
            if ($text.IndexOf($blockedTokens[$i], [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
                $scanHits.Add("$rel (sensitive content pattern $($i + 1))") | Out-Null
                break
            }
        }
    }
    if ($scanHits.Count -gt 0) {
        Throw-ReleaseError ("sensitive path/content scan failed:`n  " + ($scanHits -join "`n  "))
    }

    if (-not (Test-Path -LiteralPath $outDirPath -PathType Container)) {
        New-Item -ItemType Directory -Path $outDirPath -Force | Out-Null
    }
    $tempZipPath = Join-Path $script:StagingRoot $zipName
    if (Test-Path -LiteralPath $tempZipPath) {
        Remove-Item -LiteralPath $tempZipPath -Force
    }

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::CreateFromDirectory(
        $packageDir,
        $tempZipPath,
        [System.IO.Compression.CompressionLevel]::Optimal,
        $true
    )

    if (Test-Path -LiteralPath $zipPath) {
        Remove-Item -LiteralPath $zipPath -Force -ErrorAction SilentlyContinue
    }
    [System.IO.File]::Copy($tempZipPath, $zipPath, $true)

    $zip = [System.IO.Compression.ZipFile]::OpenRead($zipPath)
    try {
        $entryNames = @($zip.Entries | ForEach-Object { ($_.FullName -replace '\\', '/') })
    } finally {
        $zip.Dispose()
    }
    if ($entryNames.Count -eq 0) {
        Throw-ReleaseError "generated zip has no entries"
    }
    foreach ($entry in $entryNames) {
        if (-not $entry.StartsWith("$packageName/", [System.StringComparison]::Ordinal)) {
            Throw-ReleaseError "zip entry is outside top-level directory '$packageName/': $entry"
        }
        $entryRel = $entry.Substring($packageName.Length + 1)
        if ($entryRel -and (Test-BlockedRelativePath $entryRel)) {
            Throw-ReleaseError "zip contains blocked path: $entry"
        }
    }
    foreach ($expected in @(
        "$packageName/bin/orch.cmd",
        "$packageName/orch/__init__.py",
        "$packageName/LICENSE",
        "$packageName/README.md",
        "$packageName/e2e/run_e2e.py",
        "$packageName/e2e/e2e_support.py",
        "$packageName/examples/agents/workbuddy.toml",
        "$packageName/scripts/verify_install.ps1",
        "$packageName/scripts/run_tests_parallel.py",
        "$packageName/prompts/task-context-packet.md",
        "$packageName/tests/test_run_tests_parallel.py",
        "$packageName/tests/test_mainagent_prompt_contract.py",
        "$packageName/bin/orch-flow.cmd",
        "$packageName/routing.toml",
        "$packageName/docs/ORCH_FLOW.md",
        "$packageName/e2e/orch_flow_e2e.py",
        "$packageName/orch_flow/__init__.py",
        "$packageName/orch_flow/__main__.py",
        "$packageName/orch_flow/cli.py",
        "$packageName/orch_flow/common.py",
        "$packageName/orch_flow/land.py",
        "$packageName/orch_flow/precheck.py",
        "$packageName/orch_flow/review.py",
        "$packageName/orch_flow/router.py",
        "$packageName/tests/orch_flow_support.py",
        "$packageName/tests/test_orch_flow_cli.py",
        "$packageName/tests/test_orch_flow_common.py",
        "$packageName/tests/test_orch_flow_e2e.py",
        "$packageName/tests/test_orch_flow_guards.py",
        "$packageName/tests/test_orch_flow_land.py",
        "$packageName/tests/test_orch_flow_land_selfguard.py",
        "$packageName/tests/test_orch_flow_precheck.py",
        "$packageName/tests/test_orch_flow_review.py",
        "$packageName/tests/test_orch_flow_router.py"
    )) {
        if ($entryNames -notcontains $expected) {
            Throw-ReleaseError "zip is missing expected entry: $expected"
        }
    }

    $hash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($NoHash) {
        if (Test-Path -LiteralPath $sumsPath) {
            Remove-Item -LiteralPath $sumsPath -Force
        }
    } else {
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($sumsPath, "$hash  $zipName`n", $utf8NoBom)
    }

    Write-Host "Release package: $zipPath"
    if (-not $NoHash) {
        Write-Host "Checksums file: $sumsPath"
    }
    Write-Host "SHA256: $hash"
    Write-Host "Packaged files: $($copied.Count)"
    Write-Host "BUILD RELEASE PASSED" -ForegroundColor Green
} catch {
    Write-Host "BUILD RELEASE FAILED: $($_.Exception.Message)" -ForegroundColor Red
    $script:ExitCode = 1
} finally {
    if ($script:StagingRoot -and (Test-Path -LiteralPath $script:StagingRoot)) {
        Remove-Item -LiteralPath $script:StagingRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}

exit $script:ExitCode
