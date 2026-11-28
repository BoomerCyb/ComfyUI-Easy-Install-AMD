@echo off
set "PSModulePath="
cd /d "%~dp0"
".\python_embeded\python.exe" amd\maintenance.py update-stable-nodes
if %errorlevel% neq 0 goto failed
if "%~1"=="" pause
exit /b 0
:failed
rem Keep the window open on errors too, unless a caller passed an argument (EZi uses NoPause).
if "%~1"=="" pause
exit /b 1
