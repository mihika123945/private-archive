from __future__ import annotations

from urllib.parse import parse_qs, urlparse

from app.connectors.outlook import OutlookConnector, friendly_account_label
from app.connectors.outlook_config import OutlookOAuthConfig
from app.connectors.outlook_oauth import (
    OUTLOOK_KEYRING_SERVICE,
    OUTLOOK_SCOPES,
    OutlookOAuthClient,
    load_outlook_token,
    outlook_refresh_username,
    store_outlook_token,
    validate_outlook_token_response,
)
from app.database import MetadataRepository
from app.ui.outlook_ui import is_outlook_admin_consent_error, outlook_account_options, outlook_state_matches, safe_outlook_oauth_error


class MemoryStore:
    def __init__(self) -> None:
        self.values = {}
        self.secrets = {}
        self.secret_writes = []

    def get(self, service: str, account: str) -> dict | None:
        return self.values.get((service, account))

    def set(self, service: str, account: str, value: dict) -> None:
        self.values[(service, account)] = dict(value)

    def get_secret(self, service: str, account: str) -> str | None:
        return self.secrets.get((service, account))

    def set_secret(self, service: str, account: str, value: str) -> None:
        self.secret_writes.append((service, account, value))
        self.secrets[(service, account)] = value

    def delete(self, service: str, account: str) -> None:
        self.values.pop((service, account), None)
        self.secrets.pop((service, account), None)


class StubOutlookOAuthClient(OutlookOAuthClient):
    def _post(self, payload: dict) -> dict:
        return {
            "access_token": "access-secret",
            "refresh_token": "refresh-secret",
            "expires_in": 3600,
            "scope": " ".join(OUTLOOK_SCOPES),
            "token_type": "Bearer",
        }


class FakeGraphAPI:
    def __init__(self) -> None:
        self.calls = []

    def request(self, method: str, path: str, params: dict | None = None, body: bytes | None = None):
        self.calls.append((method, path, params or {}, body))
        if path == "/me":
            assert params == {"$select": "id,displayName,mail,userPrincipalName"}
            return {"id": "user-id", "displayName": "User Example", "mail": "user@outlook.com", "userPrincipalName": "user@outlook.com"}
        if path == "/me/messages":
            assert "body" not in params.get("$select", "")
            assert "bodyPreview" not in params.get("$select", "")
            assert "attachments" not in params.get("$select", "")
            return {
                "value": [
                    {
                        "id": "message-1",
                        "conversationId": "conversation-1",
                        "receivedDateTime": "2026-08-21T10:00:00Z",
                        "from": {"emailAddress": {"address": "sender@example.com", "name": "Sender"}},
                        "toRecipients": [{"emailAddress": {"address": "user@outlook.com"}}],
                        "subject": "Metadata only",
                        "categories": ["Blue"],
                        "hasAttachments": True,
                    }
                ]
            }
        raise AssertionError((method, path, params, body))


def repo(tmp_path):
    r = MetadataRepository(tmp_path / "state.db")
    r.initialize()
    return r


def outlook_config() -> OutlookOAuthConfig:
    return OutlookOAuthConfig("client-id", "client-secret", "http://localhost:8501", "common", "test")


def test_outlook_oauth_url_uses_common_and_read_only_scopes():
    session = OutlookOAuthClient(outlook_config(), MemoryStore()).begin()
    parsed = urlparse(session.authorization_url)
    params = parse_qs(parsed.query)

    assert parsed.netloc == "login.microsoftonline.com"
    assert parsed.path == "/common/oauth2/v2.0/authorize"
    assert params["client_id"] == ["client-id"]
    assert params["redirect_uri"] == ["http://localhost:8501"]
    assert params["response_type"] == ["code"]
    assert params["prompt"] == ["select_account"]
    assert set(params["scope"][0].split()) == set(OUTLOOK_SCOPES)
    assert {"Mail.ReadWrite", "Mail.Send", "Files.Read", "Calendars.Read"}.isdisjoint(params["scope"][0].split())


def test_outlook_oauth_state_validation():
    assert outlook_state_matches({"state": "abc"}, "abc")
    assert not outlook_state_matches({"state": "abc"}, "wrong")
    assert not outlook_state_matches(None, "abc")


