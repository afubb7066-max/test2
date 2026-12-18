@echo off
rem HF Downloader v2 - run on Windows
cd /d "%~dp0"
where python >nul 2>nul || (echo Python not found. Install it from python.org and tick "Add python.exe to PATH". & pause & exit /b 1)
python -c "import PySide6, huggingface_hub" >nul 2>nul || (
  echo Installing requirements, please wait...
  python -m pip install --upgrade pip
  python -m pip install -r requirements.txt
)
python main.py %*
pause
