@echo off
rem Creates a private Python environment next to this file and installs what the miner needs.
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install it from https://www.python.org/downloads/
  echo and tick "Add python.exe to PATH" in the installer.
  pause
  exit /b 1
)
python -m venv .venv
if errorlevel 1 ( pause & exit /b 1 )
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 ( pause & exit /b 1 )
echo.
echo Done. Start the miner with start-miner.cmd
pause
