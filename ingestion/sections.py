"""Section classification: the ONE definition of `section_kind`, shared by chunking (chunk metadata, retrieval
filters), company-db (risk_factors table) and the golden-set catalog.

Contract fixed in T1 so parallel work can code against it; the implementation lands in T6 (10-K, 10-Q, policies,
guides, fact sheets) and T8 (20-F). See docs/specs/SPEC-knowledge-index.md, change C3.
"""
from __future__ import annotations

from dataclasses import dataclass

from ingestion.parse import ParsedDoc

SECTION_KINDS = ("risk_factor", "mdna", "financial_statements", "business", "item", "policy", "guide",
                 "factsheet", "other")


@dataclass(frozen=True)
class SectionInfo:
    section_id: str              # f"{doc_id}#s{n:04d}", stable for a given PARSE_VERSION
    kind: str                    # one of SECTION_KINDS
    title: str
    path: tuple[str, ...]        # titles from the top-level section down to this one
    start: int                   # offsets into the parsed text, same coordinate system as chunks and golden spans
    end: int


def classify(doc: ParsedDoc) -> list[SectionInfo]:
    """Classify every section of a parsed document, in document order."""
    raise NotImplementedError("implemented in T6 (tasks/todo.md)")
