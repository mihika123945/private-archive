from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.integrations import ArchiveBridge
from app.integrations.local_bridge_server import discover_bridge_url, request_bridge
from app.services import ArchiveSearchService


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", help="Path to metadata.db. Defaults to LOCAL_RAG_DATA_DIR/data settings.")
    parser.add_argument("--provider", choices=["sentence-transformer", "hash"], default="sentence-transformer")
    parser.add_argument("--bridge-url", help="Local Private Archive bridge URL. Defaults to auto-detect.")
    parser.add_argument("--no-bridge", action="store_true", help="Skip the persistent bridge and run direct local retrieval.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only Private Archive retrieval bridge.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("search", "ask", "evidence"):
        p = sub.add_parser(name)
        p.add_argument("query")
        p.add_argument("--limit", type=int, default=5)
        p.add_argument("--json", action="store_true")
        _add_common(p)
    fetch = sub.add_parser("fetch")
    fetch.add_argument("evidence_id")
    fetch.add_argument("--json", action="store_true")
    _add_common(fetch)
    health = sub.add_parser("health")
    health.add_argument("--json", action="store_true")
    _add_common(health)
    args = parser.parse_args()
    bridge_url = None if args.no_bridge else (args.bridge_url or discover_bridge_url())
    payload = None
    if bridge_url and not args.db and args.command in {"health", "search", "ask", "evidence"}:
        try:
            if args.command == "health":
                payload = request_bridge("/health", None, bridge_url)
            elif args.command in {"search", "evidence"}:
                payload = request_bridge("/search", {"query": args.query, "limit": args.limit}, bridge_url)
            elif args.command == "ask":
                payload = request_bridge("/ask", {"query": args.query, "limit": args.limit}, bridge_url)
            payload.setdefault("diagnostics", {})["transport"] = "persistent_bridge"
            payload["diagnostics"]["bridge_url"] = bridge_url
        except Exception as error:
            payload = None
            bridge_error = f"{type(error).__name__}: {error}"
    else:
        bridge_error = "Bridge disabled, unavailable, or bypassed for explicit --db."
    if payload is None:
        service = ArchiveSearchService.from_database(Path(args.db), args.provider) if args.db else ArchiveSearchService.from_settings(provider_name=args.provider)
        bridge = ArchiveBridge(service)
        if args.command == "health":
            status = bridge.health_check()
            payload = {"state": status.state, "message": status.message, "details": status.details}
        elif args.command == "ask":
            answer = bridge.service.ask_local(args.query, args.limit)
            evidence = []
            if answer.primary:
                evidence.append(bridge.service._evidence(answer.primary.result, args.query, answer.answer).to_dict())
            payload = {"query": args.query, "answer": answer.answer, "status": answer.status, "evidence": evidence}
        elif args.command == "evidence":
            payload = bridge.get_evidence(args.query, args.limit)
        elif args.command == "fetch":
            payload = bridge.fetch_evidence_block(args.evidence_id) or {"error": "Evidence block not found."}
        else:
            payload = bridge.search_archive(args.query, args.limit)
        payload.setdefault("diagnostics", {})["transport"] = "direct_local"
        payload["diagnostics"]["bridge"] = bridge_error
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(_text(payload))


def _text(payload: dict) -> str:
    lines = [f"Query: {payload.get('query', '')}".strip()]
    if payload.get("answer"):
        lines.append(f"Answer: {payload['answer']}")
    for index, item in enumerate(payload.get("evidence") or [], start=1):
        location = f" ({item['location']})" if item.get("location") else ""
        lines.append(f"{index}. {item['document']}{location}: {item['text']}")
    if payload.get("message"):
        lines.append(str(payload["message"]))
    return "\n".join(line for line in lines if line)


if __name__ == "__main__":
    main()
