[CmdletBinding()]
param(
    [string]$ProjectRoot = "",
    [string]$ConfigFile = "project_guard.json",
    [switch]$ChangedOnly,
    [switch]$SkipTests,
    [switch]$SkipE2E,
    [switch]$SkipLint,
    [switch]$Bootstrapping
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($ProjectRoot)) {
    $ProjectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
}
$ProjectRoot = (Resolve-Path -LiteralPath $ProjectRoot).Path
Set-Location -LiteralPath $ProjectRoot

$script:Failures = New-Object System.Collections.Generic.List[string]

function Write-Pass([string]$msg) {
    Write-Host "[PASS] $msg" -ForegroundColor Green
}

function Write-Fail([string]$msg) {
    $script:Failures.Add($msg) | Out-Null
    Write-Host "[FAIL] $msg" -ForegroundColor Red
}

function Normalize-RelativePath([string]$p) {
    return (($p -replace "\\", "/") -replace "^\./", "").Trim()
}

function Test-PatternMatch([string]$relPath, [string]$pattern) {
    $rel = Normalize-RelativePath $relPath
    $pat = Normalize-RelativePath $pattern
    if ($pat.EndsWith("/")) { $pat = $pat + "**" }
    if ($rel -like $pat) { return $true }
    if ($pat.EndsWith("/**")) {
        $prefix = $pat.Substring(0, $pat.Length - 3)
        if ($rel -eq $prefix -or $rel.StartsWith($prefix + "/")) { return $true }
    }
    return $false
}

function Test-AnyPattern([string]$relPath, $patterns) {
    foreach ($p in @($patterns)) {
        if (-not [string]::IsNullOrWhiteSpace([string]$p)) {
            if (Test-PatternMatch $relPath ([string]$p)) { return $true }
        }
    }
    return $false
}

function Get-ChangedFiles {
    $files = New-Object System.Collections.Generic.HashSet[string]
    $hasHead = $false
    & git rev-parse --verify HEAD *> $null
    if ($LASTEXITCODE -eq 0) { $hasHead = $true }

    if ($hasHead) {
        & git -c core.quotepath=false diff --name-only HEAD -- 2>$null | ForEach-Object {
            if (-not [string]::IsNullOrWhiteSpace($_)) { [void]$files.Add((Normalize-RelativePath $_)) }
        }
    } else {
        & git -c core.quotepath=false ls-files --cached --others --exclude-standard 2>$null | ForEach-Object {
            if (-not [string]::IsNullOrWhiteSpace($_)) { [void]$files.Add((Normalize-RelativePath $_)) }
        }
    }
    & git -c core.quotepath=false ls-files --others --exclude-standard 2>$null | ForEach-Object {
        if (-not [string]::IsNullOrWhiteSpace($_)) { [void]$files.Add((Normalize-RelativePath $_)) }
    }
    return @($files | Sort-Object)
}

function Get-AllRepoFiles {
    $files = New-Object System.Collections.Generic.HashSet[string]
    & git -c core.quotepath=false ls-files --cached --others --exclude-standard 2>$null | ForEach-Object {
        if (-not [string]::IsNullOrWhiteSpace($_)) {
            [void]$files.Add((Normalize-RelativePath $_))
        }
    }
    return @($files | Sort-Object)
}

function Invoke-GateCommand([string]$Name, [string]$Command) {
    Write-Host ""
    Write-Host "---- $Name ----" -ForegroundColor Cyan
    Write-Host "> $Command"
    $ok = $true
    $global:LASTEXITCODE = 0
    try {
        Invoke-Expression $Command | Out-Host
        if ($null -ne $global:LASTEXITCODE -and $global:LASTEXITCODE -ne 0) { $ok = $false }
    } catch {
        $ok = $false
        Write-Host ("命令异常: " + $_.Exception.Message) -ForegroundColor Red
    }
    if ($ok) {
        Write-Pass ("$Name 命令通过")
    } else {
        Write-Fail ("$Name 命令失败: $Command")
    }
}

