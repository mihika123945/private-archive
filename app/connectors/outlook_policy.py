from __future__ import annotations

from dataclasses import dataclass, field


OUTLOOK_CONTENT_MODES = {"metadata_only", "email_body", "attachments_only", "email_body_attachments"}
OUTLOOK_APP_CATEGORIES = ("FINANCIAL", "JOB_CAREER", "PERSONAL", "OTHER")


@dataclass(frozen=True)
class OutlookAccessPolicy:
    account_id: str
    folder_ids: list[str] = field(default_factory=lambda: ["inbox"])
    categories: list[str] = field(default_factory=list)
    app_categories: list[str] = field(default_factory=list)
    sender_domain: str = ""
    subject_keyword: str = ""
    content_access_mode: str = "metadata_only"
    date_from: str | None = None
    date_to: str | None = None
    all_mail: bool = False

    def normalized_mode(self) -> str:
        return self.content_access_mode if self.content_access_mode in OUTLOOK_CONTENT_MODES else "metadata_only"


def graph_filter(policy: OutlookAccessPolicy) -> str:
    parts = []
    if policy.date_from:
        parts.append(f"receivedDateTime ge {policy.date_from}T00:00:00Z")
    if policy.date_to:
        parts.append(f"receivedDateTime le {policy.date_to}T23:59:59Z")
    for category in policy.categories:
        escaped = category.replace("'", "''")
        parts.append(f"categories/any(c:c eq '{escaped}')")
    return " and ".join(parts)


def classify_outlook_metadata(subject: str, sender: str, native_categories: list[str], wanted: list[str]) -> tuple[list[str], list[str]]:
    if not wanted:
        return [], []
    text = f"{subject} {sender} {' '.join(native_categories)}".lower()
    detected: list[str] = []
    reasons: list[str] = []
    rules = {
        "FINANCIAL": ("invoice", "receipt", "bank", "statement", "payment", "tax", "finance"),
        "JOB_CAREER": ("job", "career", "interview", "application", "recruit", "hiring", "offer"),
        "PERSONAL": ("family", "personal", "friend", "birthday"),
    }
    for category in wanted:
        if category == "OTHER":
            continue
        terms = rules.get(category, ())
        matched = next((term for term in terms if term in text), None)
        if matched:
            detected.append(category)
            reasons.append(f"matched app-defined {category} term: {matched}")
    if not detected and "OTHER" in wanted:
        detected.append("OTHER")
        reasons.append("no app-defined category matched")
    return detected, reasons
