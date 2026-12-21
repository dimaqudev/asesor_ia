# Convenciones comunes (aplican a todos los SPEC-*.md)

## Tech stack
| Capa | Elección | Estado |
|---|---|---|
| Lenguaje y entorno | Python ≥ 3.12, `uv` | ya existe |
| Agentes | `agent-framework-core` y `agent-framework-openai` (MAF, Python) · `agent-framework-anthropic` (pre-release, asesor) · `mcp>=2.3` | se agrega |
| LLM y embeddings | `openai` (SDK oficial) · Anthropic vía MAF | se agrega |
| API | `fastapi`, `uvicorn`, `pydantic-settings` | se agrega |
| Datos | `qdrant-client` (embebido), `sqlite3` (stdlib), `numpy`, `pandas`, `pyyaml` | ya existe |
| Ingesta | `httpx`, `beautifulsoup4`, `lxml`, `pypdf`, `fastembed` (respaldo local + rerank), `rank-bm25` | ya existe |
| Trazas | `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http` (OTLP → LangSmith) | aprobado al pedir trazas en LangSmith |
| Dev | `pytest`, `pytest-asyncio`, `respx` (simula HTTP, también el del SDK `openai`), `ruff` | se agrega |
| Se quita | `mlflow` | se borra |

Aprobar los specs implica aprobar esta lista de dependencias. Cualquier otra requiere preguntar.

## Variables de entorno (`.env`, nunca versionado; `.env.example` con placeholders)
```
OPENAI_API_KEY=            OPENAI_CHAT_MODEL=           OPENAI_EMBEDDING_MODEL=text-embedding-3-small
ANTHROPIC_API_KEY=         ANTHROPIC_CHAT_MODEL=claude-sonnet-5-5
GEMINI_API_KEY=            # opcional (también LLM_GEMINI_API_KEY)
ALPACA_API_KEY=            ALPACA_SECRET_KEY=           ALPACA_PAPER_TRADE=true
ALPACA_TOOLSETS=account,trading,stock-data,news,assets
SEC_USER_AGENT="AsesorIA-research-bot <email>"           EMBED_THREADS=8
ASESORIA_API_KEY=          ORDER_MODE=live_paper        # live_paper | dry_run
ENABLE_SENSITIVE_DATA=false  # true = prompts, args y respuestas en las trazas (redactados)
LANGSMITH_API_KEY=         LANGSMITH_PROJECT=asesoria   LANGSMITH_TRACING=true
LANGSMITH_ENDPOINT=https://api.smith.langchain.com     # EU: https://eu.api.smith.langchain.com
```
Las lee un único `common/settings.py` (pydantic-settings). Ningún módulo lee `os.environ` directamente, salvo el código heredado que se migre.

## Commands
```
uv sync                                               # instala (incluye el grupo dev)
uv run ruff check .                                   # estilo, imports y complejidad por función
uv run lint-imports                                   # capas entre paquetes ([tool.importlinter])
uv run basedpyright                                   # tipos; solo fallan los errores nuevos
uv run xenon --max-absolute D --max-modules C --max-average A advisor api common evaluator knowledge ops rag scripts
uv run pytest -m "not online" -q                      # tests sin red (antes de cada commit)
uv run pytest -m online -q                            # tests con red: OpenAI, SEC, Alpaca (manual)
uv run python -m rag.ingestion.download                   # corpus → data/raw (+ manifest)
uv run python -m rag.ingestion.parse                      # → data/parsed
uv run python -m rag.ingestion.pipeline <exp>/config.yaml # → índice versionado
uv run python -m rag.evaluation.verify <index_id>          # integridad + autobúsqueda
uv run python -m rag.evaluation.run <exp_dir> --split dev
uv run python -m knowledge.build                      # → data/knowledge.db
uv run python -m ops.store init --seed            # → data/ops.db (no borra nada sin --reset)
uv run python scripts/spike_alpaca.py                 # spike de MCP (manual)
uv run python -m scripts.chat                         # chat de terminal (Alpaca falso + dry_run por defecto)
uv run python -m scripts.simulate_advisor             # escenarios E1–E3, G1–G10
uv run python -m api                                  # página web y API local, mercado simulado
uv run uvicorn api.main:app                           # API con Alpaca paper (requiere ASESORIA_API_KEY)
uv run python -m scripts.export_openapi               # docs/openapi.json, al cambiar el contrato
```

## Project structure
```
common/            settings, paths, hashing, embeddings (local | openai), tracing
rag/               búsqueda documental, todo lo que construye y mide el índice
  ingestion/       download, parse, sections (clasificación), chunking, pipeline
  retrieval/       index, stages, query_filters, pipeline, fragments
  evaluation/      golden, metrics, run, catalog, verify (evaluación del índice y de la búsqueda)
  golden/          retrieval_v1.yaml · retrieval_v2.yaml · catalog.jsonl
  experiments/     EXP-*/config.yaml + results/ · LEADERBOARD.md
knowledge/         base de empresas: build, xbrl, repo, catalog · schema_knowledge.sql (knowledge.db)
ops/               estado operativo: store (clientes, perfiles, carteras, órdenes, turnos) · schema.sql (ops.db)
advisor/           agente asesor: agent, prompts/, tools/, policy/, orders, market, mcp_alpaca, middleware, sim/
api/               main, schemas, errors · static/ (página web)
evaluator/         agente evaluador: casos e2e, juez, 5 métricas y exportación (ola 3)
config/            corpus.yaml · runtime.yaml · assets.yaml · xbrl_metrics.yaml · etf_facts.yaml · policy_rules.yaml
data/              raw/ parsed/ policies/ clients/ · knowledge.db · ops.db (los .db, gitignored)
scripts/           chat, simulación, exportar openapi, spikes
tests/             unit/ · integration/ (marker online) · api/
docs/specs/        este mapa, convenciones y SPEC-<module-id>.md
```

