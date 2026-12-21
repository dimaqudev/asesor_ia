"""Section classification (rag/ingestion/sections.py): one synthetic case per rule, plus counts on the real corpus.

The corpus tests pin the risk-factor counts the golden-set catalog produced before `classify` existed, so moving
the catalog onto `classify` (T10) cannot silently change the eval targets. They skip when no parsed corpus is
available (fresh checkout / worktree without ASESORIA_CORPUS_DIR).
"""
from __future__ import annotations

import collections

import pytest

from rag.ingestion import parse
from rag.ingestion.parse import Line, ParsedDoc, Section
from rag.ingestion.sections import RISK_MIN_CHARS, SECTION_KINDS, classify

LONG = "x" * (RISK_MIN_CHARS + 50)   # body long enough to be a risk factor
SHORT = "y" * 20                      # category heading: almost empty


def make_doc(doc_type: str, spec: list[tuple[int, str, str]], doc_id: str = "DOC") -> ParsedDoc:
    """spec = [(level, title, body)] -> ParsedDoc whose sections start at the title line and end where the next
    section of the same or a higher level starts (the parser's rule)."""
    parts, lines, sections, pos = [], [], [], 0
    for level, title, body in spec:
        sections.append(Section(level, title, pos))
        for is_title, txt in ((True, title), (False, body)):
            if txt:
                lines.append(Line(pos, pos + len(txt), bold=is_title))
                parts.append(txt)
                pos += len(txt) + 1
    text = "\n".join(parts)
    for i, s in enumerate(sections):
        s.end = next((t.start for t in sections[i + 1:] if t.level <= s.level), len(text))
    return ParsedDoc(doc_id, {"doc_type": doc_type, "sha256": "0" * 64}, text, lines, sections)


def kinds(doc: ParsedDoc) -> dict[str, str]:
    return {s.title: s.kind for s in classify(doc)}


# ------------------------------------------------------------------ synthetic rules
def test_10k_items_and_risk_factors():
    doc = make_doc("10-K", [
        (1, "Item 1. Business", "intro"), (2, "Products", LONG),
        (1, "Item 1A. Risk Factors", "intro"), (2, "Macroeconomic and Industry Risks", SHORT),
        (2, "Global conditions could hurt us.", LONG), (2, "A tiny note.", SHORT),
        (1, "Item 1B. Unresolved Staff Comments", "None."),
        (1, "Item 7. Management's Discussion and Analysis", "body"), (2, "Fiscal Year Highlights", LONG),
        (1, "Item 8. Financial Statements and Supplementary Data", "body"),
        (2, "CONSOLIDATED BALANCE SHEETS", LONG),
        (1, "Item 9A. Controls and Procedures", "body"),
    ])
    assert kinds(doc) == {
        "Item 1. Business": "business", "Products": "business",
        "Item 1A. Risk Factors": "item", "Macroeconomic and Industry Risks": "item",
        "Global conditions could hurt us.": "risk_factor", "A tiny note.": "item",
        "Item 1B. Unresolved Staff Comments": "item",
        "Item 7. Management's Discussion and Analysis": "mdna", "Fiscal Year Highlights": "mdna",
        "Item 8. Financial Statements and Supplementary Data": "financial_statements",
        "CONSOLIDATED BALANCE SHEETS": "financial_statements",
        "Item 9A. Controls and Procedures": "item",
    }


def test_ids_paths_and_offsets():
    doc = make_doc("10-K", [(1, "Item 1. Business", "intro"), (2, "Products", LONG), (1, "Item 2. Properties", "x")],
                   doc_id="AAPL_10-K_2026-09-26")
    out = classify(doc)
    assert [s.section_id for s in out] == [f"AAPL_10-K_2026-09-26#s{n:04d}" for n in range(3)]
    assert out[0].path == ("Item 1. Business",)
    assert out[1].path == ("Item 1. Business", "Products")
    assert [(s.start, s.end) for s in out] == [(s.start, s.end) for s in doc.sections]
    assert all(doc.text[s.start:s.end].startswith(s.title) for s in out)


