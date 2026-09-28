# Privacy and Security

Private Archive is designed as a local-first project.

## What Stays Local

- metadata database
- parsed text
- chunks
- embeddings
- FAISS/FTS indexes
- processing state
- connector selections
- runtime logs and cache

Runtime data is separate from the source repository and should not be committed.

## OAuth Tokens

OAuth access and refresh tokens are stored through OS keyring / Windows Credential Manager.

They should not appear in:

- SQLite
- source files
- config examples
- logs
- exported packages

## App Credentials

Provider app credentials are deployment-specific. Public repos should include only placeholders and example templates.

Never commit:

- `.streamlit/secrets.toml`
- `.env`
- `config/*local*.json`
- `client_secret*.json`
- `credentials.json`
- `token*.json`
- runtime DB/index/cache/log files

## Optional AI

The local deterministic answer mode does not require an external LLM. Optional AI modes should receive only bounded retrieved evidence when explicitly used.

## What Not To Share

Do not share:

- passwords
- client secrets
- API keys
- access tokens
- refresh tokens
- runtime DB files
- FAISS/index files
- cache folders
- logs with private paths
- user emails or documents
- screenshots showing real accounts or private data
