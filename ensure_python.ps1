# Windows 的 Python 探测与免管理员安装（由 start.bat / make_app.bat 调用）
# 用法: $py = & .\ensure_python.ps1 -Root "包目录"
# stdout 只输出成功时的一行解释器路径；进度与报错全部走 stderr（避免被批处理当命令执行）。
# uv 兜底一律装固定版本 3.13.15；PATH 找不到时主动扫描全局安装路径。
param([string]$Root = (Get-Location).Path)

$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"
$PY_VERSION = "3.13.15"

function Write-Diag([string]$text) {
    [Console]::Error.WriteLine($text)
}

function Test-Version([string]$exe, [string[]]$argsPrefix) {
    try {
        $out = @(& $exe @argsPrefix -c "import sys;print(sys.version_info[0]*10+sys.version_info[1])" 2>$null)
        if ($LASTEXITCODE -eq 0 -and $out.Count -gt 0 -and [int]([string]$out[-1]) -ge 42) {
            # 返回真实解释器路径，避免 "py.exe -3" 这种带参数的字符串
            $real = @(& $exe @argsPrefix -c "import sys;print(sys.executable)" 2>$null)
            if ($LASTEXITCODE -eq 0 -and $real.Count -gt 0) {
                $p = ([string]$real[-1]).Trim()
                if ($p -and (Test-Path -LiteralPath $p)) { return $p }
            }
        }
    } catch {}
    return $null
}

$py = $null
# 0) 本文件夹已有 .venv 就直接用
$vpy = Join-Path $Root '.venv\Scripts\python.exe'
if (Test-Path -LiteralPath $vpy) {
    $v = @(& $vpy -c "import sys;print(sys.version_info[0]*10+sys.version_info[1])" 2>$null)
    if ($LASTEXITCODE -eq 0 -and $v.Count -gt 0 -and [int]([string]$v[-1]) -ge 42) { $py = $vpy }
}
# 系统 Python / py launcher
if (-not $py) {
foreach ($name in @('python3.13','python3.12','python3','python')) {
    if (Get-Command $name -ErrorAction SilentlyContinue) {
        $py = Test-Version $name @()
        if ($py) { break }
    }
}
if (-not $py -and (Get-Command py -ErrorAction SilentlyContinue)) {
    foreach ($flag in @('-3.13','-3.12','-3')) {
        $candidate = Test-Version 'py' @($flag)
        if ($candidate) { $py = $candidate; break }
    }
}
}
# 主动扫描全局安装路径（python.org / CPython 官方安装包默认位置）
if (-not $py) {
    $globals = @(
        "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
        "C:\Python313\python.exe",
        "C:\Program Files\Python313\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
    )
    foreach ($g in $globals) {
        if (Test-Path -LiteralPath $g) {
            $candidate = Test-Version $g @()
            if ($candidate) { $py = $candidate; break }
        }
    }
}

# 没有就下载 uv（官方单文件）+ 固定版本独立 Python，不碰系统目录
if (-not $py) {
    Write-Diag "未检测到 Python 3.12+，正在自动下载独立 Python $PY_VERSION（uv，免管理员）..."
    $tools = Join-Path $Root '.tools'
    if (-not (Test-Path -LiteralPath $tools)) { New-Item -ItemType Directory -Force -Path $tools | Out-Null }
    $env:UV_INSTALL_DIR = $tools
    try {
        $installer = Invoke-RestMethod -Uri 'https://astral.sh/uv/install.ps1'
        & ([scriptblock]::Create([string]$installer)) 2>&1 | ForEach-Object { Write-Diag ([string]$_) }
    } catch {
        Write-Diag "❌ uv 下载失败，请手动安装 Python 3.12+ 后重试。"
        exit 1
    }
    $uv = Join-Path $tools 'uv.exe'
    if (-not (Test-Path -LiteralPath $uv)) {
        Write-Diag "❌ uv 未找到，请手动安装 Python 3.12+ 后重试。"
        exit 1
    }
    & $uv python install $PY_VERSION 2>&1 | ForEach-Object { Write-Diag ([string]$_) }
    if ($LASTEXITCODE -ne 0) { exit 1 }
    $foundLines = @(& $uv python find $PY_VERSION 2>$null)
    $found = if ($foundLines.Count -gt 0) { ([string]$foundLines[-1]).Trim() } else { "" }
    if ($LASTEXITCODE -ne 0 -or -not $found -or -not (Test-Path -LiteralPath $found)) {
        Write-Diag "❌ 独立 Python 安装失败，请检查网络后重试。"
        exit 1
    }
    $py = $found
    Write-Diag "已安装独立 Python: $py"
}

Write-Output $py
