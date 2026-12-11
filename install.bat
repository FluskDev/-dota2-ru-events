@echo off
chcp 65001 >nul
title Русская локализация Dota 2 - установка
echo.
"%~dp0python\python.exe" "%~dp0app\install_ru.py" --task %*
echo.
pause
