@echo off
setlocal
cd /d "%~dp0"

REM Resolve a working Python executable (avoids WindowsApp Store python.exe stub)
set "PYTHON_CMD="
if exist "%LOCALAPPDATA%\Python\bin\python.exe" (
    set "PYTHON_CMD=%LOCALAPPDATA%\Python\bin\python.exe"
) else (
    where py >nul 2>&1
    if not errorlevel 1 (
        set "PYTHON_CMD=py"
    ) else (
        set "PYTHON_CMD=python"
    )
)

echo Using Python: %PYTHON_CMD%

echo ========================================================
echo [1/3] Refreshing NBA players roster (players.py)...
echo ========================================================
"%PYTHON_CMD%" players.py
if errorlevel 1 (
    echo ERROR: players.py failed with exit code %errorlevel%.
    exit /b %errorlevel%
)

echo ========================================================
echo [2/3] Scraping latest game logs and stats (stats.py)...
echo ========================================================
"%PYTHON_CMD%" stats.py
if errorlevel 1 (
    echo ERROR: stats.py failed with exit code %errorlevel%.
    exit /b %errorlevel%
)

echo ========================================================
echo [3/3] Checking for changes and pushing to GitHub...
echo ========================================================
call commit_db.bat
if errorlevel 1 (
    echo ERROR: commit_db.bat failed with exit code %errorlevel%.
    exit /b %errorlevel%
)

echo ========================================================
echo Daily NBA refresh and cloud sync completed successfully!
echo ========================================================
endlocal
