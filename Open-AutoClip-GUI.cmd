@echo off
setlocal
cd /d "%~dp0"
set "PYTHONW="
if exist "%~dp0.venv\Scripts\pythonw.exe" set "PYTHONW=%~dp0.venv\Scripts\pythonw.exe"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
if not defined PYTHONW for /f "delims=" %%P in ('where pythonw 2^>nul') do if not defined PYTHONW set "PYTHONW=%%P"
if not defined PYTHONW set "PYTHONW=pythonw.exe"
start "CS2 AutoClip" "%PYTHONW%" -m autoclip gui --config "%~dp0config.toml" %*
endlocal
