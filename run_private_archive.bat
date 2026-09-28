@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo Private Archive is not set up yet.
  echo Run setup_windows.ps1 first.
  pause
  exit /b 1
)

".venv\Scripts\python.exe" -c "from app.config import Settings; from app.database import MetadataRepository; s=Settings.from_environment(); s.ensure_directories(); MetadataRepository(s.database_path).initialize()"
if errorlevel 1 (
  echo Private Archive could not initialize its local runtime folder.
  pause
  exit /b 1
)

".venv\Scripts\python.exe" -m streamlit run app\ui\streamlit_app.py
pause
