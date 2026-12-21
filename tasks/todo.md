# Tareas: AsesorIA, ola 1
Plan: [plan.md](plan.md) · Specs: [docs/specs/](../docs/specs/CAPABILITY-MAP.md)

Definition of Done (todas las tareas):
- `uv run ruff check .` y `uv run pytest -m "not online" -q` en verde;
- sin secretos en el diff;
- el spec se actualiza si cambió una decisión;
- un commit por tarea.

---

## Fase 0: cimientos

### T0: Primer commit ★ (XS)
**Descripción:** El repo no tiene commits. Se versiona el estado actual antes de cualquier limpieza, para que todo sea reversible.
**Criterios de aceptación:**
- [x] `git log` muestra 1 commit en `main`.
- [x] `git ls-files` no incluye `.env`, `data/raw/*` (salvo `manifest.json`), `data/parsed/`, `artifacts/`, `mlflow.db` ni `mlruns/`.
**Verificación:** `git status` limpio; revisar `git ls-files | grep -iE "env|key|secret"` (vacío salvo `.env.example`).
**Dependencias:** ninguna · **Archivos:** `.gitignore` (si falta algo)

### T1: Settings, dependencias, tests y salida de MLflow ★ (M)
**Descripción:**
- Agregar **todas** las dependencias de la ola 1 (ningún carril vuelve a tocar `pyproject.toml` ni `uv.lock`): `agent-framework`, `mcp>=2.2,<3`, `openai`, `pydantic-settings`; dev: `pytest`, `pytest-asyncio`, `respx`, `ruff`.
- Quitar `mlflow` y `_log_mlflow`.
- Crear `common/settings.py` con **todos** los campos de la ola 1 y `ASESORIA_ENV_FILE`.
- `common/paths.py` acepta `ASESORIA_CORPUS_DIR` y `ASESORIA_ARTIFACTS_DIR`.
- Contrato vacío de `rag/ingestion/sections.py` (`SectionInfo` + firma de `classify`).
- Actualizar `.env.example` y configurar pytest (markers `online`, `asyncio`) y ruff.
**Criterios de aceptación:**
- [x] `uv sync` limpio, sin `mlflow`.
- [x] `Settings()` lee el `.env`; una clave faltante da un error claro solo al usarse.
- [x] `uv run python -m rag.evaluation.run rag/experiments/EXP-002_multilingual-emb --split dev` reproduce MRR@8 = 0.510 sin MLflow.
**Verificación:** `uv run pytest -m "not online" -q` (test de settings); se borran `mlflow.db` y `mlruns/`.
**Dependencias:** T0 · **Archivos:** `pyproject.toml`, `uv.lock`, `common/settings.py`, `common/paths.py`, `rag/ingestion/sections.py` (contrato), `.env.example`, `evaluation/run.py`, `tests/unit/test_settings.py`, `tests/unit/test_paths.py`

---

## Fase 1: riesgo externo + estado operativo

### T2: Fábrica `make_alpaca_tool` ★ (S)
**Descripción:** `advisor/mcp_alpaca.py` con `ALPACA_ALLOWLIST`, `APPROVAL_MODE` y las validaciones MM-1 y MM-4 ([SPEC-market-mcp](../docs/specs/SPEC-market-mcp.md)).
**Criterios de aceptación:**
- [x] Con settings válidos, construye un `MCPStdioTool` con la allowlist y `place_stock_order` en `always_require_approval` y `default` explícito.
- [x] `ALPACA_PAPER_TRADE != "true"` o una clave faltante → excepción sin valores de claves.
**Verificación:** `uv run pytest tests/unit/test_mcp_alpaca.py -q`
**Dependencias:** T1 · **Archivos:** `advisor/__init__.py`, `advisor/mcp_alpaca.py`, `tests/unit/test_mcp_alpaca.py`

