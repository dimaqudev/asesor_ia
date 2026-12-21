"""The manifest is a lock: re-running download must not re-resolve or re-fetch what it already covers."""
from __future__ import annotations

import rag.ingestion.download as download

CFG = {
    "sec": {"filings": [{"ticker": "AAPL", "cik": 1, "company": "Apple", "forms": {"10-K": 1}},
                        {"ticker": "BAP", "cik": 2, "company": "Credicorp", "forms": {"20-F": 1}}]},
    "urls": [{"doc_id": "AGG_factsheet", "url": "https://example.com/agg.pdf"},
             {"doc_id": "NEW_guide", "url": "https://example.com/new.html"}],
}


def _lock(tmp_path):
    raw = tmp_path / "a.pdf"
    raw.write_bytes(b"x")
    return {
        "AAPL_10-K_2026-09-26": {"doc_id": "AAPL_10-K_2026-09-26", "ticker": "AAPL", "source": "SEC EDGAR",
                                 "doc_type": "10-K", "raw_path": "a.pdf"},
        "AGG_factsheet": {"doc_id": "AGG_factsheet", "raw_path": "a.pdf"},
    }


def test_locked_documents_are_reused_and_only_new_ones_resolved(tmp_path, monkeypatch):
    monkeypatch.setattr(download, "ROOT", tmp_path)
    resolved = []

    def resolve(filing):
        resolved.append(filing["ticker"])
        return [{"doc_id": f"{filing['ticker']}_new", "url": "https://example.com/f.htm"}]

    reused, fetch = download.plan_remote(CFG, _lock(tmp_path), refresh=False, resolve=resolve)
    assert resolved == ["BAP"]                                         # AAPL is locked: zero SEC requests
    assert {d["doc_id"] for d in reused} == {"AAPL_10-K_2026-09-26", "AGG_factsheet"}
    assert {d["doc_id"] for d in fetch} == {"BAP_new", "NEW_guide"}


def test_missing_raw_file_or_refresh_breaks_the_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(download, "ROOT", tmp_path)
    lock = _lock(tmp_path)
    lock["AGG_factsheet"]["raw_path"] = "missing.pdf"
    _, fetch = download.plan_remote(CFG, lock, refresh=False, resolve=lambda f: [])
    assert "AGG_factsheet" in {d["doc_id"] for d in fetch}

    resolved = []
    reused, _ = download.plan_remote(CFG, _lock(tmp_path), refresh=True,
                                     resolve=lambda f: resolved.append(f["ticker"]) or [])
    assert reused == [] and resolved == ["AAPL", "BAP"]
