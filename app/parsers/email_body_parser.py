from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.parsers.base import ParsedDocument, ParsedSection, clean_text


TRACKING_PARAMS = {
    "gclid", "fbclid", "trk", "trackingid", "refid", "midtoken", "midsig",
    "lipi", "trkemail", "otptoken", "eid", "mc_cid", "mc_eid",
}
BOILERPLATE_PATTERNS = (
    "unsubscribe", "manage alerts", "view in browser", "privacy policy",
    "this email was intended for", "you are receiving this email",
)


class EmailBodyParser:
    name = "gmail_email_body"
    version = "2.2"

    def __init__(self) -> None:
        self.metadata: dict = {}

    def set_source_metadata(self, metadata: dict) -> None:
        self.metadata = metadata or {}

    def parse(self, path: Path, document_id: str) -> ParsedDocument:
        raw = path.read_text(encoding="utf-8", errors="replace")
        blocks = normalize_email_blocks(raw)
        sections = email_sections(blocks, self.metadata)
        if not sections:
            sections = [ParsedSection("email", provenance_prefix(self.metadata), raw_text=raw, extraction_method="EMAIL_TEXT")]
        return ParsedDocument(document_id, self.name, self.version, sections, metadata={k: str(v) for k, v in self.metadata.items() if k in {"subject", "from", "to", "date", "account", "gmail_message_id", "gmail_thread_id"}})


class _VisibleHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.anchor_href: str | None = None
        self.anchor_text: list[str] = []
        self.blocks: list[str] = []
        self.current: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        attrs = dict(attrs or [])
        if tag in {"script", "style", "noscript", "svg"}:
            self.hidden += 1
            return
        if tag == "img" and _is_tracking_pixel(attrs):
            return
        if tag == "a":
            self.anchor_href = attrs.get("href")
            self.anchor_text = []
            return
        if tag in {"h1", "h2", "h3", "h4", "p", "li", "tr", "table", "section", "article", "div", "br"}:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "svg"}:
            self.hidden = max(0, self.hidden - 1)
            return
        if tag == "a":
            text = normalize_spaces(" ".join(self.anchor_text))
            canonical = clean_url(self.anchor_href or "")
            if text:
                self.current.append(text)
                if canonical and canonical not in text:
                    self.current.append(canonical)
            elif canonical:
                self.current.append(canonical)
            self.anchor_href = None
            self.anchor_text = []
            return
        if tag in {"h1", "h2", "h3", "h4", "p", "li", "tr", "table", "section", "article", "div"}:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self.hidden:
            return
        text = normalize_spaces(data)
        if not text:
            return
        if self.anchor_href is not None:
            self.anchor_text.append(text)
        else:
            self.current.append(text)

    def close(self) -> None:
        super().close()
        self._flush()

    def _flush(self) -> None:
        text = normalize_spaces(" ".join(self.current))
        self.current = []
        if text:
            self.blocks.append(clean_inline_urls(text))


def normalize_email_blocks(raw: str) -> list[str]:
    if looks_like_html(raw):
        parser = _VisibleHTMLParser()
        parser.feed(raw)
        parser.close()
        blocks = parser.blocks
    else:
        blocks = [clean_inline_urls(line) for line in raw.replace("\r", "\n").split("\n")]
    return merge_email_blocks([block for block in blocks if keep_block(block)])


def email_sections(blocks: list[str], metadata: dict) -> list[ParsedSection]:
    subject = str(metadata.get("subject") or "")
    suffix = provenance_suffix(metadata)
    grouped = group_blocks(blocks, subject)
    sections = []
    for index, group in enumerate(grouped):
        job_card = extract_job_card(group, metadata)
        body = job_card_text(job_card, group) if job_card else "\n".join(group)
        text = clean_text(body + ("\n\n" + suffix if suffix else ""))
        relevance = subject_relevance(subject, "\n".join(group))
        structured = {"subject_section_relevance": relevance, "email_section_index": index, "parent_email_subject": subject}
        if job_card:
            structured.update(job_card)
        section_type = "JOB_CARD" if job_card else "email"
        sections.append(ParsedSection(section_type, text, raw_text="\n".join(group), extraction_method="EMAIL_TEXT", confidence=relevance, structured_data=json.dumps(structured)))
    return sections


