"""Knowledge documents: load them from knowledge/*.md, store them in knowledge_docs, decide which are effective.

One document = one chunk. Our documents are short (a few sentences), so splitting them would
only separate a rule from its context.
"""

import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

DOC_TYPES: tuple[str, ...] = ("policy", "past_bug", "ticket", "prd", "product_doc", "feedback")


@dataclass(frozen=True)
class KnowledgeDoc:
    id: str                      # unique per version, e.g. "COMP-001@v2"
    doc_key: str                 # stable name for citations, e.g. "COMP-001"
    doc_type: str
    title: str
    body: str
    version: int = 1
    effective_date: date | None = None
    superseded_by: str | None = None
    conflicts_with: str | None = None
    status: str | None = None
    source: str | None = None

    @property
    def search_text(self) -> str:
        return f"{self.title}\n{self.body}"


def parse_markdown_doc(text: str) -> KnowledgeDoc:
    """Parse a file of the form:  ---\\n key: value ... \\n---\\n body."""
    lines = text.strip().splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("document must start with a '---' metadata header")
    end = lines.index("---", 1)
    meta: dict[str, str | None] = {}
    for line in lines[1:end]:
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip() or None
    body = "\n".join(lines[end + 1:]).strip()

    doc_type = meta.get("doc_type")
    if doc_type not in DOC_TYPES:
        raise ValueError(f"{meta.get('id')}: unknown doc_type {doc_type!r}")
    effective = meta.get("effective_date")
    return KnowledgeDoc(
        id=str(meta["id"]),
        doc_key=str(meta["doc_key"]),
        doc_type=doc_type,
        title=str(meta["title"]),
        body=body,
        version=int(meta.get("version") or 1),
        effective_date=date.fromisoformat(effective) if effective else None,
        superseded_by=meta.get("superseded_by"),
        conflicts_with=meta.get("conflicts_with"),
        status=meta.get("status"),
        source=meta.get("source"),
    )


def load_knowledge_dir(knowledge_dir: Path) -> list[KnowledgeDoc]:
    """Every *.md under knowledge_dir except README.md, in a stable (sorted) order."""
    paths = sorted(p for p in knowledge_dir.rglob("*.md") if p.name.lower() != "readme.md")
    return [parse_markdown_doc(path.read_text(encoding="utf-8")) for path in paths]


def save_docs(conn: sqlite3.Connection, docs: list[KnowledgeDoc]) -> int:
    """Insert or update documents in knowledge_docs. Returns how many were written."""
    for doc in docs:
        conn.execute(
            """
            INSERT OR REPLACE INTO knowledge_docs
                (id, doc_key, doc_type, title, body, version, effective_date,
                 superseded_by, conflicts_with, status, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (doc.id, doc.doc_key, doc.doc_type, doc.title, doc.body, doc.version,
             doc.effective_date.isoformat() if doc.effective_date else None,
             doc.superseded_by, doc.conflicts_with, doc.status, doc.source),
        )
    return len(docs)


def seed_knowledge(conn: sqlite3.Connection, knowledge_dir: Path) -> int:
    """Load knowledge/*.md into the database (idempotent)."""
    return save_docs(conn, load_knowledge_dir(knowledge_dir))


def load_docs(conn: sqlite3.Connection) -> list[KnowledgeDoc]:
    rows = conn.execute("SELECT * FROM knowledge_docs ORDER BY id").fetchall()
    return [
        KnowledgeDoc(
            id=row["id"], doc_key=row["doc_key"], doc_type=row["doc_type"], title=row["title"],
            body=row["body"], version=row["version"],
            effective_date=date.fromisoformat(row["effective_date"]) if row["effective_date"] else None,
            superseded_by=row["superseded_by"], conflicts_with=row["conflicts_with"],
            status=row["status"], source=row["source"],
        )
        for row in rows
    ]


def is_effective(doc: KnowledgeDoc, as_of: date, docs_by_id: dict[str, KnowledgeDoc]) -> bool:
    """A version is effective on `as_of` if it has started and its successor (if any) has not.

    Example: COMP-001@v1 (from 2022-10-01, superseded_by v2) and COMP-001@v2 (from 2027-01-01)
      as_of 2026-12-13 -> v1 effective, v2 not yet
      as_of 2027-02-01 -> v1 superseded, v2 effective
    """
    if doc.effective_date is not None and doc.effective_date > as_of:
        return False
    if doc.superseded_by is None:
        return True
    successor = docs_by_id.get(doc.superseded_by)
    if successor is None:  # broken link: be safe and keep the doc visible
        return True
    return successor.effective_date is not None and successor.effective_date > as_of
