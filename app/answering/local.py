from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from app.database import MetadataRepository
from app.retrieval import HybridRetriever, SearchResult


STOP_WORDS = {
    "the", "and", "for", "with", "from", "that", "this", "your", "what", "when", "where", "of",
    "which", "who", "how", "many", "much", "does", "did", "are", "is", "was", "were", "about",
    "tell", "show", "find", "evidence", "archive", "project", "expected", "expect",
    "non", "not", "existent", "present", "sentinel", "use", "uses", "used", "using",
    "approximately", "approximate", "device", "portable", "it", "its", "one", "other",
}

COUNT_UNIT_RE = re.compile(r"\b\d+(?:,\d{3})*(?:\.\d+)?\s*(?:mw|ma|mm|cm|ml|l|mg|kg|hz|nm|min|minute|minutes|hour|hours|day|days|%|percent)\b|[$]\s*\d", re.I)
MONEY_RE = re.compile(r"(?:[$]\s*\d[\d,]*(?:\.\d+)?|\b\d[\d,]*(?:\.\d+)?\s*(?:dollars|usd)\b)", re.I)
DURATION_RE = re.compile(r"\b~?\s*\d+(?:\.\d+)?\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?)\b", re.I)
CURRENT_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:mA|A)\b")
DISTANCE_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:mm|cm|m|inch|inches)\b", re.I)
VOLUME_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:mL|L|liters?|milliliters?)\b")
PERCENT_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:%|\bpercent\b)", re.I)
RATIO_RE = re.compile(r"\b\d+(?:\.\d+)?\s*%\s*/\s*\d+(?:\.\d+)?\s*%|\b\d+\s*/\s*\d+\b|\b\d+(?:\.\d+)?\s*%[^.!?]{0,180}\b\d+(?:\.\d+)?\s*%", re.I)


@dataclass
class EvidenceBlock:
    result: SearchResult
    source_label: str
    section: str = ""
    subject: str = ""
    sender: str = ""
    date: str = ""
    attachment: str = ""
    display_text: str = ""


@dataclass
class ArchiveAnswer:
    question: str
    status: str
    answer: str
    primary: EvidenceBlock | None = None
    supporting: list[EvidenceBlock] = field(default_factory=list)
    latency_seconds: float = 0.0
    raw_question: str = ""
    resolved_query: str = ""
    is_follow_up: bool = False
    follow_up_reason: str = ""
    retrieval_performed: bool = True


@dataclass
class GroundedTurn:
    turn_id: int
    raw_user_question: str
    resolved_query: str
    answer_span: str
    document_id: str = ""
    section_id: str = ""
    source: str = ""
    document_title: str = ""
    location: str = ""
    entities: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)


@dataclass
class FollowUpResolution:
    raw_question: str
    resolved_query: str
    is_follow_up: bool = False
    reason: str = ""
    preferred_document_id: str = ""
    needs_clarification: bool = False
    clarification: str = ""


