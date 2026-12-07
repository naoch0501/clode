@echo off
start "ComfyUI" "%~dp0start_comfyui.bat"
timeout /t 15 /nobreak >nul
start "illustgen UI" "%~dp0start_ui.bat"