### T3: Spike de Alpaca de punta a punta ★ (M) · requiere claves y horario de mercado
**Descripción:** `scripts/spike_alpaca.py`: un `Agent` MAF mínimo con el tool de T2. Hace quote de AAPL y luego intenta comprar 1 AAPL: muestra `user_input_requests`, rechaza (no se crea orden), vuelve a intentar y aprueba (se crea la orden). Además, el test online de la allowlist. Los nombres y argumentos verificados de las tools se registran en el spec.
**Criterios de aceptación:**
- [ ] Las tools visibles para el LLM son exactamente la allowlist (test online).
- [ ] Con rechazo no hay orden. Con aprobación, `get_order_by_id` devuelve `filled` (en horario) o `accepted` (fuera de horario).
- [ ] Las respuestas de "Verificar al implementar" quedan escritas en SPEC-market-mcp.
**Verificación:** `uv run pytest -m online tests/integration/test_alpaca_online.py -q` + correr el spike (manual) + revisar la orden en el dashboard paper de Alpaca.
**Dependencias:** T2 · **Archivos:** `scripts/spike_alpaca.py`, `tests/integration/test_alpaca_online.py`, `docs/specs/SPEC-market-mcp.md`

### T4: `ops-store`: esquema + máquina de estados ★ (M)
**Descripción:** `ops/schema.sql`, `OpsStore` (WAL, reloj inyectable) y `OrdersRepo` con `create_ticket`, `transition` y `valid_ticket` ([SPEC-ops-store](../docs/specs/SPEC-ops-store.md)).
**Criterios de aceptación:**
- [x] Tabla exhaustiva de transiciones: las válidas pasan y las inválidas lanzan `InvalidTransition`.
- [x] Con el reloj falso, el ticket es válido a los 4:59 y no a los 5:01. `valid_ticket` rechaza otra sesión, otro símbolo y otra cantidad.
**Verificación:** `uv run pytest tests/unit/test_ops_orders.py -q`
**Dependencias:** T1 · **Archivos:** `knowledge/__init__.py`, `ops/schema.sql`, `ops/store.py`, `tests/unit/test_ops_orders.py`

### T5: `ops-store`: repos restantes + clientes simulados + CLI ★ (M)
**Descripción:** Repos `clients` (perfil vigente, posiciones, efectivo), `snapshots`, `news` (`untrusted`), `tool_calls` (truncado a 8 KB y redacción) y `sessions`. `data/clients/clients.yaml` con C001 a C006. `python -m ops.store init [--seed] [--reset]`.
**Criterios de aceptación:**
- [x] `init --seed` dos veces no duplica datos, e `init` sin `--reset` no borra órdenes.
- [x] `tool_calls` redacta `*_KEY`, `*_SECRET` y `Authorization`, y trunca con la marca `truncated`.
- [x] C002: cartera ≈ USD 60,000 según el spec.
**Verificación:** `uv run pytest tests/unit/test_ops_repos.py -q` · `uv run python -m ops.store init --seed`
**Dependencias:** T4 · **Archivos:** `ops/store.py`, `data/clients/clients.yaml`, `tests/unit/test_ops_repos.py`

### Checkpoint A
- [ ] Todos los tests sin red en verde.
- [ ] Orden aprobada en paper trading demostrada (T3).
- [ ] Revisión contigo antes de seguir.

---

## Fase 2: índice semántico

### T6: Offsets exactos + clasificación de secciones ★ (M)
**Descripción:**
- `rag/ingestion/sections.py` con `classify(doc)` (`section_id`, `section_kind`; reglas para 10-K, 10-Q, políticas, guías y fact sheets; la del 20-F en T8).
- `chunking`: `start`/`end` al texto recortado y `section_id`/`section_kind` en `meta`.
- `pipeline`: `chunk_version: 2` en el hash.
**Criterios de aceptación:**
- [x] `parsed[start:end] == text` en el 100% de los chunks del nuevo índice.
- [x] n de `risk_factor` del 10-K vigente: AAPL 28, NVDA 27 y MSFT 8 (igual que el catálogo).
**Verificación:** `uv run pytest tests/unit/test_sections.py tests/unit/test_chunking.py -q`
**Dependencias:** T1 · **Archivos:** `rag/ingestion/sections.py`, `rag/ingestion/chunking.py`, `rag/ingestion/pipeline.py`, `tests/unit/test_sections.py`, `tests/unit/test_chunking.py`

