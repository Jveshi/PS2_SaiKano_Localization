@echo off
setlocal
cd /d "%~dp0"

if not exist "%~dp0BuildLocalizedISOV2.py" (
    echo ERROR: BuildLocalizedISOV2.py was not found in this folder.
    echo Put this BAT file beside BuildLocalizedISOV2.py.
    pause
    exit /b 2
)

echo Starting DATA0 V2 localized image build...
echo.
py -3 "%~dp0BuildLocalizedISOV2.py"
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
    echo BUILD FAILED. Exit code: %RC%
    echo Log: "%~dp0preview\BuildLocalizedISO_log.txt"
echo Report: "%~dp0preview\BuildLocalizedISO_report.json"
) else (
    echo Build script finished successfully.
    echo Check the output ISO and report before testing in PCSX2.
)
echo.
pause
exit /b %RC%
