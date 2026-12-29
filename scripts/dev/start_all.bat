@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "NO_FRPC="
set "DRY_RUN="
set "SKIP_BUILD="
:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--no-frpc" set "NO_FRPC=-NoFrpc"
if /I "%~1"=="--local-only" set "NO_FRPC=-NoFrpc"
if /I "%~1"=="--dry-run" set "DRY_RUN=-DryRun"
if /I "%~1"=="--skip-build" set "SKIP_BUILD=-SkipBuild"
shift
goto parse_args
:args_done
pwsh -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%start_all.ps1" %NO_FRPC% %DRY_RUN% %SKIP_BUILD%
if errorlevel 1 (
    echo PFMT startup failed.
    pause
    exit /b 1
)
echo PFMT: http://127.0.0.1:5173
exit /b 0