### T7: `OpenAIEmbedder` + caché ★ (M) · requiere `OPENAI_API_KEY`
**Descripción:** Prefijos `openai:<model>[@dims]` y `local:` en `common/embeddings.py`. Lotes de 128, reintentos, validación de salida y caché SQLite por `(model, dims, sha256)`. Se cuentan tokens y costo.
**Criterios de aceptación:**
- [x] Unit (`respx`): lotes y orden, 429 → reintento → OK, 401 → error claro, caché sin llamada, NaN → error.
- [ ] Online: dimensión 1536, norma 1, mismo texto dos veces con coseno ≥ 0.999 y sanidad multilingüe. *(pendiente: falta OPENAI_API_KEY)*
- [x] Las configs sin prefijo (EXP-001 y EXP-002) siguen usando fastembed.
**Verificación:** `uv run pytest tests/unit/test_embeddings.py -q` · `uv run pytest -m online tests/integration/test_embeddings_online.py -q`
**Dependencias:** T1 · **Archivos:** `common/embeddings.py`, `common/emb_cache.py`, `tests/unit/test_embeddings.py`, `tests/integration/test_embeddings_online.py`

### T8: Corpus v2 (BAP) con descarga incremental ★ (M) · requiere `SEC_USER_AGENT`
**Descripción:**
- `download` respeta el lock: los docs ya presentes en `manifest.json` con su archivo raw no se vuelven a bajar (`--refresh` explícito para forzarlo).
- Se agrega BAP 20-F a `corpus.yaml`, se descarga y se parsea.
- Regla del 20-F en `classify` (riesgos entre "D. Risk Factors" y el siguiente apartado con letra).
- `currency: PEN` en la metadata.
**Criterios de aceptación:**
- [x] El manifest tiene 24 docs. Los sha256 de los 23 anteriores no cambian.
- [x] `classify` del 20-F devuelve ≥ 1 `risk_factor`. El conteo real se revisa a mano y se fija en el test. *(26, aprobados el 2026-12-19)*
- [ ] *`currency: PEN`: pasa a T14 (`config/assets.yaml`), no a la metadata de chunks.*
**Verificación:** `uv run python -m rag.ingestion.download && uv run python -m rag.ingestion.parse` · comparar los sha256 · `uv run pytest tests/unit/test_sections.py -q`
**Dependencias:** T6 · **Archivos:** `rag/ingestion/download.py`, `config/corpus.yaml`, `rag/ingestion/sections.py`, `rag/ingestion/parse.py` (si hace falta), `tests/unit/test_sections.py`

### T9: Build atómico + `verify` + índice v2 con OpenAI ★ (M)
**Descripción:**
- `pipeline` construye en un temporal y renombra al final; registra `embedding_provider`, `tokens`, `usd_estimate`, `cache_hits` y `api_calls`.
- `rag/evaluation/verify.py` con los chequeos del spec (○ autobúsqueda recortable).
- Configs de EXP-007 (local, corpus v2) y EXP-008 (`openai:text-embedding-3-small`), y construcción de ambos índices.
**Criterios de aceptación:**
- [ ] Índice de OpenAI construido en < 3 min, con `usd_estimate` < USD 0.05; reconstruir → 0 llamadas a la API. *(pendiente: falta OPENAI_API_KEY; reconstruir sin llamadas ya probado con API simulada)*
- [ ] `verify` en verde en ambos índices. API simulada caída a mitad → no queda directorio de índice. *(EXP-007 y API simulada: hecho; EXP-008 espera la clave)*
**Verificación:** `uv run python -m rag.ingestion.pipeline rag/experiments/EXP-008_*/config.yaml` · `uv run python -m rag.evaluation.verify <id>` · `uv run pytest tests/unit/test_pipeline_atomic.py -q`
**Dependencias:** T7, T8 · **Archivos:** `rag/ingestion/pipeline.py`, `rag/evaluation/verify.py`, `rag/experiments/EXP-007_*/config.yaml`, `rag/experiments/EXP-008_*/config.yaml`, `tests/unit/test_pipeline_atomic.py`

### Checkpoint B
- [ ] Tests en verde; `verify` en verde; costo registrado.
- [ ] Revisión contigo.

---

## Fase 3: búsqueda

