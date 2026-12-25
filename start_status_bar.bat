@echo off
rem Silent launcher: no console window. Errors go to status_bar.log.
cd /d "%~dp0"
start "" "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe" "%~dp0status_bar.py"
