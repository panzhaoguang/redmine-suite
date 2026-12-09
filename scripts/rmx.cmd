@echo off
rem redmine-suite launcher: prefer the py launcher, fall back to python
where py >nul 2>nul
if not errorlevel 1 (
  py -3 "%~dp0rmx.py" %*
) else (
  python "%~dp0rmx.py" %*
)
