@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "ROOT=%CD%"

for /f "delims=" %%P in ('powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%\ensure_python.ps1" -Root "%ROOT%"') do set "PYBOOT=%%P"
if not defined PYBOOT goto :fail

set "PY=%ROOT%\.venv\Scripts\python.exe"
set "PYW=%ROOT%\.venv\Scripts\pythonw.exe"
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
