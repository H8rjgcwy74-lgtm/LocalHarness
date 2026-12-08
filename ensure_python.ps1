# Windows 的 Python 探测与免管理员安装（由 start.bat / make_app.bat 调用）
# 用法: $py = & .\ensure_python.ps1 -Root "包目录"
param([string]$Root = (Get-Location).Path)

function Test-Version([string]$exe, [string[]]$argsPrefix) {
    try {
        $out = & $exe @argsPrefix -c "import sys;print(sys.version_info[0]*10+sys.version_info[1])" 2>$null
        if ($LASTEXITCODE -eq 0 -and [int]$out -ge 31) {
            # 返回真实解释器路径，避免 "py.exe -3" 这种带参数的字符串
            $real = & $exe @argsPrefix -c "import sys;print(sys.executable)" 2>$null
            return $real.Trim()
        }
    } catch {}
    return $null
}

$py = $null
# 0) 本文件夹已有 .venv 就直接用
$vpy = Join-Path $Root '.venv\Scripts\python.exe'
if (Test-Path $vpy) {
    $v = & $vpy -c "import sys;print(sys.version_info[0]*10+sys.version_info[1])" 2>$null
    if ($LASTEXITCODE -eq 0 -and [int]$v -ge 31) { $py = $vpy }
}
# 系统 Python / py launcher
if (-not $py) {
foreach ($name in @('python3.13','python3.12','python3.11','python3','python')) {
    if (Get-Command $name -ErrorAction SilentlyContinue) {
        $py = Test-Version $name @()
        if ($py) { break }
    }
}
if (-not $py -and (Get-Command py -ErrorAction SilentlyContinue)) {
    foreach ($flag in @('-3.12','-3.11','-3')) {
        $candidate = Test-Version 'py' @($flag)
        if ($candidate) { $py = $candidate; break }
    }
}
}

# 没有就下载 uv（官方单文件）+ 独立 Python，不碰系统目录
if (-not $py) {
    Write-Host "未检测到 Python 3.11+，正在自动下载独立 Python（uv，免管理员）..."
    $tools = Join-Path $Root '.tools'
    if (-not (Test-Path $tools)) { New-Item -ItemType Directory -Force -Path $tools | Out-Null }
    $env:UV_INSTALL_DIR = $tools
    try {
        Invoke-RestMethod -Uri 'https://astral.sh/uv/install.ps1' | Invoke-Expression
    } catch {
        Write-Host "❌ uv 下载失败，请手动安装 Python 3.11+ 后重试。"
        exit 1
    }
    $uv = Join-Path $tools 'uv.exe'
    if (-not (Test-Path $uv)) {
        Write-Host "❌ uv 未找到，请手动安装 Python 3.11+ 后重试。"
        exit 1
    }
    & $uv python install 3.12
    if ($LASTEXITCODE -ne 0) { exit 1 }
    $found = & $uv python find 3.12
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $found)) {
        Write-Host "❌ 独立 Python 安装失败，请检查网络后重试。"
        exit 1
    }
    $py = $found.Trim()
    Write-Host "已安装独立 Python: $py"
}

Write-Output $py