Write-Host "== project guard check =="
Write-Host "project: $ProjectRoot"
Write-Host "mode: changedOnly=$ChangedOnly skipLint=$SkipLint skipTests=$SkipTests skipE2E=$SkipE2E"

# 1) git baseline
$repoOk = $false
$inside = & git rev-parse --is-inside-work-tree 2>$null
if ($LASTEXITCODE -eq 0 -and ("$inside".Trim() -eq "true")) {
    $repoOk = $true
    Write-Pass "git 仓库存在"
    & git rev-parse --verify HEAD *> $null
    if ($LASTEXITCODE -eq 0) {
        Write-Pass "git 已有 baseline commit"
    } elseif ($Bootstrapping) {
        Write-Pass "git 仓库已初始化（首次 baseline 提交中，允许尚无 HEAD）"
    } else {
        Write-Fail "git 还没有任何 commit；先完成门禁并提交 baseline"
    }
} else {
    Write-Fail "当前目录不是 git 仓库；开工前必须 git init 并提交 baseline"
}

# 2) mandatory docs
foreach ($doc in @("VISION.md", "AGENTS.md", "README.md")) {
    $docPath = Join-Path $ProjectRoot $doc
    if (-not (Test-Path -LiteralPath $docPath)) {
        Write-Fail "缺少必需文档: $doc"
        continue
    }
    $text = Get-Content -LiteralPath $docPath -Raw -Encoding UTF8
    if ([string]::IsNullOrWhiteSpace($text) -or $text.Trim().Length -lt 20) {
        Write-Fail "文档内容过空: $doc"
    } elseif ($text -match "\{\{[^}]+\}\}") {
        Write-Fail "文档还有未填占位符: $doc"
    } else {
        Write-Pass "文档存在且已填写: $doc"
    }
}

# 3) guard config
$cfg = $null
$cfgPath = Join-Path $ProjectRoot $ConfigFile
if (-not (Test-Path -LiteralPath $cfgPath)) {
    Write-Fail "缺少配置文件: $ConfigFile"
} else {
    try {
        $cfg = Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
        Write-Pass "已读取 $ConfigFile"
    } catch {
        Write-Fail "配置文件不是合法 JSON: $ConfigFile ($($_.Exception.Message))"
    }
}

$maxLines = 0
$grandfathered = @{}
$globs = @()
$excludes = @()
$forbidden = @()
$lintCommand = ""
$testCommand = ""
$e2eCommand = ""

if ($null -ne $cfg) {
    $propNames = @($cfg.PSObject.Properties.Name)
    if ($propNames -contains "max_lines_per_file") { $maxLines = [int]$cfg.max_lines_per_file }
    if ($maxLines -le 0) {
        Write-Fail "max_lines_per_file 未配置或 <= 0；文件行数上限必须由用户明确填写在 $ConfigFile"
    } else {
        Write-Pass "单文件行数上限: $maxLines"
    }

    if ($propNames -contains "grandfathered_line_limits" -and $null -ne $cfg.grandfathered_line_limits) {
        foreach ($prop in $cfg.grandfathered_line_limits.PSObject.Properties) {
            $grandfathered[(Normalize-RelativePath $prop.Name)] = [int]$prop.Value
        }
    }
    if ($grandfathered.Count -gt 0) {
        Write-Pass "legacy 行数冻结文件: $($grandfathered.Count) 个（只冻结当前行数，不允许继续增长）"
    }

    if ($propNames -contains "line_count_globs") { $globs = @($cfg.line_count_globs) }
    if ($globs.Count -eq 0) { Write-Fail "line_count_globs 不能为空" }

    if ($propNames -contains "line_count_exclude") { $excludes = @($cfg.line_count_exclude) }

    if ($propNames -contains "forbidden_paths") { $forbidden = @($cfg.forbidden_paths) }
    if ($forbidden.Count -eq 0) {
        Write-Fail "forbidden_paths 不能为空；必须明确至少一条禁止改动路径"
    }

    if ($propNames -contains "lint_command") { $lintCommand = [string]$cfg.lint_command }
    if ($propNames -contains "test_command") { $testCommand = [string]$cfg.test_command }
    if ($propNames -contains "e2e_command") { $e2eCommand = [string]$cfg.e2e_command }

    if (-not $SkipLint -and [string]::IsNullOrWhiteSpace($lintCommand)) {
        Write-Fail "lint_command 未配置；禁止用空配置绕过 lint 门禁"
    }
    if (-not $SkipTests -and [string]::IsNullOrWhiteSpace($testCommand)) {
        Write-Fail "test_command 未配置；验收必须提供真实测试命令"
    }
    if (-not $SkipE2E -and [string]::IsNullOrWhiteSpace($e2eCommand)) {
        Write-Fail "e2e_command 未配置；验收必须提供真实入口 E2E 命令"
    }
}