def test_10q_parts_disambiguate_items():
    doc = make_doc("10-Q", [
        (1, "Part I, Item 1. Financial Statements", "body"), (2, "CONDENSED BALANCE SHEETS", LONG),
        (1, "Part I, Item 2. Management's Discussion and Analysis", "body"), (2, "Segment results", LONG),
        (1, "Part I, Item 4. Controls and Procedures", "body"),
        (1, "Part II, Item 1. Legal Proceedings", "body"), (2, "Epic Games", LONG),
        (1, "Part II, Item 1A. Risk Factors", "intro"), (2, "Category heading", SHORT),
        (2, "Tariffs could reduce demand.", LONG),
        (1, "Part II, Item 2. Unregistered Sales of Equity Securities", "body"),
    ])
    assert kinds(doc) == {
        "Part I, Item 1. Financial Statements": "financial_statements",
        "CONDENSED BALANCE SHEETS": "financial_statements",
        "Part I, Item 2. Management's Discussion and Analysis": "mdna", "Segment results": "mdna",
        "Part I, Item 4. Controls and Procedures": "item",
        "Part II, Item 1. Legal Proceedings": "item", "Epic Games": "item",   # Part II Item 1 is not Part I Item 1
        "Part II, Item 1A. Risk Factors": "item", "Category heading": "item",
        "Tariffs could reduce demand.": "risk_factor",
        "Part II, Item 2. Unregistered Sales of Equity Securities": "item",
    }


def test_20f_risks_follow_the_d_heading_inside_item_3():
    doc = make_doc("20-F", [
        (1, "Item 3. KEY INFORMATION", ""), (2, "3. BCapitalization and Indebtedness", "Not applicable."),
        (2, "Long sub-section before the risk heading", LONG),
        (2, "3. DRisk Factors", LONG),                          # heading + intro text: not a risk itself
        (2, "Macroeconomic Risks", ""),                         # category heading
        (2, "Our business is exposed to risks in Peru", LONG),
        (2, "Liquidity risks are inherent in our business activities.", LONG),
        (2, "3. E Some Later Lettered Heading", LONG),          # ends the risk factors
        (2, "Long sub-section after the risk factors", LONG),
        (1, "Item 4. INFORMATION ON THE COMPANY", "body"), (2, "History", LONG),
        (1, "Item 5. OPERATING AND FINANCIAL REVIEW AND PROSPECTS", "body"), (2, "Results", LONG),
        (1, "Item 11. QUANTITATIVE AND QUALITATIVE DISCLOSURES ABOUT MARKET RISK", "body"),
        (2, "Long market risk discussion", LONG),
        (1, "Item 18. FINANCIAL STATEMENTS", "See F-pages."),
    ])
    assert kinds(doc) == {
        "Item 3. KEY INFORMATION": "item", "3. BCapitalization and Indebtedness": "item",
        "Long sub-section before the risk heading": "item", "3. DRisk Factors": "item",
        "Macroeconomic Risks": "item",
        "Our business is exposed to risks in Peru": "risk_factor",
        "Liquidity risks are inherent in our business activities.": "risk_factor",
        "3. E Some Later Lettered Heading": "item", "Long sub-section after the risk factors": "item",
        "Item 4. INFORMATION ON THE COMPANY": "business", "History": "business",
        "Item 5. OPERATING AND FINANCIAL REVIEW AND PROSPECTS": "mdna", "Results": "mdna",
        "Item 11. QUANTITATIVE AND QUALITATIVE DISCLOSURES ABOUT MARKET RISK": "item",
        "Long market risk discussion": "item",
        "Item 18. FINANCIAL STATEMENTS": "financial_statements",
    }


def test_20f_risk_zone_ends_with_item_3():
    doc = make_doc("20-F", [
        (1, "Item 3. KEY INFORMATION", ""), (2, "3. DRisk Factors", "intro"), (2, "A long risk", LONG),
        (1, "Item 4. INFORMATION ON THE COMPANY", "body"), (2, "Another long sub-section", LONG),
    ])
    assert kinds(doc)["A long risk"] == "risk_factor"
    assert kinds(doc)["Another long sub-section"] == "business"


