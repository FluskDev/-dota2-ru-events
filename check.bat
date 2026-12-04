@echo off
chcp 65001 >nul
title Русская локализация Dota 2 - проверка
echo.
"%~dp0python\python.exe" "%~dp0app\install_ru.py" --check %*
echo.
pause
