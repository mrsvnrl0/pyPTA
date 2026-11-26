@echo off
REM Windows pull script for pyPTA
REM Save as sync_pull.bat on Windows desktop

cd /d "%USERPROFILE%\Documents\pyPTA" 2>nul || (
    echo "Repository not found at %USERPROFILE%\Documents\pyPTA"
    echo "Update the path in this script or clone first:"
    echo "  git clone https://github.com/mrsvnrl0/pyPTA.git"
    pause
    exit /b 1
)

echo Pulling latest changes from GitHub...
git pull origin forex-stock-smc

if %ERRORLEVEL% equ 0 (
    echo.
    echo ✅ Sync complete - repository is up to date
) else (
    echo.
    echo ❌ Pull failed - check for conflicts or network issues
)
pause