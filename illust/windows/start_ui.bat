@echo off
title illustgen UI
wsl.exe -e bash -lic "cd ~/clode/illust && source .venv/bin/activate && python -m illustgen ui --host 0.0.0.0"
pause
