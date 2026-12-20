@echo off
setlocal
cd /d "%~dp0"
if exist "%LOCALAPPDATA%\Python\bin\python.exe" (
    "%LOCALAPPDATA%\Python\bin\python.exe" players.py %*
) else (
    where py >nul 2>&1 && (py players.py %*) || (python players.py %*)
)
endlocal