def test_outlook_admin_consent_error_classification():
    assert is_outlook_admin_consent_error("consent_required", "AADSTS65001: The user or administrator has not consented.")
    assert is_outlook_admin_consent_error("admin_consent_required")
    assert is_outlook_admin_consent_error(RuntimeError("User consent is disabled by organization policy."))
    assert is_outlook_admin_consent_error("This app needs admin approval before it can access resources.")
    assert not is_outlook_admin_consent_error("access_denied", "The user cancelled sign-in.")
    assert not is_outlook_admin_consent_error(TimeoutError("network timeout"))


def test_outlook_safe_oauth_error_redacts_secret_like_values():
    rendered = safe_outlook_oauth_error("error=consent_required&code=abc123&client_secret=s3cr3t access_token=live-access-value refresh_token=live-refresh-value")

    assert "consent_required" in rendered
    assert "abc123" not in rendered
    assert "s3cr3t" not in rendered
    assert "live-access-value" not in rendered
    assert "live-refresh-value" not in rendered


def test_outlook_token_exchange_does_not_write_store_until_explicit_storage():
    store = MemoryStore()
    token = StubOutlookOAuthClient(outlook_config(), store, account="outlook:user-id").exchange_code("code-secret")

    assert token["access_token"] == "access-secret"
    assert store.values == {}
    assert store.secrets == {}


def test_outlook_refresh_token_is_stored_securely_as_string_only():
    store = MemoryStore()
    token = {"access_token": "access-secret", "refresh_token": "refresh-secret", "expires_in": 3600, "scope": " ".join(OUTLOOK_SCOPES)}

    store_outlook_token(store, "outlook:user-id", token)

    assert store.secret_writes == [(OUTLOOK_KEYRING_SERVICE, outlook_refresh_username("outlook:user-id"), "refresh-secret")]
    assert load_outlook_token(store, "outlook:user-id")["refresh_token"] == "refresh-secret"
    assert "access-secret" not in str(store.secrets)
    assert store.values == {}


def test_outlook_missing_mail_read_scope_is_rejected():
    token = {"access_token": "access-secret", "refresh_token": "refresh-secret", "scope": "openid profile offline_access User.Read"}

    try:
        validate_outlook_token_response(token)
    except RuntimeError as error:
        assert "Mail.Read" in str(error)
    else:
        raise AssertionError("missing Mail.Read should fail")


def test_outlook_me_identity_and_friendly_labels_for_personal_and_work():
    personal = {"id": "1", "display_name": "Personal", "mail": "person@hotmail.com", "user_principal_name": "person@hotmail.com"}
    work = {"id": "2", "display_name": "Work User", "mail": None, "user_principal_name": "work@company.com"}
    fallback = {"id": "3", "display_name": "Display Only", "mail": None, "user_principal_name": None}

    assert friendly_account_label(personal) == "person@hotmail.com"
    assert friendly_account_label(work) == "work@company.com"
    assert friendly_account_label(fallback) == "Display Only"


def test_outlook_connector_profile_uses_graph_me_select():
    connector = OutlookConnector("outlook:user-id", token_provider=lambda: "token")
    api = FakeGraphAPI()
    connector.api = api

    profile = connector.profile()

    assert profile["id"] == "user-id"
    assert profile["mail"] == "user@outlook.com"
    assert api.calls == [("GET", "/me", {"$select": "id,displayName,mail,userPrincipalName"}, None)]


def test_outlook_metadata_preview_does_not_request_body_or_attachments():
    connector = OutlookConnector("outlook:user-id", token_provider=lambda: "token")
    api = FakeGraphAPI()
    connector.api = api

    messages = connector.recent_message_metadata(10)

    assert len(messages) == 1
    assert messages[0].subject == "Metadata only"
    assert messages[0].has_attachments is True
    assert connector.bodies_retrieved == 0
    assert connector.attachments_downloaded == 0
    assert api.calls[0][1] == "/me/messages"


