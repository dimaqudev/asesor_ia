"""to_fragments (RT-1): S1..Sn in rank order, every field a citation needs."""
from __future__ import annotations

from rag.retrieval.fragments import to_fragments
from rag.retrieval.index import IndexedChunk
from rag.retrieval.pipeline import Hit, RetrievalResult


def _hit(rank: int, doc_id: str, meta: dict, path: list[str], page: int | None = None) -> Hit:
    return Hit(rank, 1 / rank, IndexedChunk(rank, f"{doc_id}#c{rank}", doc_id, 0, 4, f"text {rank}", "[h]", "e",
                                            path, page, meta))


FILING = {"title": "Apple 10-K", "period_end": "2026-09-26", "url": "https://sec.gov/a", "doc_type": "10-K"}


def test_cites_follow_rank_order_and_fields_are_complete():
    hits = [_hit(2, "POL", {"title": "Política"}, ["2. Límites"]),
            _hit(1, "AAPL", FILING, ["Item 1A. Risk Factors", "Supply risk."]),
            _hit(3, "PDF", {"title": "Guía", "url": "https://sec.gov/g"}, [], page=7)]
    s1, s2, s3 = to_fragments(RetrievalResult("q", hits))
    assert [f.cite for f in (s1, s2, s3)] == ["S1", "S2", "S3"]
    assert (s1.chunk_id, s1.doc_id, s1.title) == ("AAPL#c1", "AAPL", "Apple 10-K")
    assert s1.section == "Item 1A. Risk Factors › Supply risk."
    assert (s1.period_end, s1.url, s1.text) == ("2026-09-26", "https://sec.gov/a", "text 1")
    assert (s2.doc_id, s2.period_end, s2.url) == ("POL", None, None)    # internal policy: no period, no URL
    assert (s3.section, s3.page) == ("", 7)


def test_title_falls_back_to_the_document_id_and_empty_result():
    assert to_fragments(RetrievalResult("q", [_hit(1, "X", {}, [])]))[0].title == "X"
    assert to_fragments(RetrievalResult("q", [])) == []
