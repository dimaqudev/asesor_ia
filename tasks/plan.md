# Implementation Plan: AsesorIA, ola 1

## Overview
Construir los cimientos que necesita el agente (ola 2):
- `market-mcp`: Alpaca en paper trading, primero porque es el riesgo externo.
- `ops-store`: estado operativo.
- `knowledge-index`: corpus v2 + embeddings de OpenAI + verificación.
- `retrieval`: filtros, abstención y degradación + experimentos.
- `company-db`: mapa estructurado por empresa.

Specs: [CAPABILITY-MAP](../docs/specs/CAPABILITY-MAP.md), [CONVENTIONS](../docs/specs/CONVENTIONS.md) y los `SPEC-<módulo>.md` de la ola 1. Tareas detalladas: [todo.md](todo.md).

## Architecture decisions (de los specs aprobados)
- **Riesgo primero:** el spike de Alpaca (T3) va antes que cualquier cosa del RAG. Si MAF y Alpaca no funcionan en Windows, hay que saberlo el día 1.
- **El sistema queda funcionando después de cada tarea.** Ejemplo: quitar MLflow (T1) incluye editar `evaluation/run.py` y verificar que EXP-002 reproduce MRR 0.510.
- **Descarga incremental (T8):** volver a correr `ingestion.download` hoy bajaría **nuevas versiones de las fact sheets de iShares**, que se actualizan mensualmente. Eso movería el texto parseado y rompería la evidencia del golden de ETF. Por eso la descarga respeta el lock (`data/raw/manifest.json`) y solo baja lo nuevo (BAP).
- **Corpus v2 = nueva línea base (EXP-007)** antes de comparar embeddings (EXP-008): un cambio por experimento.
- **Paralelismo posible:** después de T8, la fase de `retrieval` (T10–T12) y la de `company-db` (T13–T15) son independientes.

## Task list (índice; detalle en todo.md)
★ = núcleo · ○ = recortable si vamos tarde (línea de corte abajo)

### Fase 0: cimientos
- [ ] ★ T0 Primer commit (rama `main`)
- [ ] ★ T1 Settings, dependencias, tooling de tests y salida de MLflow

### Fase 1: riesgo externo + estado operativo
- [ ] ★ T2 `market-mcp`: fábrica `MCPStdioTool` + unit tests
- [ ] ★ T3 Spike de Alpaca: orden aprobada en paper trading + test online de la allowlist
- [ ] ★ T4 `ops-store`: esquema + máquina de estados de órdenes
- [ ] ★ T5 `ops-store`: repos restantes + clientes simulados + `init --seed`
- [ ] **Checkpoint A**

### Fase 2: índice semántico
- [ ] ★ T6 Offsets exactos + clasificación de secciones en los chunks
- [ ] ★ T7 `OpenAIEmbedder` + caché
- [ ] ★ T8 Corpus v2: descarga incremental + 20-F de BAP parseado y clasificado
- [ ] ★ T9 Build atómico con costo + `verify` + índice v2 con OpenAI
- [ ] **Checkpoint B**

### Fase 3: búsqueda
- [ ] ★ T10 Mover `evaluation/` → `evaluation/retrieval/` + catálogo con `classify` + golden v2 (BAP)
- [ ] ★ T11 Filtros explícitos + `query_en` + `to_fragments`
- [ ] ★ T12 Abstención con τ por índice + degradación a BM25 + caché de consultas
- [ ] ★/○ T13 Experimentos: ★ EXP-007 y 008 · ○ EXP-009, 010 y 011 → `runtime.yaml`
- [ ] **Checkpoint C**

### Fase 4: base por empresa
- [ ] ★ T14 `knowledge.db`: esquema + companies, documents, sections, risk_factors (○ diff entre años)
- [ ] ★ T15 XBRL: descarga + mapa de métricas + normalización + `stale`
- [ ] ★ T16 `repo.py` + `etf_facts` (curado, pendiente de confirmar) + pruebas de calidad de datos
- [ ] **Checkpoint D: fin de la ola 1** → specs de la ola 2