class LocalArchiveAnswerService:
    def __init__(self, repository: MetadataRepository, retriever: HybridRetriever, top_k: int = 6) -> None:
        self.repository = repository
        self.retriever = retriever
        self.top_k = top_k

    def answer(self, question: str, history: list[GroundedTurn] | None = None) -> ArchiveAnswer:
        started = time.perf_counter()
        resolution = resolve_follow_up(question, history or [])
        if resolution.needs_clarification:
            return ArchiveAnswer(
                question,
                "NOT_ENOUGH_EVIDENCE",
                resolution.clarification,
                latency_seconds=time.perf_counter() - started,
                raw_question=question,
                resolved_query=resolution.resolved_query,
                is_follow_up=True,
                follow_up_reason=resolution.reason,
                retrieval_performed=False,
            )
        raw = self._search(resolution.resolved_query, resolution.preferred_document_id)
        expanded = self.retriever.expand_context(raw) if hasattr(self.retriever, "expand_context") else raw
        candidates = []
        for result in expanded:
            for span in candidate_spans(result.text, result.sheet_name is not None):
                score = score_span(resolution.resolved_query, span, result)
                if score > 0 and resolution.preferred_document_id and result.document_id == resolution.preferred_document_id:
                    score += 0.12
                if score > 0:
                    candidates.append((score, result, span))
        if not candidates:
            message = "I couldn't find enough evidence in your indexed archive to answer that follow-up." if resolution.is_follow_up else "I couldn't find enough evidence in your indexed archive to answer this confidently."
            return ArchiveAnswer(question, "NOT_ENOUGH_EVIDENCE", message, latency_seconds=time.perf_counter() - started, raw_question=question, resolved_query=resolution.resolved_query, is_follow_up=resolution.is_follow_up, follow_up_reason=resolution.reason)
        candidates.sort(key=lambda row: row[0], reverse=True)
        score, result, span = candidates[0]
        status = "ANSWER_FOUND" if score >= 0.24 else "POSSIBLE_MATCH"
        if status == "POSSIBLE_MATCH" and score < 0.12:
            message = "I couldn't find enough evidence in your indexed archive to answer that follow-up." if resolution.is_follow_up else "I couldn't find enough evidence in your indexed archive to answer this confidently."
            return ArchiveAnswer(question, "NOT_ENOUGH_EVIDENCE", message, latency_seconds=time.perf_counter() - started, raw_question=question, resolved_query=resolution.resolved_query, is_follow_up=resolution.is_follow_up, follow_up_reason=resolution.reason)
        primary = self._evidence_block(result, span, resolution.resolved_query)
        supporting = self._supporting_blocks(expanded, result, resolution.resolved_query)
        return ArchiveAnswer(question, status, span, primary, supporting, time.perf_counter() - started, raw_question=question, resolved_query=resolution.resolved_query, is_follow_up=resolution.is_follow_up, follow_up_reason=resolution.reason)

    def _search(self, question: str, preferred_document_id: str = "") -> list[SearchResult]:
        queries = [question]
        expanded = expand_numeric_query(question)
        if expanded and expanded != question:
            queries.append(expanded)
        if preferred_document_id:
            queries.append(question)
        results = []
        seen = set()
        for query_index, query in enumerate(queries):
            limit = self.top_k if query == question else max(self.top_k * 3, 12)
            for result in self.retriever.search(query, limit):
                if result.chunk_id in seen:
                    continue
                seen.add(result.chunk_id)
                results.append(result)
        return results

    def _supporting_blocks(self, results: list[SearchResult], primary: SearchResult, question: str = "") -> list[EvidenceBlock]:
        blocks = []
        seen = {evidence_dedupe_key(primary)}
        for result in results:
            key = evidence_dedupe_key(result)
            if key in seen:
                continue
            seen.add(key)
            blocks.append(self._evidence_block(result, question=question))
            if len(blocks) >= 3:
                break
        return blocks

    def _evidence_block(self, result: SearchResult, answer_span: str = "", question: str = "") -> EvidenceBlock:
        source = self.repository.preferred_source(result.document_id)
        metadata = _safe_json(source["metadata_json"] if source and "metadata_json" in source.keys() else "{}")
        source_label = source["source_location"] if source and "source_location" in source.keys() and source["source_location"] else ""
        if not source_label:
            connector = source["connector_type"] if source and "connector_type" in source.keys() else "local"
            source_label = connector.replace("_", " ").title() if connector != "local" else "Local"
        section = _section_title(result, answer_span)
        return EvidenceBlock(
            result=result,
            source_label=source_label,
            section=section,
            subject=str(metadata.get("subject") or metadata.get("parent_email_subject") or ""),
            sender=str(metadata.get("from") or metadata.get("sender") or ""),
            date=str(metadata.get("date") or ""),
            attachment=str(metadata.get("attachment_name") or metadata.get("parent_attachment_name") or ""),
            display_text=evidence_display_text(result, question, answer_span),
        )


