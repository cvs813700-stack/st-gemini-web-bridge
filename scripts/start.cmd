@echo off
chcp 65001 >nul
title SillyTavern Gemini Web Bridge
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_windows.ps1" %*
echo.
pause
