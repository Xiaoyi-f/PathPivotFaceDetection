@echo off
REM ============================================================
REM   Face Login Demo v2 - launcher
REM
REM   IMPORTANT: this file is pure ASCII on purpose. A .bat saved
REM   as UTF-8 gets mis-parsed by cmd.exe before chcp takes
REM   effect. All Chinese output comes from Python instead
REM   (scripts/preflight.py), which never has this problem.
REM ============================================================
setlocal enabledelayedexpansion
cd /d "%~dp0"

REM --- make Python's Chinese output readable in cmd ---
chcp 65001 >nul 2>&1
set PYTHONIOENCODING=utf-8

echo ============================================================
echo   Face Login Demo v2
echo ============================================================
echo.

REM ---------- python present? ----------
python -c "import sys" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    echo         Install Python 3.10+ and tick "Add to PATH".
    echo.
    pause
    exit /b 1
)

REM ---------- preflight: deps / key / port / .env ----------
REM --install   : pip install whatever is missing
REM --fix-newlines : rewrite a LF-only .env as CRLF (cmd tools need it)
python scripts\preflight.py --install --fix-newlines
if errorlevel 1 (
    echo.
    echo [ERROR] Preflight found blocking issues. See messages above.
    echo.
    pause
    exit /b 1
)

REM ---------- read provider/port written by preflight ----------
REM A tiny ASCII "KEY=VALUE" file is far safer than parsing .env here:
REM .env has comments, quotes and may be saved as LF.
set "FACE_PROVIDER=mock"
set "PORT=8010"
if exist "data\.launch.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("data\.launch.env") do (
        if not "%%A"=="" set "%%A=%%B"
    )
)

echo.
echo [2/2] Starting server
echo.
if /i "%FACE_PROVIDER%"=="tencent" (
    echo   NOTE: real cloud calls are billed per request.
    echo         Make sure faceid + iai are activated.
) else (
    if /i "%FACE_PROVIDER%"=="mock" (
        echo   NOTE: MOCK mode - no cloud calls will be made.
        echo         It validates the FLOW, not the accuracy.
    ) else (
        echo   NOTE: provider = %FACE_PROVIDER%
    )
)
echo.
echo   Browser  : http://127.0.0.1:%PORT%/
echo   Health   : http://127.0.0.1:%PORT%/health
echo   Selfcheck: http://127.0.0.1:%PORT%/api/v1/debug/selfcheck
echo.
echo   Press Ctrl+C to stop
echo ============================================================
echo.

python -m uvicorn api.main:app --host 127.0.0.1 --port %PORT% --reload

echo.
echo Server stopped.
pause
