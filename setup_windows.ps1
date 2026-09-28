$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectDir

Write-Host "Private Archive Windows setup"
Write-Host "Project: $ProjectDir"

$Python = Get-Command python -ErrorAction SilentlyContinue
if (-not $Python) {
    throw "Python was not found. Install Python 3.11 or newer, then run this setup again."
}

$VersionText = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
if ([version]$VersionText -lt [version]"3.11") {
    throw "Python 3.11 or newer is required. Found $VersionText."
}

if (-not (Test-Path ".\.venv\Scripts\python.exe")) {
    Write-Host "Creating virtual environment..."
    & python -m venv .venv
}

$VenvPython = ".\.venv\Scripts\python.exe"
Write-Host "Installing Python packages..."
& $VenvPython -m pip install --upgrade pip
& $VenvPython -m pip install -e ".[connectors]"

Write-Host "Creating runtime folders and empty database if needed..."
@'
from app.config import Settings
from app.database import MetadataRepository
settings = Settings.from_environment()
settings.ensure_directories()
MetadataRepository(settings.database_path).initialize()
print(f"Runtime database: {settings.database_path}")
'@ | & $VenvPython -

Write-Host "Running environment check..."
& $VenvPython scripts\check_environment.py

Write-Host "Running first-run health check..."
& $VenvPython scripts\first_run_health_check.py

Write-Host ""
Write-Host "Setup complete."
Write-Host "Next step: double-click run_private_archive.bat or run:"
Write-Host ".\.venv\Scripts\python.exe -m streamlit run app\ui\streamlit_app.py"
