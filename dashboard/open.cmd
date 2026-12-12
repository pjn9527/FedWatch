@echo off
setlocal
"%~dp0..\.venv\Scripts\python.exe" -B "%~dp0app.py"
if errorlevel 1 pause
