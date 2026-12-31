@echo off
setlocal
set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
set "PYTHONPATH=%ROOT%;%PYTHONPATH%"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if defined ORCH_PYTHON goto :use_orch_python
where py >nul 2>nul
if not errorlevel 1 goto :use_py
where python >nul 2>nul
if not errorlevel 1 goto :use_python
echo orch-flow: Python 3.11+ not found 1>&2
exit /b 2

:use_orch_python
"%ORCH_PYTHON%" -m orch_flow %*
exit /b %ERRORLEVEL%

:use_py
py -3 -m orch_flow %*
exit /b %ERRORLEVEL%

:use_python
python -m orch_flow %*
exit /b %ERRORLEVEL%