## Ejecución en paralelo (subagentes en worktrees), aprobada el 2026-12-18

**Carriles:**
```
T0 → T1 ──┬── A mercado:    T2 → T3 (T3 espera claves de Alpaca y OpenAI + horario de mercado)
          ├── B operación:  T4 → T5
          ├── C embeddings: T7 (tests online esperan OPENAI_API_KEY)
          └── D índice:     T6 → T8 ──┬─► T9 (necesita C) → T11 → T12 → T13   (búsqueda)
                                      ├─► T10 ────────────┘
                                      └─► E empresas: T14 → T15 → T16
```
- **Secuencial:** T0 y T1 (archivos compartidos). Luego, **como máximo 3 subagentes a la vez**, cada uno en su worktree y su rama `feat/<módulo>`.
- **Ronda 1 (después de T1):** subagentes B, C y D (T6 + T8). Yo hago T2 (sin claves) y coordino la integración.
- **Ronda 2 (después de integrar D):** subagentes E (T14 → T16) y búsqueda (T9 → T13; T9 necesita C integrado).

**Dueño único por archivo:**
| Carril | Es dueño de |
|---|---|
| A | `advisor/mcp_alpaca.py`, `scripts/spike_alpaca.py`, `tests/**/test_*alpaca*` |
| B | `knowledge/ops.py`, `knowledge/schema_ops.sql`, `data/clients/`, `tests/unit/test_ops_*` |
| C | `common/embeddings.py`, `common/emb_cache.py`, `tests/**/test_embeddings*` |
| D | `ingestion/{sections,chunking,pipeline,download,parse,verify}.py`, `config/corpus.yaml`, `tests/unit/test_{sections,chunking,pipeline}*` |
| E | `knowledge/{build,xbrl,repo}.py`, `knowledge/schema_knowledge.sql`, `config/{assets,xbrl_metrics,etf_facts}.yaml`, `tests/unit/test_{knowledge,repo}*` |
| Búsqueda | `retrieval/`, `evaluation/retrieval/`, `eval/golden/`, `experiments/` |
| **Compartidos (solo T1 o integración)** | `pyproject.toml`, `uv.lock`, `common/settings.py`, `common/paths.py`, `config/runtime.yaml`, `experiments/LEADERBOARD.md` |

**Las tres trampas del repo y cómo se resuelven:**
1. **Datos fuera de git:** `common/paths.py` acepta `ASESORIA_CORPUS_DIR` (raw + parsed, compartido; **solo el carril D escribe**) y `ASESORIA_ARTIFACTS_DIR` (uno por worktree).
2. **Lock de Qdrant embebido:** cada worktree usa su propio `ASESORIA_ARTIFACTS_DIR`.
3. **`.env` fuera de git:** `Settings` acepta `ASESORIA_ENV_FILE` apuntando al `.env` del repo principal.

**Integración:**
- Cada carril termina con ruff + `pytest -m "not online"` en verde en su worktree.
- Rebase sobre `main` y merge en orden de dependencias: B, C → D → E, búsqueda.
- Después de cada merge, los tests se corren otra vez en `main`.

## Estimación y línea de corte
| Fase | Horas |
|---|---|
| 0 | 1.25 |
| 1 | 4 |
| 2 | 4.5 |
| 3 | 4.5 |
| 4 | 4.5 |
| **Total ola 1** | **~19 h** |

**Esto no cabe completo con la ola 2 (~8 h) y la ola 3 (~7 h) en menos de 3 días.** Recortes en orden, si a mitad del día 2 vamos tarde:
1. ○ EXP-009, 010 y 011 (queda el modelo de EXP-008 sin más tuning): −1 h
2. ○ Autobúsqueda en `verify` (quedan los chequeos de integridad): −0.5 h
3. ○ Diff de risk factors entre años: −0.75 h
4. ○ `etf_facts` curado (`datos_etf` responde vía RAG): −1 h
5. ○ Golden v2 reducido a 2 casos de BAP: −0.5 h

Con los recortes 1 a 4, la ola 1 baja a unas 15.5 h.

