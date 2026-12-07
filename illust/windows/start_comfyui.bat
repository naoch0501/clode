@echo off
title ComfyUI
wsl.exe -e bash -lic "cd ~/clode && COMFY_LISTEN=0.0.0.0 bash scripts/comfyui.sh"
pause
