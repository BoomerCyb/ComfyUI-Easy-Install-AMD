@echo off
set "PSModulePath="
cd /d "%~dp0..\"
title ComfyUI-Easy-Install-AMD - Pixaroma Workflows
rem Downloads every Pixaroma episode's workflows; files already in workflows\Pixaroma are skipped.
"python_embeded\python.exe" amd\download_pixaroma.py
if %errorlevel% neq 0 goto failed
if "%~1"=="" pause
exit /b 0
:failed
if "%~1"=="" pause
exit /b 1
