# redmine-suite Windows 一键安装入口（薄封装，内部转调跨平台 install.py）
# 用法: powershell -ExecutionPolicy Bypass -File install.ps1 [-SourceDir <path>] [-SkillsDir <path>] [-Uninstall] [-DryRun] [-Yes]
param(
    [string]$SourceDir = $PSScriptRoot,
    [string]$SkillsDir = "",
    [switch]$Uninstall,
    [switch]$DryRun,
    [switch]$Yes
)
$ErrorActionPreference = "Stop"
function Say($msg) { Write-Host "[redmine-suite] $msg" }

$installer = Join-Path $SourceDir "install.py"
if (-not (Test-Path $installer)) { Say "错误: 找不到 install.py"; exit 1 }

# 找 Python：优先 py -3，其次 python3 / python
$py = $null
foreach ($c in @("py", "python3", "python")) {
    if (Get-Command $c -ErrorAction SilentlyContinue) { $py = $c; break }
}
if (-not $py) { Say "错误: 未找到 Python（需 3.9+）"; exit 1 }
$pyArgs = @()
if ($py -eq "py") { $pyArgs += "-3" }

& $py @pyArgs -c "import sys; assert sys.version_info >= (3,9)" 2>$null
if ($LASTEXITCODE -ne 0) { Say "错误: Python 版本过低（需 3.9+）"; exit 1 }

$runArgs = @($installer, "--source-dir", $SourceDir)
if ($SkillsDir) { $runArgs += @("--skills-dir", $SkillsDir) }
if ($Uninstall) { $runArgs += "--uninstall" }
if ($DryRun)    { $runArgs += "--dry-run" }
if ($Yes)       { $runArgs += "--yes" }

& $py @pyArgs @runArgs
exit $LASTEXITCODE