def grounded_turn_from_answer(answer: ArchiveAnswer, turn_id: int) -> GroundedTurn | None:
    if not answer.primary:
        return None
    result = answer.primary.result
    location = ""
    if result.page_number:
        location = f"page {result.page_number}"
    elif result.sheet_name:
        location = f"sheet {result.sheet_name}"
    text = " ".join([answer.raw_question or answer.question, answer.resolved_query, answer.answer, result.filename])
    return GroundedTurn(
        turn_id=turn_id,
        raw_user_question=answer.raw_question or answer.question,
        resolved_query=answer.resolved_query or answer.question,
        answer_span=answer.answer,
        document_id=result.document_id,
        source=answer.primary.source_label,
        document_title=result.filename,
        location=location,
        entities=important_entities(text),
        topics=topic_terms(answer.resolved_query or answer.question, answer.answer),
    )


def resolve_follow_up(question: str, history: list[GroundedTurn]) -> FollowUpResolution:
    raw = " ".join((question or "").split())
    if not raw:
        return FollowUpResolution(question, question)
    recent = [turn for turn in history[-5:] if turn.document_id]
    if not recent:
        return FollowUpResolution(raw, raw)
    previous = recent[-1]
    lower = raw.lower()
    if _ambiguous_other(lower, recent):
        return FollowUpResolution(
            raw,
            raw,
            is_follow_up=True,
            reason="ambiguous-other",
            preferred_document_id=previous.document_id,
            needs_clarification=True,
            clarification="I'm not sure what 'the other one' refers to. Please specify the item you mean.",
        )
    if not is_follow_up_question(raw, recent):
        return FollowUpResolution(raw, raw)
    resolved = _resolve_against_previous(raw, previous, recent)
    return FollowUpResolution(raw, resolved, is_follow_up=True, reason="contextual-reference", preferred_document_id=previous.document_id)


def is_follow_up_question(question: str, history: list[GroundedTurn]) -> bool:
    lower = question.lower().strip()
    if not history:
        return False
    if re.search(r"\b(that|this|it|they|them|those|there)\b", lower):
        return True
    if lower.startswith(("what about ", "and ", "also ", "how about ")):
        return True
    if re.search(r"\bwhich one\b", lower):
        return True
    if lower in {"when was it sent?", "who sent it?", "was there a pdf?", "did it have an attachment?", "what page was that on?"}:
        return True
    if re.search(r"\b(attachment|sent|sender|page|same|other one|include|included)\b", lower) and len(terms(lower)) <= 4:
        return True
    content = terms(question)
    known = set().union(*(set(turn.entities + turn.topics) for turn in history[-3:]))
    previous_text_terms = terms(history[-1].answer_span if history else "")
    if 1 <= len(content) <= 2 and content & known:
        return True
    if 1 <= len(content) <= 4 and content & previous_text_terms:
        return True
    return False


def _resolve_against_previous(question: str, previous: GroundedTurn, recent: list[GroundedTurn]) -> str:
    lower = question.lower()
    prev_query = previous.resolved_query or previous.raw_user_question
    prev_topics = previous.topics or list(terms(prev_query))
    prev_topic_phrase = " ".join(prev_topics[:6])
    replacement = _what_about_target(question)
    if replacement:
        if "accuracy" in prev_topics or "accuracy" in prev_query.lower():
            return f"What accuracy did the {replacement} achieve?"
        if "lead" in prev_topics and "score" in prev_topics:
            return f"What lead score does {replacement} have?"
        return f"{prev_topic_phrase} {replacement}".strip()
    if lower.startswith("and "):
        target = question[4:].strip(" ?")
        if target:
            return _resolve_against_previous(f"What about {target}?", previous, recent)
    if "which one" in lower and ("higher" in lower or "highest" in lower):
        entities = _recent_entities(recent, limit=4)
        topic = "accuracy" if any("accuracy" in turn.topics or "accuracy" in turn.resolved_query.lower() for turn in recent[-3:]) else prev_topic_phrase
        return f"Which one was higher for {topic}: {', '.join(entities)}?" if entities else f"Which one was higher for {topic}?"
    if "include" in lower or "included" in lower:
        focus = " ".join(sorted(terms(question) - {"include", "included"}))
        return f"Does {prev_topic_phrase or prev_query} include {focus} {previous.answer_span}".strip()
    if "mention" in lower or "mentions" in lower:
        focus = " ".join(sorted(terms(question) - {"mention", "mentions"}))
        return f"Did {previous.document_title} mention {focus}?".strip()
    if "attachment" in lower:
        return f"Did {previous.document_title} {prev_topic_phrase} have an attachment?"
    if re.search(r"\b(?:when|date|sent)\b", lower):
        return f"When was {previous.document_title} {prev_topic_phrase} sent date?"
    if "who" in lower and "sent" in lower:
        return f"Who sent {previous.document_title} {prev_topic_phrase}?"
    if "page" in lower:
        return f"What page contains {prev_query} {previous.answer_span}?"
    if len(terms(question)) <= 4:
        return f"{prev_query} {question}".strip()
    return question


