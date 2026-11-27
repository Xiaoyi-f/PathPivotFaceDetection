@echo off
REM ============================================================
REM   Face Login Demo v2 - launcher (pure ASCII, safe in cmd.exe)
REM   Chinese output is avoided on purpose: a .bat saved as UTF-8
REM   gets mis-parsed by cmd.exe before chcp takes effect.
REM ============================================================
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo ============================================================
echo   Face Login Demo v2
echo ============================================================
echo.

REM ---------- load .env ----------
if exist ".env" (
    echo [1/4] Loading .env
    for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do (
        if not "%%A"=="" set "%%A=%%B"
    )
) else (
    echo [1/4] No .env found, using defaults
)

if "%FACE_PROVIDER%"=="" set "FACE_PROVIDER=mock"
if "%PORT%"=="" set "PORT=8010"

echo       FACE_PROVIDER = %FACE_PROVIDER%
echo       PORT          = %PORT%

REM ---------- port conflict check ----------
netstat -ano | findstr /R /C:"LISTENING" | findstr /C:":%PORT% " >nul 2>&1
if not errorlevel 1 (
    echo.
    echo       [WARN] Port %PORT% is already in use by another process!
    echo       If the browser shows a DIFFERENT project, that is why.
    echo       Fix: edit PORT=... in .env, then restart this script.
    echo.
)

REM ---------- dependencies ----------
echo [2/4] Checking dependencies
python -c "import fastapi, uvicorn, multipart" >nul 2>&1
if errorlevel 1 (
    echo       [WARN] fastapi / uvicorn / python-multipart missing
    echo       Installing...
    python -m pip install fastapi "uvicorn[standard]" python-multipart
    if errorlevel 1 (
        echo       [ERROR] install failed. Run manually:
        echo         python -m pip install fastapi "uvicorn[standard]" python-multipart
        pause
        exit /b 1
    )
)

if /i "%FACE_PROVIDER%"=="tencent" (
    echo       Checking Tencent Cloud SDK...
    python -c "import tencentcloud.faceid, tencentcloud.iai" >nul 2>&1
    if errorlevel 1 (
        echo       [WARN] Tencent SDK missing, installing from official PyPI...
        echo       Note: the tsinghua mirror does NOT have these packages.
        python -m pip install -i https://pypi.org/simple tencentcloud-sdk-python-common tencentcloud-sdk-python-faceid tencentcloud-sdk-python-iai
        if errorlevel 1 (
            echo       [ERROR] Tencent SDK install failed
            pause
            exit /b 1
        )
    )
)
echo       OK

REM ---------- run ----------
echo [3/4] Starting server
echo.
if /i "%FACE_PROVIDER%"=="tencent" (
    echo   NOTE: real cloud calls are billed per request.
    echo         Make sure faceid + iai are activated.
) else (
    echo   NOTE: MOCK mode - no Tencent Cloud calls will be made.
    echo         Mock uses image bytes as pseudo-features.
    echo         It validates the FLOW, not the accuracy.
)
echo.
echo   Browser : http://127.0.0.1:%PORT%/
echo   Health  : http://127.0.0.1:%PORT%/health
echo   Selfcheck: http://127.0.0.1:%PORT%/api/v1/debug/selfcheck
echo.
echo   Press Ctrl+C to stop
echo ============================================================
echo.

set PYTHONIOENCODING=utf-8
python -m uvicorn api.main:app --host 127.0.0.1 --port %PORT% --reload

echo.
echo Server stopped.
pause