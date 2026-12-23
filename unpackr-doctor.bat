@echo off
REM Unpackr Doctor launcher - runs from a source checkout
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
python -m unpackr.doctor %*
