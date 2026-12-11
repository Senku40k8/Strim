@echo off
rem Lanceur Windows (PowerShell / cmd) : .\strim [jeu] [webcam] [image]
where python >nul 2>nul
if %errorlevel%==0 (
  python "%~dp0strim.py" %*
) else (
  py -3 "%~dp0strim.py" %*
)
exit /b %errorlevel%