# 4) changed files: forbidden path guard（只检查相对 HEAD 的改动和未跟踪文件，允许既有受限文件存在）
$files = @()
$changedFiles = @()
if ($repoOk) {
    $changedFiles = @(Get-ChangedFiles)
    if ($ChangedOnly) {
        $files = $changedFiles
        Write-Host "changed files: $($files.Count)"
    } else {
        $files = @(Get-AllRepoFiles)
        Write-Host "repo files: $($files.Count) (changed: $($changedFiles.Count))"
    }

    $forbiddenHits = @()
    foreach ($rel in $changedFiles) {
        if (Test-AnyPattern $rel $forbidden) { $forbiddenHits += $rel }
    }
    if ($forbiddenHits.Count -gt 0) {
        foreach ($hit in $forbiddenHits) { Write-Fail "改动了禁止路径: $hit" }
    } else {
        Write-Pass "未改动禁止路径"
    }
}

# 5) large file guard
if ($repoOk -and $maxLines -gt 0 -and $globs.Count -gt 0) {
    $checked = 0
    $violations = 0
    foreach ($rel in $files) {
        if (-not (Test-AnyPattern $rel $globs)) { continue }
        if (Test-AnyPattern $rel $excludes) { continue }
        $full = Join-Path $ProjectRoot ($rel -replace "/", "\")
        if (-not (Test-Path -LiteralPath $full -PathType Leaf)) { continue }
        $lines = [System.IO.File]::ReadAllLines($full, [System.Text.Encoding]::UTF8)
        $checked += 1
        if ($grandfathered.ContainsKey($rel)) {
            $cap = [int]$grandfathered[$rel]
            if ($lines.Length -gt $cap) {
                $violations += 1
                Write-Fail "legacy 文件行数超过冻结上限($cap，只允许不增长): $rel ($($lines.Length) 行)"
            }
        } elseif ($lines.Length -gt $maxLines) {
            $violations += 1
            Write-Fail "文件超行数上限($maxLines): $rel ($($lines.Length) 行)"
        }
    }
    if ($violations -eq 0) {
        Write-Pass "行数检查通过（检查 $checked 个文件，新文件上限 $maxLines，legacy 冻结 $($grandfathered.Count) 个）"
    }
}

# 6) commands: lint / test / e2e
if ($null -ne $cfg) {
    if (-not $SkipLint -and -not [string]::IsNullOrWhiteSpace($lintCommand)) {
        Invoke-GateCommand "lint" $lintCommand
    }
    if (-not $SkipTests -and -not [string]::IsNullOrWhiteSpace($testCommand)) {
        Invoke-GateCommand "test" $testCommand
    }
    if (-not $SkipE2E -and -not [string]::IsNullOrWhiteSpace($e2eCommand)) {
        Invoke-GateCommand "e2e" $e2eCommand
    }
}

Write-Host ""
if ($script:Failures.Count -gt 0) {
    Write-Host "GATE FAILED: $($script:Failures.Count) 项未通过" -ForegroundColor Red
    foreach ($f in $script:Failures) { Write-Host " - $f" -ForegroundColor Red }
    exit 1
}

Write-Host "GATE PASSED" -ForegroundColor Green
exit 0