@pytest.mark.parametrize("doc_type,kind", [("internal_policy", "policy"), ("investor_education", "guide"),
                                           ("etf_factsheet", "factsheet"), ("press_release", "other"),
                                           ("", "other")])
def test_non_sec_documents_take_their_kind_from_doc_type(doc_type, kind):
    doc = make_doc(doc_type, [(2, "More in this Section", "nav"), (1, "Guide", "intro"), (2, "Risk", LONG)])
    out = classify(doc)
    assert [s.kind for s in out] == [kind] * 3
    assert [s.path for s in out] == [("More in this Section",), ("Guide",), ("Guide", "Risk")]  # orphan level 2


def test_no_sections():
    assert classify(make_doc("10-K", [])) == []


# ------------------------------------------------------------------ real corpus
def _corpus() -> list[ParsedDoc]:
    if not (parse.PARSED / "manifest.json").exists():
        pytest.skip("no parsed corpus (set ASESORIA_CORPUS_DIR or run rag.ingestion.parse)")
    return parse.load_all_parsed()


@pytest.fixture(scope="module")
def corpus() -> list[ParsedDoc]:
    return _corpus()


def _latest(docs: list[ParsedDoc]) -> dict[tuple[str, str], ParsedDoc]:
    latest: dict[tuple[str, str], ParsedDoc] = {}
    for d in docs:
        if d.meta.get("doc_type") in ("10-K", "10-Q", "20-F"):
            key = (d.meta["ticker"], d.meta["doc_type"])
            if key not in latest or d.meta["period_end"] > latest[key].meta["period_end"]:
                latest[key] = d
    return latest


# Counts of the golden-set catalog (rag/evaluation/catalog.py) before classify; BAP reviewed by hand (26 titles).
EXPECTED_RISK_FACTORS = {
    "AAPL_10-K_2026-09-26": 28, "NVDA_10-K_2026-01-25": 27, "MSFT_10-K_2026-06-30": 8,
    "AAPL_10-Q_2026-06-27": 4, "MSFT_10-Q_2026-09-30": 8, "NVDA_10-Q_2026-10-25": 12,
    "BAP_20-F_2025-12-31": 26,
}


def test_risk_factor_counts_of_latest_filings(corpus):
    latest = {d.doc_id: d for d in _latest(corpus).values()}
    assert set(EXPECTED_RISK_FACTORS) == set(latest)
    got = {doc_id: sum(s.kind == "risk_factor" for s in classify(d)) for doc_id, d in latest.items()}
    assert got == EXPECTED_RISK_FACTORS


def test_bap_20f_risk_factors(corpus):
    doc = next(d for d in corpus if d.doc_id == "BAP_20-F_2025-12-31")
    risks = [s for s in classify(doc) if s.kind == "risk_factor"]
    assert risks[0].title.startswith("Our business is exposed to risks related to political and socioeconomic")
    assert risks[-1].title.startswith("We may incur financial losses and damages to our reputation from ESG risks")
    assert all(s.path[0] == "Item 3. KEY INFORMATION" for s in risks)
    assert not any(s.title.endswith("Risks") and len(s.title) < 50 for s in risks)   # no category headings


def test_corpus_invariants(corpus):
    for d in corpus:
        out = classify(d)
        assert len(out) == len(d.sections), d.doc_id
        assert [s.section_id for s in out] == [f"{d.doc_id}#s{n:04d}" for n in range(len(out))]
        assert {s.kind for s in out} <= set(SECTION_KINDS), d.doc_id
    by_type = collections.defaultdict(set)
    for d in corpus:
        by_type[d.meta["doc_type"]] |= {s.kind for s in classify(d)}
    for form in ("10-K", "10-Q", "20-F"):
        assert {"risk_factor", "mdna", "financial_statements"} <= by_type[form], form
    assert by_type["internal_policy"] == {"policy"}
    assert by_type["investor_education"] == {"guide"}
    assert by_type["etf_factsheet"] == {"factsheet"}