## Dependencias humanas (bloquean tareas concretas)
| Necesito | Para | Cuándo |
|---|---|---|
| `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` (cuenta paper gratuita) | T3 | día 1 temprano |
| `OPENAI_API_KEY` y el modelo de chat (`OPENAI_CHAT_MODEL`) | T3 (agente mínimo), T7 | día 1 |
| `SEC_USER_AGENT` con un email real tuyo | T8, T15 | día 1 |
| `ANTHROPIC_API_KEY` | ola 3 (juez) | día 3 |
| Horario de mercado de EE. UU. (8:30–15:00 hora de Lima, día hábil) | T3 (orden `filled`) | — |

## Risks and mitigations
| Riesgo | Impacto | Mitigación |
|---|---|---|
| `MCPStdioTool` no acepta `allowed_tools` o `env` en la versión instalada | Alto | T3 lo verifica primero. Alternativa: filtrar las funciones del tool antes de pasarlas al agente; heredar el entorno del proceso |
| `uvx alpaca-mcp-server` falla en Windows | Alto | Probar en PowerShell y Git Bash; alternativa: `uv tool install` y ruta absoluta |
| Volver a descargar cambia las fact sheets y rompe el golden | Alto | Descarga incremental que respeta el lock (T8) |
| Embeddings de OpenAI inferiores al local | Medio | Regla de no inferioridad; el local queda como respaldo seleccionable |
| Estructura del 20-F rompe la clasificación de riesgos | Medio | Regla específica para el 20-F + conteo revisado a mano y fijado en el test (T8) |
| Conceptos XBRL distintos por empresa | Medio | Mapa con alternativas + test de cobertura por empresa y periodo (T15) |
| Tiempo | Alto | Línea de corte explícita; checkpoints con revisión |

## Open questions
- ¿"Aún no curar a mano" aplica también a los datos de ETF (`etf_facts.yaml`, ~35 valores con cita)? Si es que sí, T16 se reduce y `datos_etf` responde vía RAG.
- ¿El primer commit va en una rama `main` (la que figura como principal) en lugar de `master`?

---

# Ola 2: reglas de idoneidad, agente y API
Specs aprobados el 2026-12-19: [policy-engine](../docs/specs/SPEC-policy-engine.md), [advisor-agent](../docs/specs/SPEC-advisor-agent.md) y [api](../docs/specs/SPEC-api.md). De la ola 1 quedan abiertos T3 (claves de Alpaca) y la parte de T9 que espera una clave de OpenAI; no bloquean esta ola.

## Decisiones de orden
- **Cadena, no carriles:** `policy-engine` → `advisor-agent` → `api` dependen uno del otro. Se hace en secuencia, sin subagentes.
- **Alpaca falso desde el principio (T21):** todo se prueba sin claves ni mercado abierto. Al tener las claves solo se confirma el contrato (T3, T28).
- **Las órdenes antes que la conversación (T24 antes de T25):** es la parte con más riesgo, y se prueba sin LLM.

```
T17 ─► T18 ─► T19 ─┐
T20 ───────────────┼─► T23 ─► T24 ─► T25 ─► T26 ─► T27 ─► T28 (claves de Alpaca y mercado abierto)
T21 ─► T22 ────────┘                                  └─► ○ T29 página mínima
```

| Fase | Tareas |
|---|---|
| 5. Idoneidad | T17 a T19 → Checkpoint E |
| 6. Agente | T20 a T25 → Checkpoint F |
| 7. API y demo | T26 a T28, ○ T29 → Checkpoint G |

## Riesgos de la ola 2
| Riesgo | Mitigación |
|---|---|
| El formato real de Alpaca difiere del simulado | Un solo módulo lo interpreta (`MarketGateway`). T3 guarda respuestas reales como fixtures |
| Las claves no llegan antes del lunes 21, 15:00 (Lima) | El video muestra el flujo en `dry_run`, y se dice que es simulado |
| El conector de Anthropic es pre-release | Versión fija en `uv.lock`; se prueba con Claude real en T25, no al final |
| Tiempo | Se recortan, en orden: T29, `GET /v1/companies` y `POST /v1/search` |
