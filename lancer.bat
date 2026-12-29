@echo off
title Surebets - mode papier
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 goto python
py -3 lancer.py %*
goto fin
:python
python lancer.py %*
if errorlevel 9009 echo Python est introuvable : installe-le depuis https://www.python.org/downloads/
:fin
echo.
pause
