@echo off
cd /d "%~dp0"
if exist ".venv\installed.txt" goto run
echo Setting up Asset Migrator. This happens once and takes a few minutes.
if not exist ".venv\Scripts\python.exe" python -m venv .venv
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.lock -e .
if errorlevel 1 goto failed
echo ok> ".venv\installed.txt"
:run
".venv\Scripts\python.exe" launcher.py
if errorlevel 1 goto failed
exit /b 0
:failed
echo.
echo Asset Migrator could not start. The message above says why.
pause
exit /b 1