### T10: Mover la evaluación + catálogo con `classify` + golden v2 ★ (M)
**Descripción:**
- `evaluation/*.py` se mueve a `rag/evaluation/` (con imports y docstrings actualizados).
- `catalog.py` usa `rag.ingestion.sections.classify`.
- `rag/golden/retrieval_v2.yaml` = v1 + 4 a 6 casos de BAP, con la evidencia por sección o cita literal del catálogo (○ reducible a 2).
**Criterios de aceptación:**
- [x] EXP-002 con golden v1 reproduce MRR@8 = 0.510 desde el nuevo módulo.
- [x] `load_golden(v2)` resuelve todos los spans (0 evidencias sin resolver) y BAP queda en el mismo grupo/split coherente. *(6 casos BAP aprobados y u07 corregida el 2026-12-19)*
**Verificación:** `uv run python -m rag.evaluation.run rag/experiments/EXP-002_multilingual-emb --split dev` · `uv run python -m rag.evaluation.golden rag/golden/retrieval_v2.yaml`
**Dependencias:** T8 · **Archivos:** `rag/evaluation/{__init__,golden,metrics,run,catalog}.py`, `rag/golden/retrieval_v2.yaml`

### T11: Filtros explícitos + `query_en` + `to_fragments` ★ (M)
**Descripción:** `Retriever.search(query, query_en, filters)` con semántica de exclusión (RT-4); densa con `query` y BM25 con `query_en`; `rag/retrieval/fragments.py` con citas `S1..Sn` (RT-1). Se borra `IndexView.vectors`.
**Criterios de aceptación:**
- [x] `ticker=AAPL` conserva políticas y quita MSFT; `section_kind` es estricto; `latest` elige el 10-K 2026.
- [x] Los fragmentos traen `cite`, título, sección, periodo y URL, en orden de rango.
**Verificación:** `uv run pytest tests/unit/test_retrieval_filters.py tests/unit/test_fragments.py -q`
**Dependencias:** T9, T10 · **Archivos:** `rag/retrieval/pipeline.py`, `rag/retrieval/query_filters.py`, `rag/retrieval/fragments.py`, `rag/retrieval/index.py`, `tests/unit/test_retrieval_filters.py`, `tests/unit/test_fragments.py`

### T12: Abstención por índice + degradación a BM25 + caché de consultas ★ (S)
**Descripción:** τ por `index_id` desde `config/runtime.yaml` (RT-2, sin τ por defecto). Si la etapa densa falla, BM25 perezoso con `degraded=True` y sin abstención. LRU de embeddings de consulta.
**Criterios de aceptación:**
- [x] Confianza < τ → `abstain`; τ ausente → error al cargar.
- [x] Etapa densa que lanza error → resultados BM25, `degraded=True` y `trace.errors` no vacío.
**Verificación:** `uv run pytest tests/unit/test_retrieval_resilience.py -q`
**Dependencias:** T11 · **Archivos:** `rag/retrieval/pipeline.py`, `config/runtime.yaml`, `tests/unit/test_retrieval_resilience.py`

### T13: Experimentos y adopción ★/○ (M) · gasto en API < USD 1
**Descripción:**
- ★ Correr EXP-007 y EXP-008 en dev con el golden v2 y aplicar la regla de no inferioridad.
- ○ EXP-009 (large@1024), EXP-010 (filtro de metadatos) y EXP-011 (densa con `query_en`).
- Recalibrar τ y escribir `runtime.yaml`. Llenar la columna Decision y los `NOTES.md`.
**Criterios de aceptación:**
- [x] Decisión registrada con ΔMRR e IC95, lista fixed/broken, p95 de latencia y costo. *(EXP-007 adoptado; EXP-008 y EXP-013 sin medir por falta de clave y de cuota)*
- [x] `runtime.yaml` con `index_id`, cfg y τ de la config adoptada. *(EXP-007, τ 0.5129)*
**Verificación:** `uv run python -m rag.evaluation.run rag/experiments/EXP-008_* --split dev` · revisar `LEADERBOARD.md`
**Dependencias:** T12 · **Archivos:** `rag/experiments/EXP-00{7..11}_*/{config.yaml,NOTES.md}`, `rag/experiments/LEADERBOARD.md`, `config/runtime.yaml`

### Checkpoint C
- [ ] Config adoptada no inferior a EXP-002 (o la desviación documentada).
- [ ] Se borra el índice de EXP-001 en disco.
- [ ] Revisión contigo.