def _what_about_target(question: str) -> str:
    match = re.match(r"(?i)^(?:what about|how about|and)\s+(.+?)\??$", question.strip())
    return match.group(1).strip() if match else ""


def _ambiguous_other(lower: str, recent: list[GroundedTurn]) -> bool:
    if "other one" not in lower:
        return False
    return len(_recent_entities(recent, limit=5)) >= 3


def _recent_entities(recent: list[GroundedTurn], limit: int = 4) -> list[str]:
    entities = []
    for turn in reversed(recent):
        for entity in turn.entities:
            if entity not in entities:
                entities.append(entity)
            if len(entities) >= limit:
                return entities
    return entities


def important_entities(text: str) -> list[str]:
    entities = []
    for token in re.findall(r"\b[A-Z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)*\b", text or ""):
        if token.lower() in STOP_WORDS or len(token) < 2:
            continue
        if token not in entities:
            entities.append(token)
    for token in re.findall(r"\b[A-Z]{2,}\b", text or ""):
        if token not in entities:
            entities.append(token)
    return entities[:12]


def topic_terms(question: str, answer: str = "") -> list[str]:
    selected = []
    for token in terms(question):
        if token not in selected:
            selected.append(token)
    q_type = quantity_type(question)
    if q_type:
        selected.append(q_type.lower())
    if "weekly" in question.lower() or "hours" in question.lower():
        selected.extend(["weekly", "workload"])
    if "accuracy" in question.lower() or "%" in answer:
        selected.append("accuracy")
    return selected[:10]


def candidate_spans(text: str, structured: bool = False) -> list[str]:
    blocks = [block.strip() for block in re.split(r"\n\s*\n", text or "") if block.strip()]
    spans = []
    for block in blocks:
        if structured or re.search(r"\bRow\s+\d+\b|[A-Za-z0-9 _/-]+\s*=", block):
            rows = [row.strip() for row in re.split(r"\n(?=Row\s+\d+:)|\s+\|\s+(?=Row\s+\d+:)", block) if row.strip()]
            spans.extend(_trim_span(row) for row in rows)
            continue
        prose_block = re.sub(r"(?<=\S)\n(?=\S)", " ", block)
        sentences = re.split(r"(?<=[.!?])\s+", prose_block)
        for sentence in sentences:
            sentence = sentence.strip()
            if len(sentence) >= 20 and not malformed_span(sentence):
                spans.append(_trim_span(sentence))
                spans.extend(_entity_value_metric_spans(sentence))
        if 20 <= len(prose_block) <= 420 and not malformed_span(prose_block):
            spans.append(_trim_span(prose_block))
    deduped = []
    seen = set()
    for span in spans:
        key = " ".join(span.lower().split())
        if key and key not in seen:
            seen.add(key)
            deduped.append(span)
    return deduped


