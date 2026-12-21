"""Search result -> numbered, citable fragments: what the agent reads and what the UI links to.

`cite` (S1..Sn, in rank order) is the only handle the LLM gets, so a citation in the answer can be checked against
this list and mapped back to a document, period and URL without trusting anything the model wrote.
"""
from __future__ import annotations

from dataclasses import dataclass

from rag.retrieval.pipeline import RetrievalResult

DEGRADED_NOTICE = ("Búsqueda degradada (falló una etapa): la relevancia no está calibrada. "
                   "Verifica que el fragmento responda la pregunta antes de citarlo.")


@dataclass(frozen=True)
class Fragment:
    cite: str                 # "S1".."Sn"
    chunk_id: str
    doc_id: str
    title: str
    section: str              # "Item 1A. Risk Factors › <risk title>"; "" if the chunk precedes any heading
    page: int | None          # PDFs only
    period_end: str | None    # filings only (policies and guides have no reporting period)
    url: str | None
    text: str
    notice: str | None = None  # set when the search was degraded; meant for the agent


def to_fragments(result: RetrievalResult) -> list[Fragment]:
    out = []
    for n, hit in enumerate(sorted(result.hits, key=lambda h: h.rank), 1):
        c = hit.chunk
        out.append(Fragment(
            cite=f"S{n}", chunk_id=c.chunk_id, doc_id=c.doc_id, title=c.meta.get("title") or c.doc_id,
            section=" › ".join(c.section_path), page=c.page, period_end=c.meta.get("period_end"),
            url=c.meta.get("url"), text=c.text,
            notice=DEGRADED_NOTICE if result.degraded else None))
    return out
