# Windows Setup

Private Archive is Windows-first.

## Requirements

- Windows 10 or Windows 11
- Python 3.11+; Python 3.12 recommended
- Tesseract OCR for scanned PDFs/images
- VS Code optional but recommended

## Install

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[connectors]"
```

Or run:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1
```

## Run Checks

```powershell
.\.venv\Scripts\python.exe scripts\check_environment.py
.\.venv\Scripts\python.exe scripts\first_run_health_check.py
```

## Start App

```powershell
.\run_private_archive.bat
```

Open:

```text
http://localhost:8501
```

## Run From VS Code

1. Open VS Code.
2. `File` -> `Open Folder`.
3. Select this project folder.
4. `Terminal` -> `New Terminal`.
5. If setup has not been run:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1
```

6. Press `Ctrl+Shift+P`.
7. Choose `Python: Select Interpreter`.
8. Select `.venv\Scripts\python.exe`.
9. Run:

```powershell
.\run_private_archive.bat
```

The terminal must stay open while Streamlit is running. Stop with `Ctrl+C`.

## Local Demo

No cloud credentials are required for the local demo. Add `examples/demo_data` as a local folder from the Sources page.
