# Public Portfolio Demo

Private Archive includes a public demo mode for reviewers who want to inspect the app without connecting personal accounts or indexing real files.

Demo mode uses synthetic records only. It does not open Google, Microsoft, Dropbox, Gmail, or Outlook OAuth. It does not read OS keyring credentials. It does not use an external AI subscription or API key. Runtime data is created under `demo_runtime/` inside this repository and is ignored by Git.

## Start The Demo

From the project folder:

```powershell
.\run_portfolio_demo.bat
```

Open the Streamlit URL shown in the terminal, normally:

```text
http://localhost:8501
```

Keep the terminal open while the app is running. Press `Ctrl+C` in that terminal to stop it.

## Streamlit Community Cloud

Deploy the GitHub repository's `main` branch with `streamlit_demo.py` as the main file. This entry point always enables synthetic demo mode; it does not need cloud credentials or secrets. The existing `requirements.txt` installs the app's Python dependencies. Community Cloud runs on Linux, so the Windows batch file is not used.

The demo runtime is temporary and may be recreated when the app restarts. The public demo shows an example of extracted OCR text; it does not perform live OCR on visitor uploads.

## What The Demo Shows

- Synthetic Local, iCloud-style, Google Drive, Gmail, Outlook, and Dropbox source cards
- Indexed synthetic documents and email-like records
- Search over SQLite FTS5 and local hash embeddings
- Ask Archive using the deterministic local answer engine
- Supporting evidence and source provenance
- A cross-source duplicate example
- A synthetic OCR example

## Example Questions

Try these in Search or Ask Archive:

- What was the total on the March invoice?
- Which recruiter asked for interview availability?
- What date is the Denver trip?
- What did the research report say about retrieval accuracy?
- Where else does this document appear?
- What is the policy renewal date?
- Which source contains the project deadline?

## Safety Boundaries

Demo mode is enabled by:

```powershell
set PRIVATE_ARCHIVE_DEMO_MODE=1
```

When enabled:

- Real runtime data is isolated from the demo runtime.
- Live cloud OAuth buttons are replaced by synthetic source cards.
- Processing Queue is disabled.
- External AI, subscription bridge, and API-key modes are hidden.
- Keyring-backed credential flows are not used.
- Demo reset deletes only the demo runtime directory.

## Reset Demo Data

Use the `Reset synthetic demo data` button on the Sources page, or delete:

```text
demo_runtime/
```

The app recreates the synthetic demo database on the next launch.
