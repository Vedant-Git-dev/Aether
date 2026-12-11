@echo off
REM ===========================================================================
REM  Aether setup (Windows 10/11) - launches the interactive setup wizard.
REM
REM  The wizard replaced the old typed prompts: arrow keys move the highlight,
REM  Space toggles multi-select rows, and Enter confirms. Secrets are masked.
REM  Pass --answers FILE or --yes for a non-interactive install.
REM
REM  Usage: setup.bat [--upgrade] [--state-dir DIR] [--answers FILE] [--yes] [--no-animation] [--help]
REM ===========================================================================
setlocal EnableExtensions

set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..") do set "REPO_ROOT=%%~fI"

set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY (
  where python >nul 2>&1 && set "PY=python"
)
if not defined PY (
  echo [stop] Python 3 is required for the setup wizard.
  echo        Install it from https://www.python.org/downloads/
  exit /b 1
)

set "PYTHONPATH=%REPO_ROOT%\src;%PYTHONPATH%"

if not defined AETHER_SETUP_VENV set "AETHER_SETUP_VENV=%USERPROFILE%\.aether-setup\venv"
set "VENV_PY=%AETHER_SETUP_VENV%\Scripts\python.exe"
if exist "%VENV_PY%" (
  "%VENV_PY%" -m aether.setup.requirements --mode setup --no-install
  if not errorlevel 1 goto run_setup
)
%PY% -m aether.setup.requirements --bootstrap "%AETHER_SETUP_VENV%"
if errorlevel 1 exit /b 1

:run_setup
"%VENV_PY%" -m aether.setup %*
exit /b %errorlevel%
