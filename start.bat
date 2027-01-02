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
    goto :fail
)
for /f "usebackq delims=" %%P in ("%PYPROBE%") do if not defined PYBOOT set "PYBOOT=%%P"
if exist "%PYPROBE%" del /f /q "%PYPROBE%" >nul 2>nul
if not defined PYBOOT goto :fail
if not exist "%PYBOOT%" (
    echo 无法找到可用的 Python 3.12+：探测结果不是有效解释器路径。
    goto :fail
)
"%PYBOOT%" -c "import sys;sys.exit(0 if sys.version_info>=(3,12) else 1)" >nul 2>nul
if errorlevel 1 (
    echo 需要 Python 3.12+，探测到的解释器版本过旧或无法运行。
    goto :fail
)
"%PYBOOT%" -c "import venv, ensurepip, tkinter" >nul 2>nul
if errorlevel 1 (
    echo 当前 Python 缺少 venv/pip 或 tkinter；请安装官方 Python 3.12+ 并勾选 pip 与 tcl/tk。
    goto :fail
)

set "PY=%ROOT%\.venv\Scripts\python.exe"
set "PYW=%ROOT%\.venv\Scripts\pythonw.exe"
if exist "%PY%" (
    "%PY%" -c "import tkinter" >nul 2>nul
    if errorlevel 1 (
        echo 当前 .venv 缺少 tkinter；请安装带 tcl/tk 的 Python 3.12+ 后删除 .venv 重试。
        goto :fail
    )
)
if not exist "%PY%" (
    echo 正在创建 .venv 并安装依赖...
    "%PYBOOT%" "%ROOT%\bootstrap.py"
    if errorlevel 1 goto :fail
)
if not exist "%PY%" goto :fail

if not exist "%ROOT%\.venv\.deps_ok" (
    "%PY%" -c "import langchain, langchain_core" >nul 2>nul
    if errorlevel 1 (
        echo 依赖不完整，正在修复...
        "%PYBOOT%" "%ROOT%\bootstrap.py" --force
        if errorlevel 1 goto :fail
    )
    echo ok> "%ROOT%\.venv\.deps_ok"
)

if exist "%ROOT%\make_app.py" (
    echo 正在更新应用快捷方式...
    "%PY%" "%ROOT%\make_app.py" --shortcut-only >nul 2>&1
)

if exist "%PYW%" (
    start "" "%PYW%" "%ROOT%\splash.py" %*
) else (
    start "" "%PY%" "%ROOT%\splash.py" %*
)
exit /b 0

:fail
echo.
echo 启动失败。请把上面的报错截图反馈。
pause
exit /b 1
