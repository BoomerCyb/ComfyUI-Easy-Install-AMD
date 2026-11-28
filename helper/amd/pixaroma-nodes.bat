@echo off
set "PSModulePath="
cd /d "%~dp0..\"
title ComfyUI-Easy-Install-AMD - Pixaroma Custom Nodes
rem Scans workflows\Pixaroma (downloading workflows if missing) and installs required custom nodes safely on AMD ROCm.
"python_embeded\python.exe" amd\install_pixaroma_nodes.py
if %errorlevel% neq 0 goto failed
if "%~1"=="" pause
exit /b 0
:failed
if "%~1"=="" pause
exit /b 1