def group_blocks(blocks: list[str], subject: str) -> list[list[str]]:
    groups: list[list[str]] = []
    current: list[str] = []
    for block in blocks:
        starts_card = _looks_like_job_title(block) or (not current and subject and subject_relevance(subject, block) >= 0.5)
        if current and starts_card:
            groups.append(current)
            current = []
        current.append(block)
        if len("\n".join(current)) > 900:
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


def extract_job_card(group: list[str], metadata: dict) -> dict | None:
    if not is_job_context(group, metadata):
        return None
    clean_blocks = [normalize_spaces(block) for block in group if normalize_spaces(block)]
    title_index = next((i for i, block in enumerate(clean_blocks) if _looks_like_job_title(block)), None)
    if title_index is None:
        return None
    title = clean_blocks[title_index]
    company = next((block for block in clean_blocks[title_index + 1:] if _looks_like_company(block)), "")
    location = next((block for block in clean_blocks[title_index + 1:] if _looks_like_location(block)), "")
    job_url = next((block for block in clean_blocks if _looks_like_job_url(block)), "")
    display_title = title + (f" \u2014 {company}" if company else "")
    result = {
        "section_type": "JOB_CARD",
        "section_title": display_title,
        "job_title": title,
        "parent_email_subject": str(metadata.get("subject") or ""),
    }
    if company:
        result["company"] = company
    if location:
        result["location"] = location
    if job_url:
        result["job_url"] = job_url
    return result


def is_job_context(group: list[str], metadata: dict) -> bool:
    haystack = " ".join([str(metadata.get("from") or ""), str(metadata.get("subject") or ""), *group]).lower()
    return any(term in haystack for term in ("linkedin job alerts", "job alert", "apply", "view job", "hiring", "career", "recruiter", "indeed", "handshake"))


def job_card_text(job_card: dict, group: list[str]) -> str:
    lines = [job_card["job_title"]]
    for key in ("company", "location"):
        if job_card.get(key):
            lines.append(job_card[key])
    for block in group:
        normalized = normalize_spaces(block)
        lower = normalized.lower()
        if lower in {line.lower() for line in lines}:
            continue
        if _looks_like_job_url(normalized):
            continue
        if "apply" in lower or "view job" in lower:
            lines.append(normalized)
    return "\n".join(lines)


def merge_email_blocks(blocks: list[str]) -> list[str]:
    merged = []
    for block in blocks:
        if merged and len(merged[-1]) < 40 and len(block) < 120 and not _looks_like_job_title(block) and not _looks_like_job_title(merged[-1]) and not _looks_like_company(merged[-1]) and not _looks_like_location(block):
            merged[-1] = normalize_spaces(merged[-1] + " " + block)
        else:
            merged.append(block)
    return merged


def clean_inline_urls(text: str) -> str:
    return re.sub(r"https?://\S+", lambda m: clean_url(m.group(0)), text)


def clean_url(url: str) -> str:
    if not url.startswith(("http://", "https://")):
        return ""
    parsed = urlsplit(url.rstrip(").,;]"))
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if not is_tracking_param(k)]
    cleaned = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(params), ""))
    display = cleaned.replace("https://", "").replace("http://", "")
    if len(display) > 96:
        display = display[:93] + "..."
    return display


def is_tracking_param(name: str) -> bool:
    lower = name.lower()
    return lower.startswith("utm_") or lower in TRACKING_PARAMS


def keep_block(block: str) -> bool:
    text = normalize_spaces(block)
    if not text or len(text) < 2:
        return False
    if re.fullmatch(r"[-=_* ]{5,}", text):
        return False
    lower = text.lower()
    if any(pattern in lower for pattern in BOILERPLATE_PATTERNS) and len(text) < 180:
        return False
    if url_tracking_ratio(text) > 0.35:
        return False
    return True


