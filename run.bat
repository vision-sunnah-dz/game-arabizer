@echo off
chcp 65001 >nul
title Translator dz
cd /d "%~dp0"
echo Installing libraries (first time only)...
python -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo Python not found. Install Python from python.org and tick "Add python.exe to PATH".
  pause
  exit /b 1
)
echo Starting Translator dz...
python app.py
pause
