@echo off
chcp 65001 >nul
title SillyTavern Gemini Web Bridge - Unlock
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0unlock_windows.ps1" %*
echo.
pause