def url_tracking_ratio(text: str) -> float:
    urls = re.findall(r"https?://\S+", text)
    tracking = sum(len(url) for url in urls if any(token.lower() in url.lower() for token in TRACKING_PARAMS))
    token_noise = sum(text.lower().count(token.lower()) * len(token) for token in TRACKING_PARAMS)
    return (tracking + token_noise) / max(1, len(text))


def subject_relevance(subject: str, text: str) -> float:
    subject_terms = meaningful_terms(subject)
    text_terms = meaningful_terms(text)
    if not subject_terms:
        return 0.0
    return len(subject_terms & text_terms) / len(subject_terms)


def meaningful_terms(text: str) -> set[str]:
    stop = {"the", "and", "for", "your", "with", "from", "at", "to", "in", "of", "a", "an"}
    return {token.lower() for token in re.findall(r"[A-Za-z][A-Za-z0-9]+", text) if len(token) > 2 and token.lower() not in stop}


def provenance_prefix(metadata: dict) -> str:
    lines = []
    for label, key in (("Subject", "subject"), ("From", "from"), ("To", "to"), ("Date", "date"), ("Gmail account", "account")):
        value = metadata.get(key)
        if value:
            lines.append(f"{label}: {value}")
    categories = metadata.get("matched_categories") or []
    if categories:
        lines.append("Gmail categories: " + ", ".join(str(x) for x in categories))
    return "\n".join(lines)


def provenance_suffix(metadata: dict) -> str:
    parts = []
    subject = metadata.get("subject")
    sender = metadata.get("from")
    date = metadata.get("date")
    categories = metadata.get("matched_categories") or []
    if subject:
        parts.append(f"Subject: {subject}")
    if sender:
        parts.append(f"From: {sender}")
    if date:
        parts.append(f"Date: {date}")
    if categories:
        parts.append("Gmail categories: " + ", ".join(str(x) for x in categories))
    return "Email details: " + " | ".join(parts) if parts else ""


def normalize_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def looks_like_html(raw: str) -> bool:
    return re.search(r"<\s*(html|body|div|p|table|tr|td|a|span|br|h[1-6])\b", raw, re.I) is not None


def _looks_like_job_title(block: str) -> bool:
    lower = block.lower()
    if any(phrase in lower for phrase in ("job alert", "new jobs match", "match your preferences", "recommended jobs")):
        return False
    return any(term in lower for term in ("analyst", "engineer", "developer", "manager", "consultant", "officer")) and len(block) < 180


def _looks_like_company(block: str) -> bool:
    lower = block.lower()
    if len(block) > 120 or _looks_like_job_title(block) or _looks_like_job_url(block):
        return False
    if any(word in lower for word in ("apply", "view job", "connection", "connections", "remote", "hybrid", "onsite")):
        return False
    return bool(re.search(r"[A-Za-z]", block))


def _looks_like_location(block: str) -> bool:
    lower = block.lower()
    if len(block) > 140 or _looks_like_job_url(block):
        return False
    return any(token in lower for token in ("mumbai", "india", "remote", "hybrid", "onsite", "metropolitan", "region", "united states", "usa", "new york", "san francisco", "bengaluru", "pune", "delhi"))


def _looks_like_job_url(block: str) -> bool:
    lower = block.lower()
    return "linkedin.com/comm/jobs" in lower or "linkedin.com/jobs" in lower or lower.startswith(("www.linkedin.com/jobs", "linkedin.com/jobs"))


def _is_tracking_pixel(attrs: dict) -> bool:
    src = str(attrs.get("src") or "").lower()
    width = str(attrs.get("width") or "")
    height = str(attrs.get("height") or "")
    return (width in {"1", "0"} and height in {"1", "0"}) or "track" in src or "pixel" in src
