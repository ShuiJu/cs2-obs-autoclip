@echo off
setlocal
cd /d "%~dp0"
set "PYTHONW="
if exist "%LOCALAPPDATA%\Python\pythoncore-3.13-64\pythonw.exe" set "PYTHONW=%LOCALAPPDATA%\Python\pythoncore-3.13-64\pythonw.exe"
if not defined PYTHONW for /f "delims=" %%P in ('where pythonw 2^>nul') do if not defined PYTHONW set "PYTHONW=%%P"
if not defined PYTHONW set "PYTHONW=pythonw.exe"
start "CS2 AutoClip" "%PYTHONW%" -m autoclip gui --config "%~dp0config.toml" %*
endlocal
