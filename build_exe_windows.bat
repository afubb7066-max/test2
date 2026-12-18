@echo off
rem Build a single-file Windows EXE: dist\HF-Downloader.exe
rem Fix #1: settings/token/queue are stored in %%APPDATA%%\HFDownloader,
rem         NOT next to the exe (a --onefile temp dir is wiped on exit).
rem Portable mode (optional): create an empty file named portable.flag
rem         next to the exe, and settings will live next to it instead.
cd /d "%~dp0"
where python >nul 2>nul || (echo Python not found. & pause & exit /b 1)
python -m pip install -q pyinstaller PySide6 huggingface_hub requests psutil keyring pynvml
python -m PyInstaller --noconfirm --onefile --windowed --name HF-Downloader ^
  --collect-all huggingface_hub ^
  --hidden-import pynvml ^
  main.py
echo.
echo Done: dist\HF-Downloader.exe
pause