---

## Fase 4: base por empresa

### T14: `knowledge.db`: esquema + identidad, documentos, secciones y riesgos ★ (M)
**Descripción:**
- `knowledge/schema_knowledge.sql` y `knowledge/build.py`: build idempotente por hash y atómico.
- `config/assets.yaml` (9 tickers: sector, `risk_level`, `risk_basis`, moneda, cierre fiscal).
- Tablas `companies`, `documents` (con `is_latest`), `sections` y `risk_factors` (○ diff `new/kept/removed`).
**Criterios de aceptación:**
- [x] Conteo de `risk_factors` del 10-K vigente = 28/27/8; si hay diff, new + kept = conteo actual.
- [x] FK y PK sin violaciones; un segundo build con las mismas entradas es un no-op.
**Verificación:** `uv run python -m knowledge.build` · `uv run pytest tests/unit/test_knowledge_quality.py -q`
**Dependencias:** T8 · **Archivos:** `knowledge/schema_knowledge.sql`, `knowledge/build.py`, `config/assets.yaml`, `tests/unit/test_knowledge_quality.py`

### T15: Fundamentales XBRL ★ (M) · requiere `SEC_USER_AGENT`
**Descripción:**
- `knowledge/xbrl.py`: descarga `companyfacts` de 4 CIK a `data/raw/xbrl/` con sha256.
- `config/xbrl_metrics.yaml` (us-gaap e ifrs-full).
- Normalización: duración, duplicados por `filed`, Q4 derivado y moneda. `stale` para BAP.
**Criterios de aceptación:**
- [x] AAPL, MSFT y NVDA: 6 métricas núcleo × (2 FY + 2 Q) = 100%. BAP: FY2024 en PEN. *(72/72; 2 son BPA de Q4 estimado, marcado `estimated`)*
- [x] Cruce: `revenue` y `net_income` del último FY de AAPL, MSFT y NVDA aparecen literalmente en su 10-K parseado (6/6).
**Verificación:** `uv run python -m knowledge.build` · `uv run pytest tests/unit/test_knowledge_quality.py -q`
**Dependencias:** T14 · **Archivos:** `knowledge/xbrl.py`, `config/xbrl_metrics.yaml`, `knowledge/build.py`, `tests/unit/test_knowledge_quality.py`

### T16: `repo.py` + `etf_facts` + pruebas del repo ★ (M)
**Descripción:**
- `knowledge/repo.py`: `company`, `ficha`, `fundamentales`, `comparar` (aviso de calendario y moneda), `riesgos` y `etf`, con salidas Pydantic y cita `[F#]`, errores tipados y solo parámetros.
- `config/etf_facts.yaml` curado con `quote` (○ si se pospone la curación, `etf()` devuelve "no disponible, usar RAG").
**Criterios de aceptación:**
- [x] `ficha("AAPL")`, `fundamentales("BAP", ["revenue"], "anual", 2)` (con `stale=true`) y `riesgos("NVDA")` devuelven datos con cita.
- [x] `UnknownTicker` / `InvalidMetric`. `comparar(MSFT, AAPL)` incluye el aviso de calendario. Cada `quote` de ETF está en el texto parseado. *(ETF sin curar: 0 citas por ahora)*
- [x] p95 del repo < 20 ms. *(≤ 4.6 ms con la CPU libre)*
**Verificación:** `uv run pytest tests/unit/test_repo.py tests/unit/test_knowledge_quality.py -q`
**Dependencias:** T15 · **Archivos:** `knowledge/repo.py`, `config/etf_facts.yaml`, `tests/unit/test_repo.py`, `tests/unit/test_knowledge_quality.py`

### Checkpoint D: fin de la ola 1
- [ ] Todos los success criteria de los 5 specs de la ola 1 marcados.
- [ ] Revisión contigo → specs de la ola 2 (`policy-engine`, `advisor-agent`, `api`).

---

# Ola 2
Definition of Done: la misma de arriba.

## Fase 5: idoneidad

