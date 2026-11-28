@echo off
rem Builds the Windows app into dist\BDAG Miner (needs: .venv\Scripts\python -m pip install pyinstaller).
cd /d "%~dp0"
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --noconsole --onedir --noupx --name "BDAG Miner" --icon icon.ico --add-data "bdag_scrypt.cl;." --collect-all pyopencl widget.pyw
