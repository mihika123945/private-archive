from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
import re

NATIVE_CATEGORY_QUERY = {
    "PERSONAL": "category:personal",
    "SOCIAL": "category:social",
    "PROMOTIONS": "category:promotions",
    "UPDATES": "category:updates",
    "FORUMS": "category:forums",
}

FINANCIAL_TERMS = (
    "statement", "account statement", "monthly statement", "bank statement",
    "credit card statement", "investment statement", "brokerage statement",
    "transaction", "payment", "payment reminder", "invoice", "receipt", "balance",
    "credit card", "debit", "mortgage", "loan payment", "premium due",
    "insurance policy", "tax", "1099", "w-2", "payroll",
)

JOB_TERMS = (
    "job", "career", "recruiter", "recruiting", "interview", "application",
    "applied", "candidate", "hiring", "position", "role", "opportunity",
    "resume", "assessment", "offer", "apply", "job alert", "linkedin job alerts",
    "indeed", "handshake",
)

JOB_SENDER_TERMS = (
    "linkedin job alerts", "indeed", "handshake", "recruiter", "recruiting",
    "talent", "careers", "jobs",
)

CONTENT_ACCESS_MODES = ("metadata_only", "email_body", "attachments_only", "email_body_attachments")


@dataclass(frozen=True)
class GmailAccessPolicy:
    account_id: str
    selected_categories: list[str] = field(default_factory=list)
    selected_custom_label_ids: list[str] = field(default_factory=list)
    content_access_mode: str = "metadata_only"
    date_from: str | None = None
    date_to: str | None = None
    exclude_spam: bool = True
    exclude_trash: bool = True


def normalize_category(value: str) -> str:
    return value.strip().upper().replace(" ", "_").replace("/", "_").replace("-", "_")


def gmail_date_query(date_from: str | None, date_to: str | None) -> list[str]:
    parts = []
    if date_from:
        start = date.fromisoformat(date_from)
        parts.append(f"after:{(start - timedelta(days=1)).strftime('%Y/%m/%d')}")
    if date_to:
        end = date.fromisoformat(date_to)
        parts.append(f"before:{(end + timedelta(days=1)).strftime('%Y/%m/%d')}")
    return parts


def base_query(policy: GmailAccessPolicy) -> str:
    parts = gmail_date_query(policy.date_from, policy.date_to)
    if policy.exclude_spam:
        parts.append("-in:spam")
    if policy.exclude_trash:
        parts.append("-in:trash")
    return " ".join(parts).strip()


def category_queries(policy: GmailAccessPolicy) -> list[tuple[str, str, str]]:
    base = base_query(policy)
    queries: list[tuple[str, str, str]] = []
    for raw in policy.selected_categories:
        category = normalize_category(raw)
        if category in NATIVE_CATEGORY_QUERY:
            queries.append((category, "native Gmail category", " ".join(x for x in (base, NATIVE_CATEGORY_QUERY[category]) if x).strip()))
        elif category == "FINANCIAL":
            queries.append((category, "metadata heuristic", " ".join(x for x in (base, _or_query(FINANCIAL_TERMS)) if x).strip()))
        elif category in {"JOB_CAREER", "JOB", "CAREER"}:
            queries.append(("JOB_CAREER", "metadata heuristic", " ".join(x for x in (base, _or_query(JOB_TERMS)) if x).strip()))
        elif category in {"OTHER_CUSTOM", "OTHER", "CUSTOM"}:
            continue
    for label_id in policy.selected_custom_label_ids:
        queries.append((f"LABEL:{label_id}", "custom Gmail label", " ".join(x for x in (base, f"label:{label_id}") if x).strip()))
    if not queries:
        queries.append(("ALL_SELECTED", "base filters only", base))
    return queries


def classify_metadata(subject: str, sender: str, label_ids: list[str], selected_categories: list[str], selected_custom_label_ids: list[str]) -> tuple[list[str], list[str]]:
    categories = []
    reasons = []
    normalized_selected = {normalize_category(x) for x in selected_categories}
    labels = set(label_ids)
    native_by_label = {
        "CATEGORY_PERSONAL": "PERSONAL",
        "CATEGORY_SOCIAL": "SOCIAL",
        "CATEGORY_PROMOTIONS": "PROMOTIONS",
        "CATEGORY_UPDATES": "UPDATES",
        "CATEGORY_FORUMS": "FORUMS",
    }
    for label, category in native_by_label.items():
        if category in normalized_selected and label in labels:
            categories.append(category)
            reasons.append(f"Gmail label {label}")
    job_reason = metadata_term_reason(subject, sender, JOB_TERMS, JOB_SENDER_TERMS)
    financial_reason = metadata_term_reason(subject, sender, FINANCIAL_TERMS)
    if "FINANCIAL" in normalized_selected and financial_reason:
        categories.append("FINANCIAL")
        reasons.append(financial_reason)
    if normalized_selected & {"JOB_CAREER", "JOB", "CAREER"}:
        if job_reason:
            categories.append("JOB_CAREER")
            reasons.append(job_reason)
    for label_id in selected_custom_label_ids:
        if label_id in labels:
            categories.append(f"LABEL:{label_id}")
            reasons.append(f"Gmail label {label_id}")
    return _dedupe(categories), _dedupe(reasons)


def metadata_term_reason(subject: str, sender: str, terms: tuple[str, ...], sender_terms: tuple[str, ...] | None = None) -> str | None:
    haystacks = (("subject", subject.lower(), terms), ("sender", sender.lower(), sender_terms or terms))
    for field, text, field_terms in haystacks:
        for term in field_terms:
            pattern = r"(?<![a-z0-9])" + re.escape(term.lower()) + r"(?![a-z0-9])"
            if re.search(pattern, text):
                return f"{field} contains {term}"
    return None


def _or_query(terms: tuple[str, ...]) -> str:
    safe = [f'"{term}"' if " " in term else term for term in terms]
    return "{" + " ".join(safe) + "}"


def _dedupe(values: list[str]) -> list[str]:
    seen = set()
    result = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result
