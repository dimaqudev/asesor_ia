"""Build data/knowledge.db: the structured map per ticker (identity, documents, sections, XBRL fundamentals, risk
factors, ETF facts). See docs/specs/SPEC-company-db.md.

Why a database next to the RAG index: numbers and lists ("how many risk factors", "latest 10-K") are answered
exactly from tables, with a citation, instead of hoping retrieval lands on the right chunk of a long table.

Two properties make it safe to rebuild at any time:
  idempotent  the build hashes ALL its inputs (parsed corpus, cached XBRL JSON, curated YAMLs, schema and the code
              that interprets them). Same hash as the existing database -> nothing is done.
  atomic      it writes a temporary file next to the target and renames it at the end, so readers never see a
              half-built database and a failed build leaves the previous one in place. ops.db is never touched
              (CD-5).
No LLM is involved (CD-1): sections come from rag.ingestion.sections.classify (the ONE definition of section_kind),
identity from config/corpus.yaml + config/assets.yaml, numbers from the cached SEC companyfacts (knowledge.xbrl
downloads them; the build itself never uses the network), ETF facts from config/etf_facts.yaml with literal quotes
checked against the parsed fact sheet.

Run:  uv run python -m knowledge.build [--force]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import time
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from difflib import SequenceMatcher
from pathlib import Path

import yaml

from common.hashing import sha256_bytes, stable_hash
from common.paths import CONFIG, DATA, PARSED, ROOT
from knowledge.xbrl import XBRL_DIR, fiscal_quarter_of, load_metrics, load_xbrl_manifest, normalise
from rag.ingestion.parse import Line, ParsedDoc, Section
from rag.ingestion.sections import classify

KNOWLEDGE_DB = DATA / "knowledge.db"
SCHEMA = Path(__file__).with_name("schema_knowledge.sql")
SCHEMA_VERSION = "1"
SEC_FORMS = ("10-K", "10-Q", "20-F")
RISK_SIMILARITY = 0.9   # normalised-title similarity for "the same risk factor" across consecutive 10-Ks
# Code whose behaviour shapes the database: a change here must trigger a rebuild even with the same data.
CODE_INPUTS = (SCHEMA, Path(__file__), Path(__file__).with_name("xbrl.py"),
               ROOT / "rag" / "ingestion" / "sections.py")


class BuildError(RuntimeError):
    """The inputs are inconsistent (unknown ticker, unverifiable ETF quote, FK violation...): nothing is written."""


@dataclass
class BuildResult:
    status: str                     # built | up_to_date
    build_hash: str
    db_path: Path
    counts: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0


# ------------------------------------------------------------------------------------------- inputs
def _yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _parsed_ids(parsed_dir: Path) -> list[str]:
    manifest = parsed_dir / "manifest.json"
    if not manifest.exists():
        raise BuildError(f"no parsed corpus at {parsed_dir} (run rag.ingestion.parse or set ASESORIA_CORPUS_DIR)")
    return json.loads(manifest.read_text(encoding="utf-8"))["documents"]


def load_parsed(parsed_dir: Path, doc_id: str) -> ParsedDoc:
    """Same as rag.ingestion.parse.load_parsed, but from an explicit directory (tests build from fixtures)."""
    d = json.loads((parsed_dir / f"{doc_id}.json").read_text(encoding="utf-8"))
    d["lines"] = [Line(*ln) for ln in d["lines"]]
    d["sections"] = [Section(**s) for s in d["sections"]]
    d["pages"] = [tuple(p) for p in d["pages"]] if d.get("pages") else None
    return ParsedDoc(**d)


def input_sources(parsed_dir: Path, config_dir: Path, extra: dict[str, Path] | None = None) -> dict[str, str]:
    """name -> sha256 of every input file. The build hash is the hash of this mapping."""
    files: dict[str, Path] = {"parsed/manifest.json": parsed_dir / "manifest.json"}
    files |= {f"parsed/{d}.json": parsed_dir / f"{d}.json" for d in _parsed_ids(parsed_dir)}
    for name in ("corpus.yaml", "assets.yaml", "xbrl_metrics.yaml", "etf_facts.yaml"):
        files[f"config/{name}"] = config_dir / name
    files |= {f"code/{p.name}": p for p in CODE_INPUTS}
    files |= extra or {}
    return {name: sha256_bytes(p.read_bytes()) if p.exists() else "missing" for name, p in sorted(files.items())}


def existing_hash(db_path: Path) -> str | None:
    if not db_path.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT build_hash FROM meta").fetchone()
        finally:
            con.close()
        return row[0] if row else None
    except sqlite3.Error:
        return None   # unreadable or older layout: rebuild


# ------------------------------------------------------------------------------------------- fiscal calendar
def _fiscal_label(period_end: str | None, doc_type: str,
                  fiscal_year_end: str | None) -> tuple[int | None, str | None]:
    if not period_end or not fiscal_year_end or doc_type not in SEC_FORMS:
        return None, None
    fy, q = fiscal_quarter_of(date.fromisoformat(period_end), fiscal_year_end)
    return fy, ("FY" if doc_type in ("10-K", "20-F") else (f"Q{q}" if q else None))


# ------------------------------------------------------------------------------------------- risk factors
def normalise_title(title: str) -> str:
    s = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s)).strip()


def _closest(title_norm: str, others: list[dict]) -> tuple[dict, float]:
    """The most similar risk of the other filing, with its title similarity (0..1)."""
    scored = [(o, SequenceMatcher(None, title_norm, o["title_norm"], autojunk=False).ratio()) for o in others]
    return max(scored, key=lambda pair: pair[1])


def diff_risks(risks_by_doc: dict[str, list[dict]], tenk_order: list[str]) -> None:
    """Set status and the closest risk of the other 10-K in place, for the 10-Ks of one ticker, oldest first.

    A 10-K with a predecessor in the corpus: each risk is `kept` (a previous title with similarity >= 0.9) or
    `new`. The oldest 10-K has nothing to compare against: its risks are `removed` when the next 10-K no longer
    has them, else `n/a`. With 3+ 10-Ks the comparison against the predecessor wins.

    The comparison is by TITLE: a risk whose title was rewritten comes out as new + removed. `closest_title` and
    `similarity` are kept for every status so a consumer can tell a reworded risk from one with no precedent.
    """
    for i, doc_id in enumerate(tenk_order):
        if len(tenk_order) < 2:
            return
        others = risks_by_doc[tenk_order[i - 1 if i > 0 else 1]]
        for r in risks_by_doc[doc_id]:
            match, score = _closest(r["title_norm"], others)
            same = score >= RISK_SIMILARITY
            r["similarity"], r["closest_title"] = round(score, 4), match["title"]
            if i > 0:
                r["status"], r["matched_risk_id"] = ("kept", match["risk_id"]) if same else ("new", None)
            else:
                r["status"] = "n/a" if same else "removed"


# ------------------------------------------------------------------------------------------- rows
def company_rows(corpus: dict, assets: dict) -> list[dict]:
    stocks = {f["ticker"]: f for f in corpus["sec"]["filings"]}
    etfs = {u["ticker"] for u in corpus.get("urls", []) if u.get("ticker")}
    catalog = assets.get("assets", {})
    expected = set(stocks) | etfs
    if set(catalog) != expected:
        raise BuildError(f"config/assets.yaml must list exactly the corpus tickers: missing "
                         f"{sorted(expected - set(catalog))}, extra {sorted(set(catalog) - expected)}")
    rows = []
    for ticker, a in catalog.items():
        stock = stocks.get(ticker)
        if (a["asset_type"] == "stock") != (stock is not None):
            raise BuildError(f"{ticker}: asset_type {a['asset_type']} does not match config/corpus.yaml")
        rows.append({
            "ticker": ticker, "name": stock["company"] if stock else a["name"], "asset_type": a["asset_type"],
            "asset_class": a["asset_class"], "cik": str(stock["cik"]) if stock else None,
            "exchange": a.get("exchange"), "sector": a.get("sector"), "industry": a.get("industry"),
            "currency": a["currency"], "listing_currency": a.get("listing_currency", a["currency"]),
            "fiscal_year_end": a.get("fiscal_year_end"), "fiscal_year_end_rule": a.get("fiscal_year_end_rule"),
            "xbrl_taxonomy": a.get("xbrl_taxonomy"), "risk_level": int(a["risk_level"]),
            "risk_basis": a["risk_basis"], "treasury_etf": int(bool(a.get("treasury_etf"))),
            "broad_market": int(bool(a.get("broad_market"))),
        })
    return rows


def document_rows(docs: list[ParsedDoc], companies: dict[str, dict]) -> list[dict]:
    rows = []
    for d in docs:
        m = d.meta
        ticker = m.get("ticker")
        if ticker is not None and ticker not in companies:
            raise BuildError(f"{d.doc_id}: ticker {ticker} is not in config/assets.yaml")
        fye = companies[ticker]["fiscal_year_end"] if ticker else None
        fy, fp = _fiscal_label(m.get("period_end"), m.get("doc_type", ""), fye)
        rows.append({
            "doc_id": d.doc_id, "ticker": ticker, "doc_type": m.get("doc_type", ""), "title": m.get("title"),
            "fiscal_year": fy, "fiscal_period": fp, "period_end": m.get("period_end"),
            "filing_date": m.get("filing_date"), "accession": m.get("accession"), "url": m.get("url"),
            "sha256": m["sha256"], "language": m.get("language"), "source": m.get("source"), "is_latest": 0,
        })
    latest: dict[tuple, dict] = {}
    for r in rows:
        if r["period_end"] is None:
            r["is_latest"] = 1          # undated documents (fact sheets, guides, policies) are unique
            continue
        key = (r["ticker"], r["doc_type"])
        if key not in latest or r["period_end"] > latest[key]["period_end"]:
            latest[key] = r
    for r in latest.values():
        r["is_latest"] = 1
    return rows


def _page_of(pages: list[tuple[int, int]] | None, offset: int) -> int | None:
    if not pages:
        return None
    for n, (start, end) in enumerate(pages, start=1):
        if start <= offset < end:
            return n
    return None


def section_and_risk_rows(docs: list[ParsedDoc], documents: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    sections, risks_by_doc = [], {}
    for d in docs:
        levels = [s.level for s in d.sections]
        doc_risks = []
        for n, info in enumerate(classify(d)):
            sections.append({
                "section_id": info.section_id, "doc_id": d.doc_id, "ord": n, "level": levels[n], "kind": info.kind,
                "title": info.title, "path": " > ".join(info.path), "start": info.start, "end": info.end,
                "page": _page_of(d.pages, info.start),
            })
            doc = documents[d.doc_id]
            if info.kind == "risk_factor" and doc["ticker"]:
                doc_risks.append({
                    "risk_id": info.section_id, "ticker": doc["ticker"], "doc_id": d.doc_id,
                    "section_id": info.section_id, "doc_type": doc["doc_type"], "fiscal_year": doc["fiscal_year"],
                    "period_end": doc["period_end"], "ord": len(doc_risks) + 1, "title": info.title,
                    "title_norm": normalise_title(info.title), "chars": info.end - info.start, "status": "n/a",
                    "matched_risk_id": None, "similarity": None, "closest_title": None,
                })
        if doc_risks:
            risks_by_doc[d.doc_id] = doc_risks
    tenks: dict[str, list[dict]] = defaultdict(list)
    for doc_id in risks_by_doc:
        doc = documents[doc_id]
        if doc["doc_type"] == "10-K":
            tenks[doc["ticker"]].append(doc)
    for ticker_docs in tenks.values():
        diff_risks(risks_by_doc, [d["doc_id"] for d in sorted(ticker_docs, key=lambda d: d["period_end"])])
    return sections, [r for rs in risks_by_doc.values() for r in rs]


def financial_rows(companies: list[dict], xbrl_dir: Path, metrics_yaml: Path) -> list[dict]:
    """Normalised companyfacts of every stock. A cached file must match the sha256 recorded when downloaded."""
    manifest = load_xbrl_manifest(xbrl_dir)
    rows: list[dict] = []
    for c in companies:
        entry = manifest.get(c["ticker"])
        if c["asset_type"] != "stock" or entry is None:
            continue
        path = xbrl_dir / entry["file"]
        if not path.exists() or sha256_bytes(path.read_bytes()) != entry["sha256"]:
            raise BuildError(f"{path} is missing or does not match its sha256; run knowledge.xbrl download")
        facts = normalise(json.loads(path.read_text(encoding="utf-8")), c["ticker"], c["currency"],
                          c["fiscal_year_end"], load_metrics(metrics_yaml))
        rows += [asdict(f) for f in facts]
    return rows


def etf_fact_rows(etf_cfg: dict, docs: dict[str, ParsedDoc], companies: dict[str, dict]) -> list[dict]:
    """Curated ETF facts. Each `quote` must appear literally in the parsed text of its document (CD-1)."""
    rows = []
    for f in etf_cfg.get("facts") or []:
        ticker, doc_id, quote = f["ticker"], f["doc_id"], f["quote"]
        if companies.get(ticker, {}).get("asset_type") != "etf":
            raise BuildError(f"etf_facts: {ticker} is not an ETF of config/assets.yaml")
        if doc_id not in docs or quote not in docs[doc_id].text:
            raise BuildError(f"etf_facts {ticker}.{f['field']}: quote not found literally in {doc_id}: {quote!r}")
        num = f.get("value_num")
        if num is not None and not _number_in(num, quote):
            raise BuildError(f"etf_facts {ticker}.{f['field']}: quote does not contain the value {num}")
        rows.append({"ticker": ticker, "field": f["field"], "value_num": num, "value_text": f.get("value_text"),
                     "unit": f.get("unit"), "as_of": f.get("as_of"), "doc_id": doc_id, "quote": quote})
    return rows


def _number_in(value: float, quote: str) -> bool:
    """True if `value` is written in the quote (ignoring thousands separators): 0.03 matches '0.03%'."""
    numbers = {float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*\.?\d*", quote)}
    return any(abs(n - float(value)) < 1e-9 for n in numbers)


# ------------------------------------------------------------------------------------------- write
def _insert(con: sqlite3.Connection, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    cols = list(rows[0])
    names = ", ".join(f'"{c}"' for c in cols)     # table and columns come from this module, never from input
    sql = f"INSERT INTO {table} ({names}) VALUES ({', '.join('?' * len(cols))})"
    con.executemany(sql, [tuple(r[c] for c in cols) for r in rows])


def _write(path: Path, tables: dict[str, list[dict]], meta: dict) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA foreign_keys = ON")
        con.executescript(SCHEMA.read_text(encoding="utf-8"))
        with con:
            for table, rows in tables.items():
                _insert(con, table, rows)
            _insert(con, "meta", [meta])
        violations = con.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise BuildError(f"foreign key violations: {violations[:5]}")
        if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise BuildError("integrity_check failed")
    finally:
        con.close()


def build(db_path: Path = KNOWLEDGE_DB, parsed_dir: Path = PARSED, config_dir: Path = CONFIG,
          xbrl_dir: Path = XBRL_DIR, force: bool = False) -> BuildResult:
    t0 = time.perf_counter()
    xbrl_files = {f"xbrl/{e['file']}": xbrl_dir / e["file"] for e in load_xbrl_manifest(xbrl_dir).values()}
    sources = input_sources(parsed_dir, config_dir, xbrl_files)
    build_hash = stable_hash(sources, n=16)
    if not force and existing_hash(db_path) == build_hash:
        return BuildResult("up_to_date", build_hash, db_path, seconds=time.perf_counter() - t0)

    corpus, assets = _yaml(config_dir / "corpus.yaml"), _yaml(config_dir / "assets.yaml")
    etf_cfg = _yaml(config_dir / "etf_facts.yaml") if (config_dir / "etf_facts.yaml").exists() else {}
    docs = [load_parsed(parsed_dir, d) for d in _parsed_ids(parsed_dir)]
    companies = company_rows(corpus, assets)
    by_ticker = {c["ticker"]: c for c in companies}
    documents = document_rows(docs, by_ticker)
    sections, risks = section_and_risk_rows(docs, {d["doc_id"]: d for d in documents})
    tables = {
        "companies": companies, "documents": documents, "sections": sections, "risk_factors": risks,
        "financial_facts": financial_rows(companies, xbrl_dir, config_dir / "xbrl_metrics.yaml"),
        "etf_facts": etf_fact_rows(etf_cfg, {d.doc_id: d for d in docs}, by_ticker),
    }
    meta = {"build_hash": build_hash, "built_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "schema_version": SCHEMA_VERSION, "sources_json": json.dumps(sources, sort_keys=True)}

    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_name(f"{db_path.name}.tmp-{os.getpid()}")
    tmp.unlink(missing_ok=True)
    try:
        _write(tmp, tables, meta)
        try:
            os.replace(tmp, db_path)
        except PermissionError as e:   # Windows: a process that has the database open blocks the rename
            raise BuildError(f"{db_path} is open in another process; stop it and build again") from e
    finally:
        tmp.unlink(missing_ok=True)
    counts = {name: len(rows) for name, rows in tables.items()}
    return BuildResult("built", build_hash, db_path, counts, time.perf_counter() - t0)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m knowledge.build", description="Build data/knowledge.db.")
    ap.add_argument("--force", action="store_true", help="rebuild even if the inputs did not change")
    ap.add_argument("--db", type=Path, default=KNOWLEDGE_DB, help="database path (default: data/knowledge.db)")
    args = ap.parse_args(argv)
    try:
        result = build(args.db, force=args.force)
    except BuildError as e:
        print(f"build failed: {e}")
        return 1
    if result.status == "up_to_date":
        print(f"up to date: {result.db_path} (build_hash {result.build_hash}), nothing to do")
    else:
        summary = ", ".join(f"{k}={v}" for k, v in result.counts.items())
        print(f"built {result.db_path} in {result.seconds:.1f}s (build_hash {result.build_hash}): {summary}")
        if not result.counts["financial_facts"]:
            print("warning: no fundamentals, the XBRL cache is empty; run: uv run python -m knowledge.xbrl download")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
