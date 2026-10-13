@echo off
setlocal
cd /d "%~dp0"
set PRIVATE_ARCHIVE_DEMO_MODE=1
set PRIVATE_ARCHIVE_DEMO_RUNTIME=%~dp0demo_runtime

if not exist ".venv\Scripts\python.exe" (
  echo Python virtual environment not found.
  echo Run setup first, then run this file again.
  exit /b 1
)

".venv\Scripts\python.exe" -m streamlit run app\ui\streamlit_app.py
