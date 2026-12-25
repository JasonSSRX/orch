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
set "ORCH_PY_CALL="

if defined ORCH_PYTHON (
  call "%ORCH_PYTHON%" -c "%ORCH_PY_CHECK%" >nul 2>nul
  if not errorlevel 1 (
    set "ORCH_PY_LAUNCH="%ORCH_PYTHON%""
    set "ORCH_PY_CALL=1"
  )
)
if defined ORCH_PY_LAUNCH goto :orch_run

call py -3 -c "%ORCH_PY_CHECK%" >nul 2>nul
if not errorlevel 1 set "ORCH_PY_LAUNCH=py -3"
if defined ORCH_PY_LAUNCH goto :orch_run

call python -c "%ORCH_PY_CHECK%" >nul 2>nul
if not errorlevel 1 set "ORCH_PY_LAUNCH=python"
if defined ORCH_PY_LAUNCH goto :orch_run

>&2 echo orch: no usable Python 3.11+ interpreter found.
>&2 echo orch: install Python 3.11+ or set ORCH_PYTHON to a Python 3.11+ executable.
if defined ORCH_PYTHON (
  >&2 echo orch: ORCH_PYTHON="%ORCH_PYTHON%" is invalid: not found or version is below 3.11.
)
exit /b 1

:orch_run
if defined ORCH_PY_CALL goto :orch_run_call
%ORCH_PY_LAUNCH% -m orch %*
exit /b %ERRORLEVEL%

:orch_run_call
call %ORCH_PY_LAUNCH% -m orch %*
exit /b %ERRORLEVEL%
