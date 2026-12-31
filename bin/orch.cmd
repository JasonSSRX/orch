@echo off
setlocal
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
for %%I in ("%~dp0..") do set "ORCH_APP_ROOT=%%~fI"
if defined PYTHONPATH (
  set "PYTHONPATH=%ORCH_APP_ROOT%;%PYTHONPATH%"
) else (
  set "PYTHONPATH=%ORCH_APP_ROOT%"
)

set "ORCH_PY_CHECK=import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
set "ORCH_PY_LAUNCH="

if not defined ORCH_PYTHON goto :orch_probe_default
set "ORCH_LAUNCHER=1"
for /f "delims=" %%A in ("%ORCH_PYTHON%") do if not "%%A"=="%%~A" goto :orch_invalid_python
if not "%ORCH_PYTHON:\=%"=="%ORCH_PYTHON%" goto :orch_validate_path
if not "%ORCH_PYTHON:/=%"=="%ORCH_PYTHON%" goto :orch_validate_path
goto :orch_validate_command

:orch_validate_path
if not exist "%ORCH_PYTHON%" goto :orch_invalid_python
if exist "%ORCH_PYTHON%\" goto :orch_invalid_python
goto :orch_run_orch_python

:orch_validate_command
where /q "%ORCH_PYTHON%" >nul 2>nul
if errorlevel 1 goto :orch_invalid_python
goto :orch_run_orch_python

:orch_run_orch_python
call "%ORCH_PYTHON%" -m orch %*
exit /b %ERRORLEVEL%

:orch_probe_default
call py -3 -c "%ORCH_PY_CHECK%" >nul 2>nul
if errorlevel 1 goto :orch_probe_python
set "ORCH_PY_LAUNCH=py -3"
goto :orch_run_default

:orch_probe_python
call python -c "%ORCH_PY_CHECK%" >nul 2>nul
if errorlevel 1 goto :orch_no_python
set "ORCH_PY_LAUNCH=python"
goto :orch_run_default

:orch_run_default
%ORCH_PY_LAUNCH% -m orch %*
exit /b %ERRORLEVEL%

:orch_invalid_python
>&2 echo orch: no usable Python 3.11+ interpreter found.
>&2 echo orch: install Python 3.11+ or set ORCH_PYTHON to a Python 3.11+ executable.
>&2 echo orch: ORCH_PYTHON="%ORCH_PYTHON%" is invalid: not found or version is below 3.11.
exit /b 1

:orch_no_python
>&2 echo orch: no usable Python 3.11+ interpreter found.
>&2 echo orch: install Python 3.11+ or set ORCH_PYTHON to a Python 3.11+ executable.
exit /b 1
