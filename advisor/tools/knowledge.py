"""Knowledge tools: documents (RAG) and official company figures (knowledge.db). Numbers come from the database,
explanations from documents; neither from the model's memory.

No fragments without evidence: when the search confidence is under τ, `buscar_conocimiento` returns
`insufficient_evidence` and nothing else, so the model has nothing to paraphrase (SPEC-advisor-agent).
"""
from __future__ import annotations

from typing import Annotated, Literal

from agent_framework import FunctionTool, tool
from pydantic import Field

from advisor.context import current
from advisor.errors import tool_error
from common import tracing
from knowledge.repo import DatabaseMissing, InvalidArgument, InvalidMetric, NoData, RepoError, UnknownTicker
from rag.retrieval.fragments import DEGRADED_NOTICE, to_fragments
from rag.retrieval.query_filters import Filters

DocType = Literal["10-K", "10-Q", "20-F", "etf_factsheet", "investor_education", "internal_policy"]
SectionKind = Literal["risk_factor", "mdna", "financial_statements", "business", "policy", "guide", "factsheet"]
Ticker = Annotated[str, Field(description="Ticker del catálogo, p. ej. AAPL, MSFT, NVDA, BAP, IVV, AGG")]
MAX_FRAGMENT_CHARS = 2500
NO_EVIDENCE = "No hay evidencia suficiente en la base documental para esta consulta."


def repo_error(e: Exception) -> dict:
    if isinstance(e, UnknownTicker):
        return tool_error("unknown_ticker", f"{e.ticker} no está en el catálogo del piloto")
    if isinstance(e, InvalidMetric):
        return tool_error("invalid_metric", str(e))
    if isinstance(e, InvalidArgument):
        return tool_error("invalid_argument", str(e))
    if isinstance(e, NoData):
        return tool_error("no_data", str(e))
    if isinstance(e, DatabaseMissing):
        return tool_error("knowledge_unavailable", "La base de empresas no está disponible.")
    return tool_error("error", str(e))


def _filters(ticker: str | None, tipo_doc: str | None, seccion: str | None, solo_ultimo: bool) -> Filters | None:
    if not (ticker or tipo_doc or seccion or solo_ultimo):
        return None
    return Filters(ticker=ticker.upper() if ticker else None, doc_type=tipo_doc, section_kind=seccion,
                   latest=solo_ultimo)


def _traced_search(retriever, consulta: str, consulta_en: str | None, filters: Filters | None):
    """One retrieval inside its trace span -> the search result, or a ToolError dict when the search failed."""
    ctx = current()
    with tracing.span("retrieval", "retriever",
                      inputs={"query": consulta, "query_en": consulta_en,
                              "filters": filters.__dict__ if filters else None}) as sp:
        try:
            result = retriever.search(consulta, consulta_en, filters)
        except Exception as e:  # noqa: BLE001 - the index is local; any failure is reported, not raised
            ctx.degraded.add("documents")
            sp.fail(f"{type(e).__name__}: {e}", e, code="search_unavailable")
            return tool_error("search_unavailable", f"La búsqueda documental falló: {type(e).__name__}")
        rt = result.trace or {}
        sp.set(confidence=result.confidence if result.hits else None, abstain=result.abstain,
               degraded=result.degraded, hits=len(result.hits), stage_errors=rt.get("errors") or None,
               latency_ms=rt.get("latency_ms"))
        sp.outputs({"documents": [{"page_content": h.chunk.text[:1500],
                                   "metadata": {"chunk_id": h.chunk.chunk_id, "doc_id": h.chunk.doc_id,
                                                "score": h.score, "rank": h.rank}} for h in result.hits]})
        if rt.get("errors"):
            sp.fail("etapa de búsqueda degradada: " + "; ".join(rt["errors"]), code="search_degraded")
    return result


def _search(retriever, consulta: str, consulta_en: str | None, ticker: str | None, tipo_doc: str | None,
            seccion: str | None, solo_ultimo: bool) -> dict:
    ctx = current()
    ctx.doc_searches += 1
    result = _traced_search(retriever, consulta, consulta_en, _filters(ticker, tipo_doc, seccion, solo_ultimo))
    if isinstance(result, dict):
        return result
    if result.degraded:
        ctx.degraded.add("documents")
    if result.abstain or not result.hits:
        return {"status": "insufficient_evidence", "mensaje": NO_EVIDENCE}
    ctx.doc_evidence = True
    out = []
    for f in to_fragments(result):
        cid = ctx.evidence.add("S", {"chunk_id": f.chunk_id, "doc_id": f.doc_id, "title": f.title,
                                     "section": f.section, "page": f.page, "period_end": f.period_end,
                                     "url": f.url})
        out.append({"cita": cid, "documento": f.title, "seccion": f.section, "periodo": f.period_end,
                    "pagina": f.page, "texto": f.text[:MAX_FRAGMENT_CHARS]})
    body = {"status": "ok", "fragmentos": out}
    if result.degraded:
        body["aviso"] = DEGRADED_NOTICE
    return body


