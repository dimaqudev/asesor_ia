"""Read-only, typed access to knowledge.db for the agent tools, policy-engine and the evaluator. See
docs/specs/SPEC-company-db.md.

What it guarantees to a caller that will show the result to a user:
  citations   every figure and risk names its source in `citations` ([F#]: form, accession, XBRL concept);
  no SQL      callers pass tickers and metric names; metrics are validated against config/xbrl_metrics.yaml and
              values are always bound parameters (CD-4);
  honesty     `stale` when the corpus has a newer filing than the figures (CD-6), `estimated` for approximations,
              `missing` for absent periods, and no YoY across a stock split or over a negative base.

A connection is opened per call: it costs well under a millisecond, is safe across threads, sees a rebuilt
database at once and never blocks the rename at the end of a build (Windows refuses to replace an open file).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from knowledge.build import KNOWLEDGE_DB
from knowledge.xbrl import METRICS_YAML, load_metrics, same_split_basis

Periodo = Literal["anual", "trimestral"]
KPIS = ("revenue", "net_income", "eps_diluted", "operating_income")
TOP_RISKS = 5
NEW_RISKS_NOTE = ("`new` compara títulos con el 10-K anterior: incluye riesgos reformulados; revisa `closest_title` "
                  "y `similarity` antes de llamarlos nuevos")
MAX_PERIODS = 40
ANNUAL = "(f.duration = 'FY' OR (f.duration = 'instant' AND f.fiscal_period = 'Q4'))"    # a balance at the year end
QUARTERLY = "f.duration IN ('Q', 'instant')"


# ------------------------------------------------------------------------------------------- errors
class RepoError(Exception):
    """Base of every error a caller is expected to handle."""


class DatabaseMissing(RepoError):
    """knowledge.db has not been built."""


class UnknownTicker(RepoError):
    def __init__(self, ticker: str):
        super().__init__(f"{ticker} no está en el catálogo")
        self.ticker = ticker


class InvalidMetric(RepoError):
    def __init__(self, metric: str, valid: Sequence[str]):
        super().__init__(f"métrica inválida: {metric}; válidas: {', '.join(valid)}")
        self.metric, self.valid = metric, list(valid)


class InvalidArgument(RepoError):
    """A period, count or ticker list outside the accepted values."""


class NoData(RepoError):
    def __init__(self, metric: str, period: str, detail: str = ""):
        super().__init__(f"sin datos de {metric} ({period})" + (f": {detail}" if detail else ""))
        self.metric, self.period = metric, period


# ------------------------------------------------------------------------------------------- outputs
class Company(BaseModel):
    ticker: str
    name: str
    asset_type: Literal["stock", "etf"]
    asset_class: str
    cik: str | None
    exchange: str | None
    sector: str | None
    industry: str | None
    currency: str = Field(description="currency of the fundamentals")
    listing_currency: str = Field(description="currency of the market price")
    fiscal_year_end: str | None
    fiscal_year_end_rule: str | None
    risk_level: int
    risk_basis: str
    treasury_etf: bool
    broad_market: bool


class Citation(BaseModel):
    id: str                          # "F1", shown as [F1]
    source: str                      # xbrl | filing | factsheet
    form: str | None = None          # filing that states the value; a later 10-K may restate an earlier year
    fiscal_year: int | None = None   # period of the value, not of the filing
    fiscal_period: str | None = None
    accession: str | None = None
    concept: str | None = None
    quote: str | None = None
    currency: str | None = None
    derived_from: str | None = None
    doc_id: str | None = None
    section_id: str | None = None
    url: str | None = None


class FactRow(BaseModel):
    metric: str
    label: str
    fiscal_year: int
    fiscal_period: str               # FY | Q1..Q4
    period_end: str
    value: float
    unit: str                        # USD | USD/shares | PEN | PEN/shares | ratio
    currency: str | None
    yoy: float | None = None         # 0.15 = +15% against the same period of the previous fiscal year
    derived: bool = False            # quarter computed from cumulative figures of the filings
    estimated: bool = False          # approximation: never present it as a reported figure
    cites: list[str]


class FactTable(BaseModel):
    ticker: str
    periodo: Periodo
    currency: str
    rows: list[FactRow]
    missing: list[str] = []          # "eps_diluted 2023 Q4"
    stale: bool = False
    stale_note: str | None = None
    notes: list[str] = []
    citations: list[Citation] = []


class Comparison(BaseModel):
    periodo: Periodo
    tables: list[FactTable]          # latest period of each ticker; their citations are in `citations`
    warnings: list[str]
    citations: list[Citation]


class RiskFactor(BaseModel):
    risk_id: str
    ticker: str
    title: str
    status: Literal["new", "kept", "removed", "n/a"]
    closest_title: str | None        # closest risk of the previous 10-K: a `new` one may just be reworded
    similarity: float | None
    form: str
    fiscal_year: int | None
    doc_id: str
    section_id: str                  # to go deeper with buscar_conocimiento
    citation: Citation


class EtfFact(BaseModel):
    field: str
    value_num: float | None
    value_text: str | None
    unit: str | None
    as_of: str | None
    cite: str


class EtfFacts(BaseModel):
    ticker: str
    available: bool
    facts: list[EtfFact] = []
    note: str | None = None
    doc_id: str | None = None        # fact sheet to search when not available
    citations: list[Citation] = []


class LatestDoc(BaseModel):
    doc_id: str
    doc_type: str
    title: str | None
    fiscal_year: int | None
    fiscal_period: str | None
    period_end: str | None
    filing_date: str | None
    accession: str | None
    url: str | None


class Ficha(BaseModel):
    company: Company
    latest_docs: list[LatestDoc]
    anual: FactTable | None          # latest fiscal year, with YoY; None for ETFs
    trimestral: FactTable | None     # latest quarter; None for ETFs and annual-only filers
    top_risks: list[RiskFactor]
    new_risks: int | None            # None when there is no previous 10-K to compare against
    risks_note: str | None = None    # what `new` means: by title, so it includes reworded risks
    etf: EtfFacts | None
    stale: bool
    stale_note: str | None
    citations: list[Citation]


class _Citations:
    """Numbers sources F1..Fn within one answer, reusing the id when the same source is cited again."""

    def __init__(self) -> None:
        self._ids: dict[tuple, str] = {}
        self.items: list[Citation] = []

    def add(self, **fields) -> str:
        key = tuple(sorted(fields.items()))
        if key not in self._ids:
            self._ids[key] = f"F{len(self.items) + 1}"
            self.items.append(Citation(id=self._ids[key], **fields))
        return self._ids[key]


# ------------------------------------------------------------------------------------------- repository
class KnowledgeRepo:
    def __init__(self, db_path: Path = KNOWLEDGE_DB, metrics_yaml: Path = METRICS_YAML):
        self._path, self._metrics_yaml = Path(db_path), metrics_yaml

    @cached_property
    def _config(self) -> dict:
        return load_metrics(self._metrics_yaml)

    @property
    def metrics(self) -> list[str]:
        return [*self._config["metrics"], *self._config["ratios"]]

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        if not self._path.exists():
            raise DatabaseMissing(f"{self._path} no existe; ejecuta: uv run python -m knowledge.build")
        con = sqlite3.connect(f"{self._path.resolve().as_uri()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            yield con
        finally:
            con.close()

    # ---------------------------------------------------------------- public queries
    def company(self, ticker: str) -> Company:
        with self._db() as con:
            return self._company(con, ticker)

    def companies(self) -> list[Company]:
        """The whole catalog, stocks first."""
        with self._db() as con:
            return [self._company(con, r[0]) for r in con.execute(
                "SELECT ticker FROM companies ORDER BY asset_type DESC, ticker").fetchall()]

    def fundamentales(self, ticker: str, metricas: Sequence[str], periodo: Periodo = "anual",
                      n: int = 4) -> FactTable:
        with self._db() as con:
            cites = _Citations()
            table = self._facts(con, self._company(con, ticker), metricas, periodo, n, cites)
            table.citations = cites.items
            return table

    def comparar(self, tickers: Sequence[str], metricas: Sequence[str], periodo: Periodo = "anual") -> Comparison:
        with self._db() as con:
            companies = list({c.ticker: c for c in (self._company(con, t) for t in tickers)}.values())
            if len(companies) < 2:
                raise InvalidArgument("comparar necesita al menos dos tickers distintos")
            cites, tables, warnings = _Citations(), [], []
            for c in companies:
                try:
                    tables.append(self._facts(con, c, metricas, periodo, 1, cites))
                except NoData as e:
                    warnings.append(f"{c.ticker}: {e}")
            if not tables:
                raise NoData(", ".join(metricas), periodo)
            compared = [c for c in companies if c.ticker in {t.ticker for t in tables}]
            return Comparison(periodo=periodo, tables=tables, citations=cites.items,
                              warnings=self._comparison_warnings(compared, tables) + warnings)

    def riesgos(self, ticker: str, solo_nuevos: bool = False) -> list[RiskFactor]:
        with self._db() as con:
            company = self._company(con, ticker)
            risks = self._risks(con, company.ticker, _Citations())
        if not risks:
            raise NoData("riesgos", "último informe anual")
        if not solo_nuevos:
            return risks
        if all(r.status == "n/a" for r in risks):      # an empty list would read as "no new risks"
            raise NoData("riesgos nuevos", f"{risks[0].form} FY{risks[0].fiscal_year}",
                         "no hay un informe anual anterior en el corpus para comparar")
        return [r for r in risks if r.status == "new"]

    def etf(self, ticker: str) -> EtfFacts:
        with self._db() as con:
            company, cites = self._company(con, ticker), _Citations()
            if company.asset_type != "etf":
                raise NoData("datos de ETF", "ficha del fondo", f"{company.ticker} no es un ETF")
            facts = self._etf(con, company.ticker, cites)
            facts.citations = cites.items
            return facts

    def ficha(self, ticker: str) -> Ficha:
        with self._db() as con:
            company, cites = self._company(con, ticker), _Citations()
            docs = [LatestDoc(**dict(r)) for r in con.execute(
                "SELECT doc_id, doc_type, title, fiscal_year, fiscal_period, period_end, filing_date, accession, url "
                "FROM documents WHERE ticker = ? AND is_latest = 1 ORDER BY period_end DESC", (company.ticker,))]
            tables: dict[str, FactTable | None] = {"anual": None, "trimestral": None}
            risks, etf = [], None
            if company.asset_type == "etf":
                etf = self._etf(con, company.ticker, cites)
            else:
                for periodo in tables:
                    try:
                        tables[periodo] = self._facts(con, company, KPIS, periodo, 1, cites)
                    except NoData:
                        pass                           # BAP files annually: no quarterly figures
                risks = self._risks(con, company.ticker, cites, limit=TOP_RISKS)
            new = con.execute(
                "SELECT SUM(r.status = 'new') FROM risk_factors r JOIN documents d USING (doc_id) "
                "WHERE r.ticker = ? AND d.is_latest = 1 AND d.doc_type = '10-K'", (company.ticker,)).fetchone()[0]
            stale, note = self._staleness(con, company.ticker)
        return Ficha(company=company, latest_docs=docs, **tables, top_risks=risks, new_risks=new, etf=etf,
                     risks_note=NEW_RISKS_NOTE if new else None, stale=stale, stale_note=note, citations=cites.items)

    # ---------------------------------------------------------------- internals
    @staticmethod
    def _company(con: sqlite3.Connection, ticker: str) -> Company:
        row = con.execute("SELECT * FROM companies WHERE ticker = ?", (ticker.strip().upper(),)).fetchone()
        if row is None:
            raise UnknownTicker(ticker)
        return Company(**{k: row[k] for k in Company.model_fields})

    @staticmethod
    def _staleness(con: sqlite3.Connection, ticker: str) -> tuple[bool, str | None]:
        """CD-6: the newest SEC filing of the corpus ends after the newest structured figure."""
        doc = con.execute("SELECT doc_type, fiscal_year, fiscal_period, period_end FROM v_company_latest_docs "
                          "WHERE ticker = ? ORDER BY period_end DESC LIMIT 1", (ticker,)).fetchone()
        newest = con.execute("SELECT MAX(period_end) FROM financial_facts WHERE ticker = ?", (ticker,)).fetchone()[0]
        if doc is None or (newest is not None and newest >= doc["period_end"]):
            return False, None
        period = f"FY{doc['fiscal_year']}" + ("" if doc["fiscal_period"] == "FY" else f" {doc['fiscal_period']}")
        return True, (f"cifras {period} no disponibles en la base estructurada; ver el {doc['doc_type']} {period} "
                      f"con buscar_conocimiento(ticker=\"{ticker}\")")

    def _expand(self, metricas: Sequence[str]) -> list[str]:
        """Validate the requested metrics and return the stored ones needed to answer them."""
        if not metricas or isinstance(metricas, str):
            raise InvalidArgument("metricas debe ser una lista con al menos una métrica")
        needed: dict[str, None] = {}
        for m in metricas:
            if m in self._config["ratios"]:
                ratio = self._config["ratios"][m]
                needed |= {ratio["numerator"]: None, ratio["denominator"]: None}
            elif m in self._config["metrics"]:
                needed[m] = None
            else:
                raise InvalidMetric(str(m), self.metrics)
        return list(needed)

    def _facts(self, con: sqlite3.Connection, company: Company, metricas: Sequence[str], periodo: Periodo, n: int,
               cites: _Citations) -> FactTable:
        stored = self._expand(metricas)
        if periodo not in ("anual", "trimestral"):
            raise InvalidArgument("periodo debe ser 'anual' o 'trimestral'")
        if not 1 <= n <= MAX_PERIODS:
            raise InvalidArgument(f"n debe estar entre 1 y {MAX_PERIODS}")
        # only constants and "?" placeholders are formatted into the statements
        where = (f"f.ticker = ? AND f.metric IN ({','.join('?' * len(stored))}) "
                 f"AND {ANNUAL if periodo == 'anual' else QUARTERLY}")
        period = "'FY'" if periodo == "anual" else "f.fiscal_period"
        periods = [tuple(r) for r in con.execute(
            f"SELECT f.fiscal_year, {period} AS fp FROM financial_facts f WHERE {where} GROUP BY 1, 2 "
            f"ORDER BY MAX(f.period_end) DESC LIMIT ?", (company.ticker, *stored, n))]
        if not periods:
            raise NoData(", ".join(metricas), periodo, company.ticker)
        since = min(fy for fy, _ in periods) - 1       # one more year, for the YoY of the oldest period
        facts = {(r["fiscal_year"], r["fp"], r["metric"]): r for r in con.execute(
            f"SELECT f.*, {period} AS fp, d.doc_id, d.url FROM financial_facts f "
            f"LEFT JOIN documents d ON d.accession = f.accession WHERE {where} AND f.fiscal_year >= ?",
            (company.ticker, *stored, since))}
        rows, missing = [], []
        for fy, fp in periods:
            for metric in dict.fromkeys(metricas):
                row = self._fact_row(facts, metric, fy, fp, cites)
                if row is None:
                    missing.append(f"{metric} {fy} {fp}")
                else:
                    rows.append(row)
        if not rows:
            raise NoData(", ".join(metricas), periodo, company.ticker)
        stale, note = self._staleness(con, company.ticker)
        return FactTable(ticker=company.ticker, periodo=periodo, currency=company.currency, rows=rows,
                         missing=missing, stale=stale, stale_note=note, notes=self._notes(facts, rows))

    def _fact_row(self, facts: dict[tuple, sqlite3.Row], metric: str, fy: int, fp: str,
                  cites: _Citations) -> FactRow | None:
        ratio = self._config["ratios"].get(metric)
        parts = [facts.get((fy, fp, m)) for m in ((ratio["numerator"], ratio["denominator"]) if ratio else (metric,))]
        if None in parts or (ratio and not parts[1]["value"]):
            return None
        first = parts[0]
        common = {"metric": metric, "fiscal_year": fy, "fiscal_period": fp, "period_end": first["period_end"],
                  "derived": any(p["derived"] for p in parts), "estimated": any(p["estimated"] for p in parts),
                  "cites": [self._cite(p, fp, cites) for p in parts]}
        if ratio:
            return FactRow(label=ratio["label"], value=round(first["value"] / parts[1]["value"], 4), unit="ratio",
                           currency=None, **common)
        yoy, previous = None, facts.get((fy - 1, fp, metric))
        if previous is not None and previous["value"] > 0 and self._comparable(first, previous):
            yoy = round(first["value"] / previous["value"] - 1, 4)
        return FactRow(label=self._config["metrics"][metric]["label"], value=first["value"], unit=first["unit"],
                       currency=first["currency"], yoy=yoy, **common)

    @staticmethod
    def _comparable(a: sqlite3.Row, b: sqlite3.Row) -> bool:
        return not a["unit"].endswith("/shares") or same_split_basis(a["basis_shares"], b["basis_shares"])

    @staticmethod
    def _cite(r: sqlite3.Row, fiscal_period: str, cites: _Citations) -> str:
        return cites.add(source=r["source"], form=r["form"], fiscal_year=r["fiscal_year"],
                         fiscal_period=fiscal_period, accession=r["accession"], concept=r["concept"],
                         currency=r["currency"], derived_from=r["derived_from"], doc_id=r["doc_id"], url=r["url"])

    def _notes(self, facts: dict[tuple, sqlite3.Row], rows: list[FactRow]) -> list[str]:
        notes = []
        if any(r.estimated for r in rows):
            notes.append("BPA trimestral marcado `estimated`: estimación (utilidad neta del trimestre / acciones "
                         "promedio implícitas); la empresa no reporta esa cifra")
        if any(r.derived and not r.estimated for r in rows):
            notes.append("cifras marcadas `derived`: trimestre calculado restando acumulados reportados")
        for metric in dict.fromkeys(r.metric for r in rows if r.unit.endswith("/shares")):
            used = [facts[r.fiscal_year, r.fiscal_period, metric] for r in rows if r.metric == metric]
            if not all(self._comparable(used[0], u) for u in used):
                notes.append(f"{metric}: hay periodos con otra base de acciones (split) o sin base conocida; "
                             "no compares esos valores entre sí")
        return notes

    @staticmethod
    def _comparison_warnings(companies: list[Company], tables: list[FactTable]) -> list[str]:
        warnings = []
        if len({c.fiscal_year_end for c in companies}) > 1:
            ends = {t.ticker: t.rows[0].period_end for t in tables}
            warnings.append("calendarios fiscales distintos: " + "; ".join(
                f"{c.ticker} cierra el {c.fiscal_year_end_rule or c.fiscal_year_end} (periodo mostrado al "
                f"{ends[c.ticker]})" for c in companies))
        if len({c.currency for c in companies}) > 1:
            warnings.append("monedas distintas, sin conversión: " + ", ".join(
                f"{c.ticker} en {c.currency}" for c in companies))
        warnings += [f"{t.ticker}: {t.stale_note}" for t in tables if t.stale]
        return warnings

    @staticmethod
    def _risks(con: sqlite3.Connection, ticker: str, cites: _Citations, limit: int = -1) -> list[RiskFactor]:
        rows = con.execute(
            "SELECT r.*, d.accession, d.url FROM risk_factors r JOIN documents d USING (doc_id) WHERE r.ticker = ? "
            "AND d.is_latest = 1 AND d.doc_type IN ('10-K', '20-F') ORDER BY r.ord LIMIT ?",
            (ticker, limit)).fetchall()
        out = []
        for r in rows:
            cites.add(source="filing", form=r["doc_type"], fiscal_year=r["fiscal_year"], fiscal_period="FY",
                      accession=r["accession"], quote=r["title"], doc_id=r["doc_id"], section_id=r["section_id"],
                      url=r["url"])
            out.append(RiskFactor(
                risk_id=r["risk_id"], ticker=ticker, title=r["title"], status=r["status"], form=r["doc_type"],
                closest_title=r["closest_title"], similarity=r["similarity"], fiscal_year=r["fiscal_year"],
                doc_id=r["doc_id"], section_id=r["section_id"], citation=cites.items[-1]))
        return out

    @staticmethod
    def _etf(con: sqlite3.Connection, ticker: str, cites: _Citations) -> EtfFacts:
        sheet = con.execute("SELECT doc_id FROM documents WHERE ticker = ? AND doc_type = 'etf_factsheet'",
                            (ticker,)).fetchone()
        rows = con.execute("SELECT e.*, d.url FROM etf_facts e JOIN documents d USING (doc_id) WHERE e.ticker = ? "
                           "ORDER BY e.field", (ticker,)).fetchall()
        doc_id = sheet["doc_id"] if sheet else None
        if not rows:
            return EtfFacts(ticker=ticker, available=False, doc_id=doc_id, note=(
                "datos del ETF no disponibles en la base estructurada; búscalos en su fact sheet con "
                f"buscar_conocimiento(ticker=\"{ticker}\")"))
        facts = [EtfFact(**{k: r[k] for k in ("field", "value_num", "value_text", "unit", "as_of")},
                         cite=cites.add(source="factsheet", quote=r["quote"], doc_id=r["doc_id"], url=r["url"]))
                 for r in rows]
        return EtfFacts(ticker=ticker, available=True, facts=facts, doc_id=doc_id)


# ------------------------------------------------------------------------------------------- default database
_default = KnowledgeRepo()
company = _default.company
ficha = _default.ficha
fundamentales = _default.fundamentales
comparar = _default.comparar
riesgos = _default.riesgos
etf = _default.etf
