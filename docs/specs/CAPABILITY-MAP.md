# Capability Map: AsesorIA (piloto, reto técnico)

| | |
|---|---|
| Estado | **Aprobado el 2026-12-18**: P1 (la calculadora es una tool), P2 (proveedores directos), P3 (+ 20-F de Credicorp, sin curación manual por ahora), P4 (sí), P5 (`docs/specs/`). Specs de la ola 1 aprobados; los de la ola 2, el 2026-12-19 |
| Fuentes | Reto técnico (documento de Credicorp Capital, no versionado) · [Propuesta D1 + BD](../ideas/asesoria-d1-base-empresas.md) · [5 diseños](../ideas/asesoria-5-disenos.md) · [SPEC v0.1](SPEC.md), reemplazado donde contradice el reto |
| Índice | Este mapa es el índice. Convenciones comunes: [CONVENTIONS.md](CONVENTIONS.md). Cada módulo: `SPEC-<module-id>.md` |

## Decisiones vigentes
1. **Arquitectura D1:** un solo agente de Microsoft Agent Framework (`Agent` + `@tool` + `MCPStdioTool`), Python 3.12 y uv.
2. **Proveedores de modelos directos, sin intermediarios:**
   *(Cambio aprobado el 2026-12-19 con los specs de la ola 2, por las claves disponibles: no hay de OpenAI.)*
   - **Asesor:** Claude `claude-sonnet-5-5` vía `AnthropicClient` (`agent-framework-anthropic`, pre-release, versión fija en `uv.lock`). Probado con tools y aprobación humana.
   - **Embeddings:** modelo local `embeddinggemma-300m` (EXP-007). OpenAI y Gemini quedan implementados y se activan por config (EXP-008, EXP-013).
   - **Juez del evaluador:** conviene otra familia que la del asesor, para reducir el sesgo de autopreferencia. Candidato: Gemini, que como juez no necesita tools; falta medir si alcanza su cuota gratuita. Se decide en la ola 3.
3. **De D2 se adoptan dos piezas:** `OrderGuard` y abstención dentro de la tool de búsqueda.
4. **Persistencia:** SQLite (`knowledge.db` reconstruible y `ops.db` operativo) y Qdrant embebido.
5. **Corpus v2:** los 23 documentos actuales **+ el 20-F FY2025 de Credicorp (BAP)** (CIK 1001290, accession `0001001290-26-000008`, presentado el 2026-04-27). Además, XBRL `companyfacts` de AAPL, MSFT, NVDA y BAP, y datos curados de ETF.
   - **Hallazgo verificado:** en `companyfacts`, el 20-F FY2025 de BAP **no aporta cifras financieras**. Las últimas disponibles son de FY2024, en **PEN** y con taxonomía `ifrs-full`. Las cifras FY2025 de BAP **no se curan por ahora**: la BD las marca `stale` y el agente las busca vía RAG del 20-F (ver SPEC-company-db).
9. **La calculadora financiera es una tool** de `advisor-agent` (`advisor/tools/calculator.py`, funciones puras), no parte de `policy-engine`. El motor hace su propia aritmética interna (montos, % de cartera) sin depender de la tool.
6. **Órdenes:** solo compra, paper trading, con aprobación de MAF + ticket + `OrderGuard`. El evaluador corre en `dry_run`, salvo 1 caso `live_paper`.
7. **6 clientes simulados.** Respuestas en español.
8. **Sin UI obligatoria:** Swagger `/docs`, y una página mínima solo si sobra tiempo.

## Módulos

| Module id | Responsabilidad | Depende de | Spec |
|---|---|---|---|
| `knowledge-index` | Ingesta (corpus v2), clasificación de secciones, embeddings OpenAI con caché, índice versionado, verificación de integridad | — | [SPEC-knowledge-index](SPEC-knowledge-index.md) |
| `retrieval` | Búsqueda (densa, BM25 de respaldo, filtros explícitos), abstención τ, citas `[S#]`, experimentos y leaderboard | `knowledge-index` | [SPEC-retrieval](SPEC-retrieval.md) |
| `company-db` | `knowledge.db` por empresa: identidad, documentos, secciones, fundamentales, risk factors (+ diff), ETF; consultas tipadas | `knowledge-index` | [SPEC-company-db](SPEC-company-db.md) |
| `ops-store` | `ops.db`: clientes, perfiles, posiciones, órdenes (máquina de estados), snapshots, noticias, `tool_calls`, sesiones | — | [SPEC-ops-store](SPEC-ops-store.md) |
| `policy-engine` | Motor de reglas determinista: idoneidad, límites de concentración y por orden | `company-db`, `ops-store` | [SPEC-policy-engine](SPEC-policy-engine.md) |
| `market-mcp` | `MCPStdioTool` de Alpaca: allowlist, solo paper, aprobación en `place_stock_order` | — | [SPEC-market-mcp](SPEC-market-mcp.md) |
| `advisor-agent` | Agente MAF: prompt, tools (incluida `calculadora_financiera`), middleware (Audit, Evidence, Untrusted, OrderGuard), sesiones, validador | `retrieval`, `company-db`, `ops-store`, `policy-engine`, `market-mcp` | [SPEC-advisor-agent](SPEC-advisor-agent.md) |
| `api` | FastAPI con rutas OpenAPI | `advisor-agent`, `ops-store` | [SPEC-api](SPEC-api.md) |
| `evaluator` | Evaluador independiente por HTTP: 5 métricas, JSON/CSV, fallos | `api` (contrato), `retrieval` (métricas), `company-db` (verdad numérica) | ola 3 |

## Orden de construcción
- **Ola 1:** `market-mcp` + `ops-store` (spike de riesgo: una orden aprobada en Alpaca paper) → `knowledge-index` → `retrieval` ‖ `company-db`.
- **Ola 2:** `policy-engine` → `advisor-agent` → `api`.
- **Ola 3:** `evaluator` → entregables.

## Interfaces en las fronteras
| Proveedor → consumidor | Contrato |
|---|---|
| `knowledge-index` → `retrieval` | `artifacts/indexes/<index_id>/{manifest.json, chunks.jsonl}` + colección Qdrant `<index_id>`. Cada chunk trae `section_id` y `section_kind` en `meta` |
| `knowledge-index` → `company-db` | `data/parsed/*.json` + `rag.ingestion.sections.classify()`: una sola definición de `section_kind` |
| `retrieval` → `advisor-agent` | `Retriever.search(query, query_en=None, filters=None) -> RetrievalResult` · `to_fragments(result) -> list[Fragment]` · `result.abstain` |
| `company-db` → consumidores | `knowledge.repo`: `ficha`, `fundamentales`, `comparar`, `riesgos`, `etf`, `company` (modelos Pydantic con cita `[F#]`) |
| `ops-store` → consumidores | `ops.store.OpsStore`: repos `clients`, `orders`, `snapshots`, `news`, `tool_calls`, `sessions` |
| `market-mcp` → `advisor-agent` | `make_alpaca_tool(settings) -> MCPStdioTool` |
| `policy-engine` → `advisor-agent` | `evaluate(PolicyInput, PolicyRules) -> SuitabilityResult` (puro, sin red ni LLM) |
| `advisor-agent` → `api` | `Advisor.chat(...)` y `Advisor.decide(...)` → `TurnResult` |
| `api` → `evaluator` | `openapi.json` versionado. El evaluador no importa código del asesor |

## Qué queda fuera del mapa
README, diagrama, video, limpieza (MLflow, índice EXP-001, código muerto) y el primer commit. Son tareas del plan.
