@echo off
rem Starts the BDAG GPU miner with its widget (no console window). Close the widget to stop mining.
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0widget.pyw"
