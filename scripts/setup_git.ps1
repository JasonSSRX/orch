[CmdletBinding()]
param(
    [string]$ProjectRoot = "",
    [switch]$SkipCheck
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($ProjectRoot)) {
    $ProjectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
}
$ProjectRoot = (Resolve-Path -LiteralPath $ProjectRoot).Path
Set-Location -LiteralPath $ProjectRoot

function Get-PwshExe {
    $cmd = Get-Command pwsh -ErrorAction SilentlyContinue
    if ($null -ne $cmd) { return $cmd.Source }
    $candidate = Join-Path $PSHOME "pwsh.exe"
    if (Test-Path -LiteralPath $candidate) { return $candidate }
    return ""
}

if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot ".git"))) {
    & git init | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "git init 失败" }
}

& git config core.hooksPath .githooks
if ($LASTEXITCODE -ne 0) { throw "设置 core.hooksPath 失败" }

if (-not $SkipCheck) {
    $pwsh = Get-PwshExe
    if ([string]::IsNullOrWhiteSpace($pwsh)) {
        throw "找不到 pwsh；请在 PowerShell 7 下运行 scripts/setup_git.ps1"
    }
    $checkScript = Join-Path $ProjectRoot "scripts\check.ps1"
    & $pwsh -NoProfile -ExecutionPolicy Bypass -File $checkScript -ProjectRoot $ProjectRoot -Bootstrapping
    if ($LASTEXITCODE -ne 0) {
        Write-Host "全量门禁 check.ps1 未通过，不创建 baseline commit" -ForegroundColor Red
        exit 1
    }
}

& git add -A
if ($LASTEXITCODE -ne 0) { throw "git add 失败" }
& git update-index --chmod=+x .githooks/pre-commit 2>$null

$pending = & git status --porcelain
if ([string]::IsNullOrWhiteSpace(($pending -join ""))) {
    Write-Host "没有待提交变更。当前 baseline:"
    & git log --oneline -1
    exit 0
}

& git commit -m "chore: project baseline"
if ($LASTEXITCODE -ne 0) {
    Write-Host "git commit 失败；请先配置 git user.name / user.email，或检查 pre-commit 钩子输出。" -ForegroundColor Red
    exit 1
}

Write-Host "baseline commit 已创建:"
& git log --oneline -1
exit 0