### T17: Compras del día, compras comprometidas y cartera actualizada en `ops-store` ★ (S)
**Criterios de aceptación:**
- [x] `orders.bought_today(client_id, day)` usa el día de mercado (America/New_York) y excluye fallidas y canceladas; `orders.committed(client_id)` devuelve las enviadas y aún no ejecutadas.
- [x] `clients.apply_fill(ticket_id, price)` actualiza posición, costo promedio y efectivo en una transacción; la segunda llamada no hace nada; sin orden `filled` lanza error.
**Verificación:** `uv run pytest tests/unit/test_ops_portfolio.py -q` · **Dependencias:** ninguna · **Archivos:** `ops/store.py`, `tests/unit/test_ops_portfolio.py`

### T18: Motor de reglas y parámetros con cita ★ (M)
**Criterios de aceptación:**
- [x] `evaluate()` es pura e implementa las 13 reglas, el orden de prioridad del veredicto y el monto máximo.
- [x] Ningún número de política en el código. Cada `quote` de `config/policy_rules.yaml` aparece literal en su sección y contiene el número.
**Verificación:** `uv run pytest tests/unit/test_policy_engine.py tests/unit/test_policy_rules.py -q` · **Dependencias:** ninguna · **Archivos:** `advisor/policy/{__init__,engine,rules}.py`, `config/policy_rules.yaml`, tests

### T19: 54 veredictos a mano y consistencia del monto máximo ★ (S)
**Criterios de aceptación:**
- [x] 6 clientes × 9 activos: 54/54 contra la tabla escrita a mano desde las políticas.
- [x] Con carteras generadas, comprar `max_qty` pasa y `max_qty + 1` falla. Cobertura de `advisor/policy` ≥ 95%.
**Verificación:** `uv run pytest tests/unit/test_policy_matrix.py -q` · **Dependencias:** T17, T18 · **Archivos:** `tests/unit/test_policy_matrix.py`

### Checkpoint E
- [ ] Tests en verde y commit subido. Muestro los 54 veredictos.

## Fase 6: agente

### T20: Calculadora y tendencia ★ (S)
**Criterios de aceptación:**
- [x] Las 7 operaciones y `analizar_tendencia` (retornos, SMA, volatilidad, beta contra IVV) coinciden con valores calculados a mano; entradas inválidas devuelven `ToolError`.
**Verificación:** `uv run pytest tests/unit/test_calculator.py tests/unit/test_trend.py -q` · **Dependencias:** ninguna · **Archivos:** `advisor/tools/{calculator,trend}.py`, tests

### T21: `MarketGateway` y Alpaca falso ★ (M)
**Criterios de aceptación:**
- [x] Un solo módulo interpreta quotes, barras, cuenta y órdenes; usa ask y, si no hay, el último cierre, con su fecha. Formato tomado del código de `alpaca-mcp-server` 2.4.1 (JSON de la API REST dentro de un sobre `_alpaca_mcp_security`/`data`); falta confirmarlo con claves (T3).
- [x] El falso simula: ejecutada, aceptada, error, tiempo agotado y caída total. Vive en `advisor/sim/fake_alpaca.py` (no en `tests/fakes/`): lo usan también el simulador y el evaluador.
**Verificación:** `uv run pytest tests/unit/test_market_gateway.py -q` · **Dependencias:** ninguna · **Archivos:** `advisor/market.py`, `tests/fakes/alpaca.py`, tests

### T22: Tabla `turns` y middleware `Audit`, `Evidence`, `Untrusted` y límites ★ (M)
**Criterios de aceptación:**
- [x] Cada tool queda en `tool_calls`; los ids de cita son únicos en la sesión; `</datos_externos>` incrustado queda neutralizado; tope de 12 llamadas. La numeración de citas la hacen las tools con `TurnContext.evidence` (no un middleware que re-parsea texto).
**Verificación:** `uv run pytest tests/unit/test_middleware.py -q` · **Dependencias:** T21 · **Archivos:** `knowledge/{ops.py,schema_ops.sql}`, `advisor/middleware.py`, tests

### T23: Tools de conocimiento, empresa y cliente ★ (M)
**Criterios de aceptación:**
- [x] Ninguna tool acepta `client_id`; sin evidencia no se devuelven fragmentos; los errores son `ToolError`.
**Verificación:** `uv run pytest tests/unit/test_tools.py -q` · **Dependencias:** T19 a T22 · **Archivos:** `advisor/tools/{knowledge,client}.py`, tests

