# Connectors

Private Archive supports multiple source types while keeping credentials and account state isolated.

## Connector Summary

| Source | Method | Multi-account | Notes |
| --- | --- | --- | --- |
| Local files | Windows filesystem | Multiple roots | Original files are not moved or deleted |
| iCloud Drive | iCloud for Windows folder | Multiple roots | Treated as local filesystem |
| Gmail | Gmail API | Yes | Read-only OAuth scope |
| Google Drive | Drive API + Picker | Yes | User-selected files/folders |
| Outlook | Microsoft Graph | Yes | Delegated read-only mail access |
| Dropbox | Dropbox API | Yes | Read metadata/content for selected scope |

## Credential Rules

- Do not commit real OAuth credentials.
- Do not commit `.streamlit/secrets.toml`.
- Do not commit `*.local.json`.
- Do not commit provider token files.
- User tokens must stay in OS keyring / Windows Credential Manager.

## Google

The app reads Google settings from environment variables or `.streamlit/secrets.toml`.

Supported keys:

- `GOOGLE_OAUTH_CLIENT_ID`
- `GOOGLE_OAUTH_CLIENT_SECRET`
- `GOOGLE_OAUTH_REDIRECT_URI`
- `GOOGLE_PICKER_API_KEY`
- `GOOGLE_PICKER_APP_ID`

For this app, `GOOGLE_PICKER_APP_ID` should be the Google Cloud project number.

Required scopes:

- `https://www.googleapis.com/auth/gmail.readonly`
- `https://www.googleapis.com/auth/drive.file`

Use a Google OAuth Web application client with redirect URI:

```text
http://localhost:8501
```

## Outlook

Create a local config from `config/outlook_oauth.example.json`:

```json
{
  "client_id": "PASTE_MICROSOFT_CLIENT_ID_HERE",
  "client_secret": "PASTE_MICROSOFT_CLIENT_SECRET_HERE",
  "redirect_uri": "http://localhost:8501",
  "tenant": "common"
}
```

Required Microsoft Graph delegated permissions:

- `User.Read`
- `Mail.Read`

The OAuth flow also requests:

- `openid`
- `profile`
- `offline_access`
- `User.Read`
- `Mail.Read`

## Dropbox

Create a local config from `config/dropbox_oauth.example.json`:

```json
{
  "app_key": "PASTE_DROPBOX_APP_KEY_HERE",
  "app_secret": "PASTE_DROPBOX_APP_SECRET_HERE",
  "redirect_uri": "http://localhost:8501"
}
```

Required scopes:

- `account_info.read`
- `files.metadata.read`
- `files.content.read`

## Local Demo

Cloud setup is optional for a local demo. Use `examples/demo_data` or any small folder of non-sensitive files and add it from the Sources page.
