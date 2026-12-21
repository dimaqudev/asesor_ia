"""knowledge/build.py on a small synthetic corpus: identity, fiscal labels, risk diff, idempotent and atomic build."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import yaml

from common.paths import CONFIG
from knowledge import build as kb
from knowledge.build import BuildError, build, normalise_title
from knowledge.xbrl import download
from rag.ingestion.sections import RISK_MIN_CHARS

BODY = "x" * (RISK_MIN_CHARS + 50)
STOCK = {"asset_type": "stock", "asset_class": "renta_variable", "currency": "USD", "fiscal_year_end": "09-26",
         "risk_level": 4, "risk_basis": "Perfiles §5, nivel 4"}
ETF = {"name": "Test ETF", "asset_type": "etf", "asset_class": "renta_fija", "currency": "USD", "risk_level": 2,
       "risk_basis": "Perfiles §5, nivel 2", "treasury_etf": True}


def write_yaml(path: Path, data: dict) -> None:
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


def write_doc(parsed: Path, doc_id: str, doc_type: str, sections: list[tuple[int, str, str]], ticker: str | None,
              pages: bool = False, **meta) -> None:
    text, secs = "", []
    for level, title, body in sections:
        secs.append({"level": level, "title": title, "start": len(text), "end": -1})
        text += f"{title}\n{body}\n"
    for i, s in enumerate(secs):
        s["end"] = next((t["start"] for t in secs[i + 1:] if t["level"] <= s["level"]), len(text))
    meta |= {"doc_id": doc_id, "doc_type": doc_type, "sha256": doc_id} | ({"ticker": ticker} if ticker else {})
    doc = {"doc_id": doc_id, "meta": meta, "text": text, "lines": [], "sections": secs,
           "pages": [[0, 5], [5, len(text)]] if pages else None, "quality": {}, "parse_version": "p1"}
    (parsed / f"{doc_id}.json").write_text(json.dumps(doc), encoding="utf-8")


def tenk(*risks: str) -> list[tuple[int, str, str]]:
    return [(1, "Item 1A. Risk Factors", "intro"), *[(2, r, BODY) for r in risks], (1, "Item 2. Properties", "x")]


@pytest.fixture
def corpus(tmp_path: Path) -> dict[str, Path]:
    parsed, config = tmp_path / "parsed", tmp_path / "config"
    parsed.mkdir()
    config.mkdir()
    # newest first, like the real manifest: `kept` rows point at risks inserted after them
    write_doc(parsed, "ACME_10-K_2026", "10-K", tenk("Tariffs could hurt our sales.", "AI could hurt us."), "ACME",
              period_end="2026-09-26")
    write_doc(parsed, "ACME_10-K_2025", "10-K", tenk("Tariffs could hurt our sales!", "Old risk gone now."), "ACME",
              period_end="2025-09-27")
    write_doc(parsed, "ACME_10-Q_2026", "10-Q", [(1, "Part II, Item 1A. Risk Factors", ""), (2, "Q risk", BODY)],
              "ACME", period_end="2026-03-28")
    write_doc(parsed, "BND_factsheet", "etf_factsheet", [(1, "Fees", "Expense Ratio 0.03%")], "BND", pages=True)
    write_doc(parsed, "POL", "internal_policy", [(1, "Policy", "text")], None)
    ids = ["ACME_10-K_2026", "ACME_10-K_2025", "ACME_10-Q_2026", "BND_factsheet", "POL"]
    (parsed / "manifest.json").write_text(json.dumps({"documents": ids}), encoding="utf-8")
    write_yaml(config / "corpus.yaml", {"sec": {"filings": [{"ticker": "ACME", "cik": 1, "company": "Acme Inc."}]},
                                        "urls": [{"doc_id": "BND_factsheet", "ticker": "BND"}]})
    write_yaml(config / "assets.yaml", {"assets": {"ACME": STOCK, "BND": ETF}})
    return {"db_path": tmp_path / "knowledge.db", "parsed_dir": parsed, "config_dir": config,
            "xbrl_dir": tmp_path / "xbrl"}


def query(corpus: dict, sql: str) -> list[tuple]:
    con = sqlite3.connect(corpus["db_path"])
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def etf_fact(**over) -> dict:
    return {"facts": [{"ticker": "BND", "field": "expense_ratio", "value_num": 0.03, "unit": "%",
                       "doc_id": "BND_factsheet", "quote": "Expense Ratio 0.03%"} | over]}


def test_identity_documents_and_sections(corpus):
    assert build(**corpus).status == "built"
    assert query(corpus, "SELECT ticker, name, cik, treasury_etf, listing_currency FROM companies ORDER BY 1") == [
        ("ACME", "Acme Inc.", "1", 0, "USD"), ("BND", "Test ETF", None, 1, "USD")]
    assert query(corpus, "SELECT doc_id, ticker, fiscal_year, fiscal_period, is_latest FROM documents") == [
        ("ACME_10-K_2026", "ACME", 2026, "FY", 1), ("ACME_10-K_2025", "ACME", 2025, "FY", 0),
        ("ACME_10-Q_2026", "ACME", 2026, "Q2", 1), ("BND_factsheet", "BND", None, None, 1),
        ("POL", None, None, None, 1)]
    assert query(corpus, "SELECT doc_id FROM v_company_latest_docs ORDER BY 1") == [
        ("ACME_10-K_2026",), ("ACME_10-Q_2026",)]
    assert query(corpus, "SELECT kind, page FROM sections WHERE doc_id = 'BND_factsheet'") == [("factsheet", 1)]


def test_risk_diff(corpus):
    build(**corpus)
    assert query(corpus, "SELECT doc_id, title, status, matched_risk_id FROM risk_factors ORDER BY doc_id, ord") == [
        ("ACME_10-K_2025", "Tariffs could hurt our sales!", "n/a", None),
        ("ACME_10-K_2025", "Old risk gone now.", "removed", None),
        ("ACME_10-K_2026", "Tariffs could hurt our sales.", "kept", "ACME_10-K_2025#s0001"),
        ("ACME_10-K_2026", "AI could hurt us.", "new", None),
        ("ACME_10-Q_2026", "Q risk", "n/a", None)]


def test_reworded_risk_is_new_but_keeps_its_closest_previous_title():
    def risk(rid: str, title: str) -> dict:
        return {"risk_id": rid, "title": title, "title_norm": normalise_title(title)}

    old, new = risk("a", "The Company depends on component suppliers."), risk("b", "The Company relies on suppliers.")
    kb.diff_risks({"old": [old], "new": [new]}, ["old", "new"])
    assert (old["status"], new["status"], new["matched_risk_id"]) == ("removed", "new", None)
    assert new["closest_title"] == old["title"] and 0.5 < new["similarity"] < 0.9


def test_normalise_title():
    assert normalise_title("  The Company’s  “Risks”: é, 2% ") == "the companys risks e 2"


def test_second_build_is_a_noop_and_any_input_change_rebuilds(corpus):
    first = build(**corpus)
    stamp = corpus["db_path"].stat().st_mtime_ns
    assert build(**corpus).status == "up_to_date"
    assert corpus["db_path"].stat().st_mtime_ns == stamp
    assert build(**corpus, force=True).status == "built"
    write_yaml(corpus["config_dir"] / "assets.yaml", {"assets": {"ACME": STOCK | {"risk_level": 5}, "BND": ETF}})
    changed = build(**corpus)
    assert (changed.status, changed.build_hash != first.build_hash) == ("built", True)


def test_failed_build_keeps_the_previous_database_and_ops_db(corpus):
    ops = corpus["db_path"].with_name("ops.db")
    ops.write_bytes(b"operational history")
    build(**corpus)
    before = corpus["db_path"].read_bytes()
    write_yaml(corpus["config_dir"] / "etf_facts.yaml", etf_fact(quote="not in the fact sheet"))
    with pytest.raises(BuildError, match="quote not found"):
        build(**corpus)
    assert corpus["db_path"].read_bytes() == before
    assert ops.read_bytes() == b"operational history"                       # CD-5
    assert not list(corpus["db_path"].parent.glob("*.tmp-*"))


def test_unreadable_database_is_rebuilt(corpus):
    corpus["db_path"].write_bytes(b"not a database")
    assert build(**corpus).status == "built"


def test_etf_quotes_are_verified(corpus):
    path = corpus["config_dir"] / "etf_facts.yaml"
    write_yaml(path, etf_fact())
    assert build(**corpus).counts["etf_facts"] == 1
    write_yaml(path, etf_fact(value_num=0.3))
    with pytest.raises(BuildError, match="does not contain the value"):
        build(**corpus)
    write_yaml(path, etf_fact(ticker="ACME"))
    with pytest.raises(BuildError, match="not an ETF"):
        build(**corpus)


@pytest.mark.parametrize("assets", [{"ACME": STOCK}, {"ACME": STOCK, "BND": ETF, "ZZZ": ETF},
                                    {"ACME": ETF, "BND": ETF}])
def test_catalog_must_match_the_corpus(corpus, assets):
    write_yaml(corpus["config_dir"] / "assets.yaml", {"assets": assets})
    with pytest.raises(BuildError):
        build(**corpus)


def test_missing_corpus_is_a_clear_error(tmp_path):
    with pytest.raises(BuildError, match="no parsed corpus"):
        build(db_path=tmp_path / "k.db", parsed_dir=tmp_path, config_dir=CONFIG)


def test_versioned_catalog_covers_the_corpus_with_the_policy_levels():
    corpus, assets = (yaml.safe_load((CONFIG / name).read_text(encoding="utf-8"))
                      for name in ("corpus.yaml", "assets.yaml"))
    rows = {r["ticker"]: r for r in kb.company_rows(corpus, assets)}
    assert {t: r["risk_level"] for t, r in rows.items()} == {
        "AAPL": 4, "MSFT": 4, "NVDA": 5, "BAP": 4, "AGG": 2, "IEF": 2, "TLT": 2, "LQD": 2, "IVV": 3}
    assert all("Perfiles §5" in r["risk_basis"] for r in rows.values())
    assert (rows["BAP"]["currency"], rows["BAP"]["listing_currency"]) == ("PEN", "USD")


def test_facts_are_loaded_and_a_tampered_cache_is_rejected(corpus):
    assets = {"ACME": STOCK | {"fiscal_year_end": "12-31"}, "BND": ETF}
    write_yaml(corpus["config_dir"] / "assets.yaml", {"assets": assets})
    (corpus["config_dir"] / "xbrl_metrics.yaml").write_bytes((CONFIG / "xbrl_metrics.yaml").read_bytes())
    fact = {"start": "2025-01-01", "end": "2025-12-31", "val": 5, "accn": "A-1", "form": "10-K",
            "filed": "2026-02-01"}
    facts = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [fact]}}}}}
    download({"ACME": 1}, corpus["xbrl_dir"], get=lambda url: json.dumps(facts).encode())
    assert build(**corpus).counts["financial_facts"] == 1
    assert query(corpus, "SELECT fiscal_year, net_income, currency FROM v_fundamentals_fy") == [(2025, 5.0, "USD")]
    (corpus["xbrl_dir"] / "CIK0000000001.json").write_text("{}", encoding="utf-8")
    with pytest.raises(BuildError, match="sha256"):
        build(**corpus)
