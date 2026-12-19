@echo off
rem Build a single-file Windows EXE: dist\HF-Downloader.exe
rem Settings/token/queue stay in %%APPDATA%%\HFDownloader (or portable.flag).
cd /d "%~dp0"
where python >nul 2>nul || (echo Python not found. & pause & exit /b 1)
python -m pip install -q -r requirements.txt pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --windowed --name HF-Downloader ^
  --collect-all huggingface_hub ^
  --collect-all keyring ^
  --hidden-import pynvml ^
  --add-data "fonts;fonts" ^
  main.py
if errorlevel 1 (echo Build failed. & pause & exit /b 1)
echo.
echo Done: dist\HF-Downloader.exe
pause