## Calidad automática
Los hooks de Claude Code (`.claude/settings.json`, scripts en `.claude/hooks/`) aplican los mismos chequeos que el proyecto `rag`:
- **Al editar un `.py`:** ruff sobre ese archivo, con complejidad ciclomática ≤ 10, ≤ 12 ramas y ≤ 50 sentencias por función.
- **Al terminar una tarea con cambios en Python:** ruff, `lint-imports`, `basedpyright` y `xenon` sobre todo el proyecto.
- **Capas:** `scripts` → `api` → `advisor` → `knowledge | ops` → `rag` → `common`. Cada capa importa solo de las de abajo. Dentro de `rag`, `ingestion` y `retrieval` no se importan entre sí, solo `evaluation` las usa a ambas.
- **Tipos:** los 75 errores que ya había están en `.basedpyright/baseline.json`; solo fallan los nuevos.

Si un chequeo falla, se corrige el código. No se suben umbrales, no se agregan `noqa` ni excepciones a las capas, y el baseline no se regenera para esconder un error.

## Code style
Es el estilo del código existente: docstring de módulo que explica **por qué**, `from __future__ import annotations`, type hints, líneas ≤ 118 y sin abstracciones especulativas. Los identificadores de código van en inglés. **Los nombres y descripciones de tools que ve el LLM van en español**: el docstring de una tool es parte del prompt.

```python
"""Company tools: numbers come from knowledge.db (exact, citable), never from the LLM."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from knowledge import repo


class ToolError(BaseModel):
    status: Literal["error"] = "error"
    code: str                 # unknown_ticker | no_data | invalid_metric | ...
    message: str              # en español, accionable para el LLM
    retryable: bool = False


def fundamentales(ticker: Annotated[str, Field(description="Ticker, p. ej. AAPL")],
                  metricas: list[str], periodo: Literal["anual", "trimestral"] = "anual",
                  n: int = 4) -> dict:
    """Cifras financieras oficiales (SEC XBRL) de una empresa, con cita [F#]. Úsala para números."""
    try:
        return repo.fundamentales(ticker.upper(), metricas, periodo, n).model_dump()
    except repo.UnknownTicker:
        return ToolError(code="unknown_ticker", message=f"{ticker} no está en el catálogo").model_dump()
```
Reglas:
- **Las tools nunca lanzan excepciones al LLM:** devuelven `ToolError`.
- **Las funciones de dominio son puras y testeables sin red.** La red se aísla en adaptadores.
- **Todo artefacto derivado se versiona por hash de sus entradas**: índice, `knowledge.db`, caché de embeddings.

## Testing strategy
| Nivel | Dónde | Red | Cuándo corre |
|---|---|---|---|
| Unit | `tests/unit/` | no (`respx`, fakes, reloj falso) | cada commit |
| Calidad de datos | `tests/unit/test_*_quality.py` (sobre artefactos construidos) | no | después de construir |
| Integración online | `tests/integration/`, `@pytest.mark.online` | sí | manual, antes de un hito |
| API | `tests/api/` (TestClient + agente falso) | no | cada commit (ola 2) |
| Evaluación | `rag/evaluation/` (búsqueda) · `evaluator/` (agente) | sí | por experimento o hito |

Cobertura: ≥ 90% de líneas en módulos deterministas (`knowledge`, `advisor/policy`, `advisor/tools/calculator.py`, `rag/retrieval/fragments`). No se fija meta para adaptadores de red.

## Boundaries
- **Siempre:**
  - Correr `pytest -m "not online"` y `ruff` antes de cada commit.
  - Leer secretos solo vía `settings`.
  - Cambiar **una variable por experimento** y registrar la decisión en `LEADERBOARD.md`.
  - Comparar solo dentro del mismo corpus y la misma versión del golden.
  - Paper trading.
- **Preguntar primero:**
  - Dependencias fuera de la lista de arriba.
  - Cambiar la evidencia del golden.
  - Cambiar un esquema SQL ya aprobado.
  - Agregar toolsets MCP.
  - Mirar el split **test** más de una vez.
  - Gastar más de USD 5 acumulados en APIs.
  - Borrar datos de `ops.db`.
- **Nunca:**
  - Versionar `.env` o claves.
  - `ALPACA_PAPER_TRADE=false`.
  - Exponer `close_all_positions` o `cancel_all_orders`.
  - Text-to-SQL.
  - Que el LLM decida la idoneidad.
  - Generar la verdad del golden con un LLM.
  - Borrar o saltar tests para que pasen.
  - `git push --force`.
