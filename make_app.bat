@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "ROOT=%CD%"
for /f "delims=" %%P in ('powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%\ensure_python.ps1" -Root "%ROOT%"') do set "PYBOOT=%%P"
if not defined PYBOOT (
    echo 无法找到或安装 Python 3.12+。
    pause
    exit /b 1
)
"%PYBOOT%" make_app.py --install
echo.
pause
