@echo off
chcp 65001 >nul
title Русская локализация Dota 2 - возврат
echo.
"%~dp0python\python.exe" "%~dp0app\install_ru.py" --uninstall %*
echo.
pause