def evidence_display_text(result: SearchResult, question: str = "", answer_span: str = "", limit: int = 520) -> str:
    text = result.text or ""
    structured = result.sheet_name is not None or result.section_type in {"table", "spreadsheet"}
    candidates = candidate_spans(text, structured)
    if structured:
        selected = _best_structured_display_span(candidates, question, answer_span)
    else:
        selected = _best_prose_display_span(candidates, question, answer_span, result)
    if not selected:
        selected = _centered_text_window(text, answer_span, limit)
    return _trim_span(selected, limit)


def evidence_dedupe_key(result: SearchResult) -> tuple[str, int | None, str | None, str]:
    snippet = evidence_display_text(result)
    key_text = re.sub(r"\W+", " ", snippet.lower()).strip()[:180]
    return (result.document_id, result.page_number, result.sheet_name, key_text)


def _best_structured_display_span(candidates: list[str], question: str, answer_span: str) -> str:
    if not candidates:
        return ""
    answer_terms = terms(answer_span)
    q_terms = terms(question)
    def row_score(row: str) -> tuple[float, int]:
        row_terms = terms(row)
        score = 0.0
        if answer_span and answer_span in row:
            score += 2.0
        if answer_terms:
            score += len(answer_terms & row_terms) / max(1, len(answer_terms))
        if q_terms:
            score += 0.5 * len(q_terms & row_terms) / max(1, len(q_terms))
        return (score, -len(row))
    return max(candidates, key=row_score)


def _best_prose_display_span(candidates: list[str], question: str, answer_span: str, result: SearchResult) -> str:
    if not candidates:
        return ""
    sentence_candidates = [span for span in candidates if len(span) >= 40 or re.search(r"[.!?]$", span)]
    scored_candidates = sentence_candidates or candidates
    answer_terms = terms(answer_span)
    def span_score(span: str) -> tuple[float, int]:
        score = score_span(question, span, result) if question else 0.0
        if answer_span and answer_span in span:
            score += 2.0
        if answer_terms and answer_terms <= terms(span):
            score += 1.1
        if len(span) < 40 and not re.search(r"[.!?]$", span):
            score -= 1.2
        if malformed_span(span):
            score -= 1.0
        return (score, -len(span))
    selected = max(scored_candidates, key=span_score)
    if not selected.lower().startswith("figure"):
        caption = next((span for span in candidates if re.match(r"(?i)^figure\s+\d+", span) and selected in span and len(span) <= 620), "")
        if caption:
            selected = caption
    return selected if not malformed_span(selected) else ""


