@echo off
setlocal
cd /d "%~dp0"
set "ROOT=%CD%"

for /f "delims=" %%P in ('powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%\ensure_python.ps1" -Root "%ROOT%"') do set "PYBOOT=%%P"
if not defined PYBOOT goto :fail

set "PY=%ROOT%\.venv\Scripts\python.exe"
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

if not exist "%ROOT%\Local Harness.lnk" if exist "%ROOT%\make_app.py" (
    echo 首次启动：正在生成 Local Harness.lnk ...
    "%PY%" "%ROOT%\make_app.py" >nul 2>&1
)

start "" "%PY%" splash.py %*
exit /b 0

:fail
echo.
echo 启动失败。请把上面的报错截图反馈。
pause
exit /b 1
