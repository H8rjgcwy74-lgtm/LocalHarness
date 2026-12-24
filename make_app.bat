@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "ROOT=%CD%"
set "PYBOOT="
set "PYPROBE=%TEMP%\lh_pyprobe_%RANDOM%_%RANDOM%.tmp"
if not defined TEMP set "PYPROBE=%ROOT%\.pyprobe.tmp"
if exist "%PYPROBE%" del /f /q "%PYPROBE%" >nul 2>nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%\ensure_python.ps1" -Root "%ROOT%" > "%PYPROBE%" 2>&1
set "PROBE_RC=%ERRORLEVEL%"
if not "%PROBE_RC%"=="0" (
    if exist "%PYPROBE%" type "%PYPROBE%"
    if exist "%PYPROBE%" del /f /q "%PYPROBE%" >nul 2>nul
    echo 无法找到或安装 Python 3.12+。
    pause
    exit /b 1
)
for /f "usebackq delims=" %%P in ("%PYPROBE%") do if not defined PYBOOT set "PYBOOT=%%P"
if exist "%PYPROBE%" del /f /q "%PYPROBE%" >nul 2>nul
if not defined PYBOOT (
    echo 无法找到或安装 Python 3.12+。
    pause
    exit /b 1
)
if not exist "%PYBOOT%" (
    echo 无法找到或安装 Python 3.12+：探测结果不是有效解释器路径。
    pause
    exit /b 1
)
"%PYBOOT%" -c "import sys;sys.exit(0 if sys.version_info>=(3,12) else 1)" >nul 2>nul
if errorlevel 1 (
    echo 需要 Python 3.12+，探测到的解释器版本过旧或无法运行。
    pause
    exit /b 1
)
"%PYBOOT%" make_app.py --install
echo.
pause
