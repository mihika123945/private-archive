"""Public Streamlit entry point: always run with synthetic demo data."""

import os
import runpy
from pathlib import Path

os.environ["PRIVATE_ARCHIVE_DEMO_MODE"] = "1"
os.environ.pop("PRIVATE_ARCHIVE_DEMO_RUNTIME", None)
runpy.run_path(str(Path(__file__).parent / "app" / "ui" / "streamlit_app.py"), run_name="__main__")