def _risks(repo, ticker: str, solo_nuevos: bool) -> dict:
    try:
        risks = repo.riesgos(ticker.upper(), solo_nuevos)
    except RepoError as e:
        return repo_error(e)
    ev = current().evidence
    out = []
    for r in risks:
        d = r.model_dump(mode="json")
        c = d.pop("citation")
        d["cita"] = ev.add("F", {k: v for k, v in c.items() if k != "id" and v is not None})
        out.append(d)
    return {"ticker": ticker.upper(), "riesgos": out}


def make_knowledge_tools(repo, retriever) -> list[FunctionTool]:
    def figures(result) -> dict:
        data = result.model_dump(mode="json")
        return current().evidence.remap(data, data.get("citations") or [], "F")

    @tool(name="buscar_conocimiento")
    def buscar_conocimiento(
        consulta: Annotated[str, Field(description="La pregunta, en el idioma del usuario")],
        consulta_en: Annotated[str | None, Field(
            description="La misma pregunta en inglés (los informes de la SEC están en inglés)")] = None,
        ticker: Annotated[str | None, Field(description="Limita a documentos de este ticker")] = None,
        tipo_doc: Annotated[DocType | None, Field(description="Limita a un tipo de documento")] = None,
        seccion: Annotated[SectionKind | None, Field(description="Limita a un tipo de sección")] = None,
        solo_ultimo: Annotated[bool, Field(description="Solo el informe más reciente de cada tipo")] = False,
    ) -> dict:
        """Busca en la base documental (10-K, 10-Q, 20-F, fichas de ETF, guías de la SEC/FINRA y políticas
        internas). Devuelve fragmentos citables [S#]. Úsala para explicar riesgos, negocio, estrategia o políticas.
        Si devuelve insufficient_evidence, no respondas con conocimiento general."""
        return _search(retriever, consulta, consulta_en, ticker, tipo_doc, seccion, solo_ultimo)

    @tool(name="ficha_empresa")
    def ficha_empresa(ticker: Ticker) -> dict:
        """Ficha de un activo del catálogo: datos básicos, nivel de riesgo, últimos documentos, cifras clave del
        último año y trimestre con variación, y principales riesgos [F#]. Para un ETF trae los datos de su ficha."""
        try:
            return figures(repo.ficha(ticker.upper()))
        except RepoError as e:
            return repo_error(e)

    @tool(name="fundamentales")
    def fundamentales(
        ticker: Ticker,
        metricas: Annotated[list[str], Field(description="Métricas, p. ej. revenue, net_income, eps_diluted, "
                                                         "operating_income, gross_margin")],
        periodo: Literal["anual", "trimestral"] = "anual",
        n: Annotated[int, Field(ge=1, le=12, description="Cuántos periodos")] = 4,
    ) -> dict:
        """Cifras financieras oficiales (SEC XBRL) de una empresa, con cita [F#]. Úsala para cualquier número."""
        try:
            return figures(repo.fundamentales(ticker.upper(), metricas, periodo, n))
        except RepoError as e:
            return repo_error(e)

    @tool(name="comparar_empresas")
    def comparar_empresas(
        tickers: Annotated[list[str], Field(description="Dos o más tickers")],
        metricas: Annotated[list[str], Field(description="Métricas a comparar")],
        periodo: Literal["anual", "trimestral"] = "anual",
    ) -> dict:
        """Compara el último periodo de varias empresas en las mismas métricas [F#], con advertencias de
        comparabilidad (moneda, calendario fiscal)."""
        try:
            return figures(repo.comparar([t.upper() for t in tickers], metricas, periodo))
        except RepoError as e:
            return repo_error(e)

    @tool(name="riesgos_empresa")
    def riesgos_empresa(ticker: Ticker, solo_nuevos: bool = False) -> dict:
        """Factores de riesgo del último informe anual, con su cita [F#]. `solo_nuevos` los compara con el informe
        anterior por título (incluye riesgos reformulados)."""
        return _risks(repo, ticker, solo_nuevos)

    return [buscar_conocimiento, ficha_empresa, fundamentales, comparar_empresas, riesgos_empresa]
