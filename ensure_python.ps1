# Windows 的 Python 探测与免管理员安装（由 start.bat / make_app.bat 调用）
# 用法: $py = & .\ensure_python.ps1 -Root "包目录"
# stdout 只输出成功时的一行解释器路径；进度与报错全部走 stderr（避免被批处理当命令执行）。
# uv 兜底一律装固定版本 3.13.15；PATH 找不到时主动扫描全局安装路径。
param([string]$Root = (Get-Location).Path)

$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"
$PY_VERSION = "3.13.15"
$UV_VERSION = "0.14.0"

function Write-Diag([string]$text) {
    [Console]::Error.WriteLine($text)
}

function Test-Imports([string]$exe, [string[]]$argsPrefix, [string]$modules) {
    try {
        & $exe @argsPrefix -c "import $modules" 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Test-Version([string]$exe, [string[]]$argsPrefix, [string]$modules = "venv, ensurepip, tkinter") {
    try {
        $out = @(& $exe @argsPrefix -c "import sys;print(sys.version_info[0]*10+sys.version_info[1])" 2>$null)
        if ($LASTEXITCODE -eq 0 -and $out.Count -gt 0 -and [int]([string]$out[-1]) -ge 42) {
            if ($modules -and -not (Test-Imports $exe $argsPrefix $modules)) { return $null }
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
# 0) 本文件夹已有 .venv 就直接用（仍需 tkinter 才能启动 GUI）
$vpy = Join-Path $Root '.venv\Scripts\python.exe'
if (Test-Path -LiteralPath $vpy) {
    $candidate = Test-Version $vpy @() "tkinter"
    if ($candidate) { $py = $candidate }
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

# 没有就下载固定版本 uv（校验 SHA-256）+ 固定版本独立 Python，不碰系统目录
if (-not $py) {
    Write-Diag "未检测到具备 venv/pip 与 tkinter 的 Python 3.12+，正在自动下载独立 Python $PY_VERSION（uv $UV_VERSION，固定版本 + SHA-256 校验，免管理员）..."
    $tools = Join-Path $Root '.tools'
    if (-not (Test-Path -LiteralPath $tools)) { New-Item -ItemType Directory -Force -Path $tools | Out-Null }
    $uv = Join-Path $tools 'uv.exe'
    $uvOk = $false
    if (Test-Path -LiteralPath $uv) {
        try {
            $verOut = @(& $uv --version 2>$null)
            if ($LASTEXITCODE -eq 0 -and $verOut.Count -gt 0) {
                $firstLine = ([string]$verOut[0]).Trim()
                $tokens = @($firstLine -split '\s+')
                if ($tokens.Count -ge 2 -and $tokens[0] -eq 'uv' -and $tokens[1] -eq $UV_VERSION) {
                    $uvOk = $true
                }
            }
        } catch {}
    }
    if (-not $uvOk) {
        if (Test-Path -LiteralPath $uv) {
            Write-Diag "检测到旧版 uv，正在替换为固定版本 uv $UV_VERSION（SHA-256 校验）..."
        }
        $asset = $null
        $expected = $null
        $arch = $env:PROCESSOR_ARCHITECTURE
        if ($env:PROCESSOR_ARCHITEW6432) { $arch = $env:PROCESSOR_ARCHITEW6432 }
        switch (([string]$arch).ToUpperInvariant()) {
            'AMD64' {
                $asset = 'uv-x86_64-pc-windows-msvc.zip'
                $expected = '4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f'
            }
            'ARM64' {
                $asset = 'uv-aarch64-pc-windows-msvc.zip'
                $expected = '8499027486706f43a068b484e8ff22cc2eafe84d9207da46de848832544ff404'
            }
        }
        if (-not $asset -or -not $expected) {
            Write-Diag "❌ 当前 CPU 架构没有可校验的 uv 发布包，请手动安装 Python 3.12+ 后重试。"
            exit 1
        }
        $tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("lh_uv_" + [Guid]::NewGuid().ToString("N"))
        $tmpUv = "$uv.tmp." + [Guid]::NewGuid().ToString("N")
        try {
            New-Item -ItemType Directory -Force -Path $tmp | Out-Null
            $zip = Join-Path $tmp $asset
            $url = "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$asset"
            for ($attempt = 1; $attempt -le 2; $attempt++) {
                try {
                    Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing -TimeoutSec 300
                    break
                } catch {
                    if ($attempt -ge 2) { throw }
                    Start-Sleep -Seconds 2
                }
            }
            $actual = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLowerInvariant()
            if ($actual -ne $expected) {
                throw "SHA-256 mismatch (expected $expected, got $actual)"
            }
            $extract = Join-Path $tmp 'x'
            Expand-Archive -LiteralPath $zip -DestinationPath $extract -Force
            $found = Get-ChildItem -LiteralPath $extract -Recurse -Filter 'uv.exe' -File | Select-Object -First 1
            if (-not $found) { throw "uv.exe not found in archive" }
            Copy-Item -LiteralPath $found.FullName -Destination $tmpUv -Force
            Move-Item -LiteralPath $tmpUv -Destination $uv -Force
        } catch {
            Write-Diag "❌ uv 下载或校验失败：$($_.Exception.Message)。请手动安装 Python 3.12+ 后重试。"
            exit 1
        } finally {
            Remove-Item -LiteralPath $tmpUv -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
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
    if (-not (Test-Imports $py @() "venv, ensurepip, tkinter")) {
        Write-Diag "❌ 独立 Python 缺少 venv/pip 或 tkinter；请安装官方 Python 3.12+（安装时勾选 pip 与 tcl/tk）后重试。"
        exit 1
    }
    Write-Diag "已安装独立 Python: $py"
}

Write-Output $py
