@echo off
setlocal
cd /d "%~dp0"
if exist "%LOCALAPPDATA%\Python\bin\python.exe" (
    "%LOCALAPPDATA%\Python\bin\python.exe" stats.py %*
) else (
    where py >nul 2>&1 && (py stats.py %*) || (python stats.py %*)
)
endlocal