### T24: Flujo de órdenes ★ (M)
**Criterios de aceptación:**
- [x] Sin ticket vigente e idéntico: 0 llamadas a Alpaca y 0 aprobaciones mostradas. `client_order_id = ticket_id` es obligatorio: ata la aprobación al ticket.
- [x] 4:59 ejecuta y 5:01 vence; se revalida al aprobar; sin reintentos; doble aprobación ejecuta una vez.
**Verificación:** `uv run pytest tests/unit/test_order_flow.py -q` · **Dependencias:** T23 · **Archivos:** `advisor/orders.py`, `advisor/middleware.py`, tests

### T25: `Advisor`, prompt, validador y sesiones ★ (M)
**Criterios de aceptación:**
- [x] Con LLM guionado: citas inventadas eliminadas, frase exacta sin evidencia, disclaimer siempre, sesión recuperada tras reinicio.
- [ ] Con Claude real y Alpaca falso en `dry_run`: los 3 escenarios, con traza guardada. Listo para correr: `uv run python -m scripts.simulate_advisor --llm claude` (necesita `ANTHROPIC_API_KEY`). Con LLM guionado: 13/13 escenarios (E1–E3, G1–G10).
**Verificación:** `uv run pytest tests/unit/test_advisor.py tests/unit/test_agent_parts.py -q` · `uv run python -m scripts.simulate_advisor` · **Dependencias:** T24 · **Archivos:** `advisor/{agent,validator}.py`, `advisor/prompts/advisor_v1.md`, tests

### Checkpoint F
- [ ] Los 3 escenarios con Claude real. Costo y latencia por turno registrados.

## Fase 7: API y demo

### T26: Rutas, autenticación y errores ★ (M)
**Criterios de aceptación:**
- [x] Cada código de error del spec tiene su test; doble aprobación simultánea: una ejecución y un 409.
**Verificación:** `uv run pytest tests/api -q` · **Dependencias:** T25 · **Archivos:** `api/{main,schemas,errors}.py`, `pyproject.toml` (`fastapi`, `uvicorn`), `tests/api/`

### T27: Escenarios por HTTP y `openapi.json` versionado ★ (S)
**Criterios de aceptación:**
- [x] Los 3 escenarios por HTTP en `dry_run`; `docs/openapi.json` igual al generado.
**Verificación:** `uv run pytest tests/api -q` · **Dependencias:** T26 · **Archivos:** `docs/openapi.json`, `tests/api/test_scenarios.py`

### T28: Orden real en paper trading ★ (S) · requiere claves y mercado abierto
**Criterios de aceptación:**
- [ ] C002 compra 5 MSFT por la API con aprobación; estado `filled`; visible en el panel de Alpaca. Cierra T3.
**Dependencias:** T27 · **Archivos:** `docs/specs/SPEC-market-mcp.md`, fixtures

### T29: Página mínima ○ (S)
**Criterios de aceptación:**
- [x] Conversar, ver citas y confirmar o rechazar una orden con cuenta regresiva; todo el contenido se inserta como texto.
**Dependencias:** T27 · **Archivos:** `api/static/`, `knowledge/catalog.py` (incluye la administración de clientes y empresas)

### Checkpoint G: fin de la ola 2
- [ ] Success criteria de los 3 specs marcados → spec del evaluador.

---
## Ola 3: evaluador
### T30: Agente evaluador ★ (M)
- [x] Set `e2e_v1` de 29 casos, con los tres escenarios del reto.
- [x] Cinco métricas y puerta de seguridad; exporta JSON y CSV.
- [x] Corrida completa con Claude y juez Gemini.
**Verificación:** `uv run pytest tests/unit/test_evaluator.py -q` · `uv run python -m evaluator` · **Spec:** `docs/specs/SPEC-evaluator.md`

### T31: Búsqueda con la consulta en los dos idiomas ○ (S)
- [ ] Experimento en dev: etapa densa con `consulta` y `consulta_en`, τ recalibrado y comparación pareada contra EXP-007. Adoptar solo si mejora sin subir las respuestas indebidas.
**Dependencias:** T30 · **Archivos:** `rag/retrieval/pipeline.py`, `rag/experiments/`
