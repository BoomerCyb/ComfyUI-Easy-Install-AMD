@echo off
set "PSModulePath="
cd /d "%~dp0"
if exist ".\python_embeded\pythonw.exe" (
    start "ComfyUI-Easy-Install-AMD" ".\python_embeded\pythonw.exe" ".\Add-Ons\Tools\Helper-CEI\ComfyUI-EZi-Launcher.py"
) else (
    start "ComfyUI-Easy-Install-AMD" ".\python_embeded\python.exe" ".\Add-Ons\Tools\Helper-CEI\ComfyUI-EZi-Launcher.py"
)