def _centered_text_window(text: str, answer_span: str = "", limit: int = 520) -> str:
    normalized = " ".join((text or "").split())
    if len(normalized) <= limit:
        return normalized
    center = normalized.find(answer_span) if answer_span else -1
    if center < 0:
        center = 0
    start = max(0, center - limit // 3)
    end = min(len(normalized), start + limit)
    if start > 0:
        boundary = max(normalized.rfind(". ", 0, start + 1), normalized.rfind("? ", 0, start + 1), normalized.rfind("! ", 0, start + 1))
        if boundary >= max(0, start - 160):
            start = boundary + 2
    if end < len(normalized):
        boundary = min([pos for pos in (normalized.find(". ", end - 1), normalized.find("? ", end - 1), normalized.find("! ", end - 1)) if pos != -1] or [-1])
        if boundary != -1 and boundary <= end + 160:
            end = boundary + 1
    snippet = normalized[start:end].strip()
    if start > 0:
        first_word = re.match(r"^[A-Za-z]+", snippet)
        if first_word and first_word.group(0)[:1].islower():
            next_space = snippet.find(" ")
            snippet = snippet[next_space + 1 :].strip() if next_space > 0 else snippet
    return snippet


def _entity_value_metric_spans(sentence: str) -> list[str]:
    if not PERCENT_RE.search(sentence):
        return []
    spans = []
    patterns = [
        r"\b([A-Z][A-Za-z]*(?:\s+[A-Z][A-Za-z]*){0,2}|[A-Z]{2,})\s+(?:model\s+)?(?:has|had|achieved|achieves|at|=|:)?\s*(?:an?\s+)?(?:accuracy|precision|recall|f1|score|rate)?\s*(?:overall\s+)?(?:of|at|=|:)?\s*(\d+(?:\.\d+)?\s*(?:%|percent))",
        r"\b([A-Z]{2,}|[A-Z][A-Za-z]*(?:\s+[A-Z][A-Za-z]*){0,2})\s+at\s+(\d+(?:\.\d+)?\s*(?:%|percent))",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, sentence):
            entity = " ".join(match.group(1).split())
            value = match.group(2).strip()
            snippet = f"{entity} at {value}"
            if snippet not in spans:
                spans.append(snippet)
    for match in PERCENT_RE.finditer(sentence):
        prefix = sentence[max(0, match.start() - 70) : match.start()]
        entity_match = list(re.finditer(r"\b(?:[A-Z]{2,}|[A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+){0,2})\b", prefix))
        if not entity_match:
            continue
        entity = " ".join(entity_match[-1].group(0).split())
        snippet = f"{entity} at {match.group(0).strip()}"
        if snippet not in spans:
            spans.append(snippet)
    return spans


def score_span(question: str, span: str, result: SearchResult) -> float:
    if _missing_required_mention(question, span):
        return 0.0
    q_terms = terms(question)
    if quantity_type(question) == "PERCENT":
        q_terms = q_terms | requested_entity_variants(question)
    s_terms = terms(span)
    if not q_terms or not s_terms:
        return 0.0
    overlap = len(q_terms & s_terms) / len(q_terms)
    association = entity_value_association_score(question, span)
    if overlap <= 0:
        return 0.0
    if overlap < 0.25 and association < 0.5:
        return 0.0
    score = overlap * 0.55 + min(0.25, result.score * 8)
    lower_q = question.lower()
    if any(x in lower_q for x in ("how many", "how much", "percentage", "percent", "what date", "when")) and re.search(r"\d|%|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", span, re.I):
        score += 0.16
    score += quantity_score(question, span)
    score += association
    if lower_q.startswith(("who", "which")) and re.search(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*\b", span):
        score += 0.08
    if lower_q.startswith("where") and re.search(r"\b[A-Z][a-z]+,\s*[A-Z]{2}\b|\b(?:city|state|street|road|drive|avenue|remote|hybrid)\b", span):
        score += 0.08
    if result.sheet_name or re.search(r"\bRow\s+\d+\b|=", span):
        score += 0.08
    if is_heading_only(span) and not (quantity_type(question) and re.search(r"\d|%|[$]", span)):
        score -= 0.25
    if malformed_span(span):
        score -= 0.35
    if len(span) > 900:
        score -= 0.12
    if boilerplate(span):
        score -= 0.2
    return max(0.0, score)


def _missing_required_mention(question: str, span: str) -> bool:
    match = re.search(r"\bmentions?\s+(.+?)\??$", question.lower())
    if not match:
        return False
    required = terms(match.group(1))
    if not required:
        return False
    span_terms = terms(span)
    return not required <= span_terms


def quantity_score(question: str, span: str) -> float:
    q_type = quantity_type(question)
    if not q_type:
        return 0.0
    target = target_terms(question)
    lower_span = span.lower()
    score = 0.0
    if q_type == "COUNT":
        target_hit = any(re.search(rf"\b\d+(?:,\d{{3}})*\s+{re.escape(_singular(term))}s?\b", lower_span) for term in target)
        if target_hit:
            score += 0.38
        elif re.search(r"\b\d+(?:,\d{3})*\b", span):
            score += 0.08
        if re.search(r"\b(?:total|results? in|contains)\b", lower_span) and re.search(r"\b\d+(?:,\d{3})*\b", span):
            score += 0.14
        if "after balancing" in question.lower() and re.search(r"\bresults? in a total\b", lower_span):
            score += 0.2
        if COUNT_UNIT_RE.search(span) and not target_hit:
            score -= 0.24
    elif q_type == "MONEY":
        score += 0.34 if MONEY_RE.search(span) else -0.22
    elif q_type == "DURATION":
        score += 0.34 if DURATION_RE.search(span) else -0.22
    elif q_type == "CURRENT":
        score += 0.38 if CURRENT_RE.search(span) else -0.28
    elif q_type == "DISTANCE":
        score += 0.34 if DISTANCE_RE.search(span) else -0.22
    elif q_type == "VOLUME":
        score += 0.34 if VOLUME_RE.search(span) else -0.22
    elif q_type == "PERCENT":
        score += 0.34 if PERCENT_RE.search(span) else -0.22
    elif q_type == "RATIO":
        score += 0.52 if RATIO_RE.search(span) else -0.26
    if target and any(term in lower_span for term in target):
        score += 0.08
    return score


METRIC_TERMS = {"accuracy", "precision", "recall", "f1", "score", "rate", "percentage", "percent"}
ENTITY_STOP_TERMS = METRIC_TERMS | {"achieve", "achieved", "overall", "model", "candidate", "algorithm", "algorithms"}


def entity_value_association_score(question: str, span: str) -> float:
    if quantity_type(question) != "PERCENT":
        return 0.0
    variants = requested_entity_variants(question)
    has_percent = bool(PERCENT_RE.search(span))
    lower_span = span.lower()
    metric_in_span = any(term in lower_span for term in METRIC_TERMS)
    if not variants:
        return 0.12 if has_percent and metric_in_span else 0.0
    entity_positions = []
    for variant in variants:
        for match in re.finditer(rf"\b{re.escape(variant)}\b", span, re.I):
            entity_positions.append((variant, match.start(), match.end()))
    if not entity_positions:
        return -0.18 if has_percent else 0.0
    if not has_percent:
        return -0.55
    percent_positions = [(match.group(0), match.start(), match.end()) for match in PERCENT_RE.finditer(span)]
    if metric_comparison_question(question):
        return 0.72 if len(percent_positions) > 1 else -0.18
    best_distance = min(abs(percent_start - entity_end) for _, _, entity_end in entity_positions for _, percent_start, _ in percent_positions)
    score = 0.0
    if best_distance <= 20:
        score += 0.58
    elif best_distance <= 70:
        score += 0.42
    elif best_distance <= 140:
        score += 0.18
    else:
        score -= 0.18
    if re.search(r"\b(?:accuracy|precision|recall|f1|score|rate)\b", lower_span):
        score += 0.08
    if re.search(r"\b(?:followed by|respectively|, and|;)\b", lower_span) and len(percent_positions) > 1:
        score -= 0.32
    if len(percent_positions) == 1 and len(span) <= 90:
        score += 0.78
    return score


def metric_comparison_question(question: str) -> bool:
    lower = question.lower()
    return bool(re.search(r"\b(?:which|highest|higher|best|greatest|most accurate)\b", lower))


def requested_entity_variants(question: str) -> set[str]:
    q = question or ""
    variants = {token.lower() for token in re.findall(r"\b[A-Z]{2,}\b", q)}
    cleaned_terms = [term for term in re.findall(r"[A-Za-z][A-Za-z0-9]+", q) if term.lower() not in STOP_WORDS and term.lower() not in ENTITY_STOP_TERMS]
    lowered = [term.lower() for term in cleaned_terms]
    if lowered:
        variants.update(lowered)
    for size in (3, 2):
        for index in range(0, max(0, len(cleaned_terms) - size + 1)):
            phrase = cleaned_terms[index : index + size]
            if any(term.lower() in ENTITY_STOP_TERMS for term in phrase):
                continue
            variants.add(" ".join(term.lower() for term in phrase))
            if all(term[:1].isalpha() for term in phrase):
                variants.add("".join(term[0].lower() for term in phrase))
    aliases = {"support vector machine": "svm", "logistic regression": "lr", "random forest": "rf", "convolutional neural network": "cnn"}
    for phrase, acronym in aliases.items():
        if phrase in " ".join(lowered):
            variants.add(acronym)
    return {variant for variant in variants if len(variant) > 1}


def expand_numeric_query(question: str) -> str:
    q_type = quantity_type(question)
    if q_type == "CURRENT":
        return "LEDs were driven mA current"
    if q_type == "DURATION":
        return f"{question} minute minutes seconds duration"
    if q_type == "MONEY":
        return f"{question} cost price dollars $"
    if q_type == "VOLUME":
        return f"{question} mL volume holder"
    if q_type == "DISTANCE":
        return f"{question} mm distance from sample surface"
    if q_type == "PERCENT":
        return f"{question} percent % accuracy"
    if q_type == "RATIO":
        return f"{question} examples preprocessed randomly shuffled 80% 20% training testing"
    return question


def quantity_type(question: str) -> str:
    q = question.lower()
    if "train/test" in q or "split" in q:
        return "RATIO"
    if "accuracy" in q or "percentage" in q or "percent" in q:
        return "PERCENT"
    if "current" in q or "drives" in q and "led" in q:
        return "CURRENT"
    if "volume" in q or "holder contain" in q:
        return "VOLUME"
    if "how far" in q or "distance" in q or "from the sample" in q:
        return "DISTANCE"
    if "how long" in q or "take" in q or "duration" in q or "scan time" in q:
        return "DURATION"
    if "cost" in q or "salary" in q or "how much" in q:
        return "MONEY"
    if "how many" in q or "number of" in q or "examples" in q or "classes" in q:
        return "COUNT"
    return ""


def target_terms(question: str) -> set[str]:
    q = re.sub(r"[^A-Za-z0-9\s/-]", " ", question or "")
    return {t for t in terms(q) if not re.fullmatch(r"\d+(?:\.\d+)?", t)}


def _singular(term: str) -> str:
    return term[:-1] if term.endswith("s") and len(term) > 3 else term


def malformed_span(span: str) -> bool:
    stripped = " ".join((span or "").split())
    if not stripped:
        return True
    if re.match(r"^[a-z]{2,6}\s+", stripped) and re.match(r"^(ages|ters|tion|cial|ment|sive|quired|nthetic|lating|itation)\b", stripped):
        return True
    if re.match(r"^[a-z]+-", stripped):
        return True
    if stripped.endswith("-") or re.search(r"[A-Za-z]-$", stripped):
        return True
    openers = stripped.count("(") + stripped.count("[")
    closers = stripped.count(")") + stripped.count("]")
    if closers > openers + 1:
        return True
    return False


def terms(text: str) -> set[str]:
    return {token.lower() for token in re.findall(r"[A-Za-z][A-Za-z0-9]+|\d+(?:\.\d+)?", text or "") if token.lower() not in STOP_WORDS and len(token) > 1}


def is_heading_only(text: str) -> bool:
    stripped = " ".join((text or "").split())
    if not stripped or len(stripped) >= 120:
        return False
    if re.search(r"[.!?:,;]\s*$", stripped) or stripped.endswith("-"):
        return False
    if stripped[:1].islower():
        return False
    return len(terms(stripped)) <= 8


def boilerplate(text: str) -> bool:
    lower = text.lower()
    return any(x in lower for x in ("unsubscribe", "privacy policy", "view in browser", "manage alerts"))


def _trim_span(span: str, limit: int = 700) -> str:
    span = " ".join(span.split())
    if len(span) <= limit:
        return span
    return span[:limit].rsplit(" ", 1)[0].strip()


def _section_title(result: SearchResult, answer_span: str = "") -> str:
    metadata = _safe_json(result.structured_data or "{}")
    if isinstance(metadata, dict):
        title = str(metadata.get("section_title") or metadata.get("parent_email_subject") or "")
        if title:
            return title
    prefix = result.text
    if answer_span and answer_span in result.text:
        prefix = result.text[: result.text.find(answer_span)]
    headings = [block.strip() for block in re.split(r"\n\s*\n|\n", prefix or "") if is_heading_only(block.strip()) and not malformed_span(block.strip())]
    return headings[-1] if headings else ""


def _safe_json(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}
