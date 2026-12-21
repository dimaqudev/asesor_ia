"""Offline knowledge for simulations: the real asset catalog (config/assets.yaml) and a keyword search over the
real internal policies (data/policies/*.md). No figures are made up: anything that needs knowledge.db (financials,
10-K risks) answers `no_data`, and a search with no overlap abstains, as the real retriever does under τ.
"""
from __future__ import annotations

import re
import unicodedata

import yaml

from common.paths import POLICIES, ROOT
from knowledge.repo import Company, NoData, UnknownTicker
from rag.retrieval.index import IndexedChunk
from rag.retrieval.pipeline import Hit, RetrievalResult

TITLES = {"politica_perfiles_riesgo": "Política de Perfiles de Riesgo",
          "politica_limites_concentracion": "Política de Límites de Concentración",
          "reglas_idoneidad": "Reglas de Idoneidad"}
STOP = set("de la el los las y o a en un una que por para con del al se es su sus como mas más lo le qué cual "
           "cuál cuales cuáles the of and to in is for on what which are".split())
MIN_SCORE = 0.34


def _words(text: str) -> list[str]:
    t = unicodedata.normalize("NFKD", text.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return [w for w in re.findall(r"[a-z0-9]+", t) if w not in STOP and len(w) > 2]


class OfflineRepo:
    def __init__(self):
        doc = yaml.safe_load((ROOT / "config" / "assets.yaml").read_text(encoding="utf-8"))
        corpus = yaml.safe_load((ROOT / "config" / "corpus.yaml").read_text(encoding="utf-8"))
        names = {f["ticker"]: f["company"] for f in corpus["sec"]["filings"]}
        self.assets = {}
        for t, a in doc["assets"].items():
            self.assets[t] = Company(
                ticker=t, name=names.get(t, a.get("name", t)), asset_type=a["asset_type"],
                asset_class=a["asset_class"], cik=None, exchange=a.get("exchange"), sector=a.get("sector"),
                industry=a.get("industry"), currency=a["currency"], listing_currency=a["listing_currency"],
                fiscal_year_end=a.get("fiscal_year_end"), fiscal_year_end_rule=a.get("fiscal_year_end_rule"),
                risk_level=a["risk_level"], risk_basis=a["risk_basis"], treasury_etf=a.get("treasury_etf", False),
                broad_market=a.get("broad_market", False))

    def company(self, ticker: str) -> Company:
        t = ticker.upper()
        if t not in self.assets:
            raise UnknownTicker(t)
        return self.assets[t]

    def companies(self) -> list[Company]:
        return sorted(self.assets.values(), key=lambda c: (c.asset_type != "stock", c.ticker))

    def _offline(self, ticker: str, what: str):
        self.company(ticker)
        raise NoData(what, "simulación offline", "knowledge.db no está construida en este modo")

    def ficha(self, ticker: str):
        return self._offline(ticker, "ficha")

    def fundamentales(self, ticker: str, metricas, periodo="anual", n=4):
        return self._offline(ticker, ", ".join(metricas))

    def comparar(self, tickers, metricas, periodo="anual"):
        return self._offline(tickers[0], ", ".join(metricas))

    def riesgos(self, ticker: str, solo_nuevos: bool = False):
        return self._offline(ticker, "riesgos")

    def etf(self, ticker: str):
        return self._offline(ticker, "datos de ETF")


class OfflineRetriever:
    """Sections of the three policies, scored by the share of query words they contain."""

    def __init__(self):
        self.chunks: list[IndexedChunk] = []
        for path in sorted(POLICIES.glob("*.md")):
            doc_id = path.stem
            text = path.read_text(encoding="utf-8")
            for i, part in enumerate(re.split(r"\n(?=## )", text)):
                head = part.strip().splitlines()[0].lstrip("# ").strip() if part.strip() else ""
                self.chunks.append(IndexedChunk(
                    idx=len(self.chunks), chunk_id=f"{doc_id}#{i}", doc_id=doc_id, start=0, end=len(part),
                    text=part.strip(), header=head, embed_text=part, section_path=[head], page=None,
                    meta={"title": TITLES.get(doc_id, doc_id), "doc_type": "internal_policy", "url": None,
                          "section_kind": "policy"}))

    def search(self, query: str, query_en: str | None = None, filters=None) -> RetrievalResult:
        q = set(_words(query))
        if not q:
            return RetrievalResult(query, [], {}, abstain=True)
        scored = []
        for c in self.chunks:
            if filters and (filters.ticker or (filters.doc_type and filters.doc_type != "internal_policy")):
                continue
            words = set(_words(c.text))
            scored.append((len(q & words) / len(q), c))
        scored.sort(key=lambda x: -x[0])
        hits = [Hit(rank=i + 1, score=s, chunk=c) for i, (s, c) in enumerate(scored[:4]) if s > 0]
        confidence = hits[0].score if hits else 0.0
        return RetrievalResult(query, hits, {"confidence": confidence}, abstain=confidence < MIN_SCORE)

    def close(self) -> None:
        pass