def test_outlook_multiple_account_records_are_supported(tmp_path):
    r = repo(tmp_path)
    r.ensure_connector("outlook:personal", "outlook", "Outlook (personal@outlook.com)", "CONNECTED")
    r.ensure_connector_account("outlook:personal", "outlook:personal", "personal-id", "CONNECTED", "keyring:outlook:personal", {"scopes": OUTLOOK_SCOPES})
    r.ensure_connector("outlook:work", "outlook", "Outlook (work@company.com)", "CONNECTED")
    r.ensure_connector_account("outlook:work", "outlook:work", "work-id", "CONNECTED", "keyring:outlook:work", {"scopes": OUTLOOK_SCOPES})
    with r.connect() as db:
        db.execute("UPDATE connector_accounts SET email_address='personal@outlook.com' WHERE account_id='outlook:personal'")
        db.execute("UPDATE connector_accounts SET email_address='work@company.com' WHERE account_id='outlook:work'")
        rows = [dict(row) for row in db.execute("SELECT * FROM connector_accounts WHERE account_id LIKE 'outlook:%' ORDER BY account_id").fetchall()]

    options, labels = outlook_account_options(rows)

    assert options == ["outlook:personal", "outlook:work"]
    assert labels == {"outlook:personal": "personal@outlook.com", "outlook:work": "work@company.com"}


def test_outlook_second_account_creation_preserves_existing_account(tmp_path):
    r = repo(tmp_path)
    r.ensure_connector("outlook:personal-id", "outlook", "Outlook (personal@example.com)", "CONNECTED")
    r.ensure_connector_account("outlook:personal-id", "outlook:personal-id", "personal-id", "CONNECTED", "keyring:personal", {"scopes": OUTLOOK_SCOPES})
    with r.connect() as db:
        db.execute("UPDATE connector_accounts SET email_address='personal@example.com',display_name='Personal' WHERE account_id='outlook:personal-id'")

    profile = {"id": "work-id", "display_name": "Work User", "mail": None, "user_principal_name": "work@example.edu"}
    account_id = f"outlook:{profile['id']}"
    connector_id = f"outlook:{profile['id']}"
    r.ensure_connector(connector_id, "outlook", "Outlook (work@example.edu)", "CONNECTED")
    r.ensure_connector_account(account_id, connector_id, profile["id"], "CONNECTED", "keyring:work", {"scopes": OUTLOOK_SCOPES})
    with r.connect() as db:
        db.execute("UPDATE connector_accounts SET email_address=?,display_name=? WHERE account_id=?", (profile["user_principal_name"], profile["display_name"], account_id))
        rows = db.execute("SELECT account_id,email_address FROM connector_accounts WHERE account_id LIKE 'outlook:%' ORDER BY email_address").fetchall()

    assert len(rows) == 2
    assert {row["email_address"] for row in rows} == {"personal@example.com", "work@example.edu"}


def test_outlook_existing_identity_reconnect_updates_without_duplicate(tmp_path):
    r = repo(tmp_path)
    account_id = "outlook:work-id"
    r.ensure_connector(account_id, "outlook", "Outlook (old)", "DISCONNECTED")
    r.ensure_connector_account(account_id, account_id, "work-id", "DISCONNECTED", "keyring:old", {"scopes": OUTLOOK_SCOPES})

    r.ensure_connector(account_id, "outlook", "Outlook (work@example.edu)", "CONNECTED")
    r.ensure_connector_account(account_id, account_id, "work-id", "CONNECTED", "keyring:new", {"scopes": OUTLOOK_SCOPES})
    with r.connect() as db:
        db.execute("UPDATE connector_accounts SET email_address='work@example.edu',display_name='Work User' WHERE account_id=?", (account_id,))
        count = db.execute("SELECT COUNT(*) FROM connector_accounts WHERE account_id=?", (account_id,)).fetchone()[0]
        row = db.execute("SELECT auth_status,credential_ref,email_address FROM connector_accounts WHERE account_id=?", (account_id,)).fetchone()

    assert count == 1
    assert row["auth_status"] == "CONNECTED"
    assert row["credential_ref"] == "keyring:new"
    assert row["email_address"] == "work@example.edu"


def test_outlook_preview_does_not_create_processing_records(tmp_path):
    r = repo(tmp_path)
    connector = OutlookConnector("outlook:user-id", token_provider=lambda: "token")
    connector.api = FakeGraphAPI()

    connector.recent_message_metadata(5)

    with r.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM source_items WHERE connector_type='outlook'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM processing_jobs").fetchone()[0] == 0
        chunks = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks'").fetchone()
        embeddings = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'").fetchone()
        assert chunks is None or db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
        assert embeddings is None or db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 0
