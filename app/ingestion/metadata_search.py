from __future__ import annotations

from app.database import MetadataRepository


class MetadataSearchService:
    def __init__(self, repository: MetadataRepository) -> None:
        self.repository = repository
        self.repository.initialize()

    def search(self, query: str, limit: int = 20, include_do_not_process: bool = True) -> list[dict]:
        connector_rows = self.repository.search_source_metadata(query, limit, include_do_not_process)
        results = [dict(r) | {"source_kind": "connector"} for r in connector_rows]
        remaining = max(0, limit - len(results))
        if remaining:
            terms = [x.lower() for x in query.split() if x]
            with self.repository.connect() as db:
                rows = db.execute("SELECT * FROM document_sources ORDER BY last_seen DESC LIMIT 1000").fetchall()
            for row in rows:
                haystack = " ".join(str(row[k] or "") for k in ("filename","relative_path","extension","connector_type","source_location","metadata_json")).lower()
                if all(term in haystack for term in terms):
                    results.append(dict(row) | {"source_kind": "local" if row["connector_type"] == "local" else "connector_source"})
                    if len(results) >= limit:
                        break
        return results
