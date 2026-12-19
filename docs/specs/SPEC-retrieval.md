# SPEC: retrieval

| | |
|---|---|
| Módulo | `retrieval` · depende de `knowledge-index` · ola 1 |
| Convenciones | [CONVENTIONS.md](CONVENTIONS.md) |
| Estado | Borrador, requiere aprobación |
| Código existente | `retrieval/` (index, stages, query_filters, pipeline), `evaluation/` (golden, metrics, run, catalog) |

## Objective
Darle al agente una búsqueda documental **con citas, abstención calibrada y degradación segura**, y decidir con métricas qué configuración se usa (embeddings por API frente a local, filtros, rerank). Es la base de la tool `buscar_conocimiento`, de la métrica M1 y del guardrail "no tengo información suficiente".

## Interface
```python
# retrieval/pipeline.py
Retriever(index_id, cfg).search(query: str, query_en: str | None = None,
                                filters: Filters | None = None) -> RetrievalResult
Filters = {ticker?: str, doc_type?: str, section_kind?: str, latest?: bool}
RetrievalResult: hits, confidence, abstain: bool, degraded: bool, trace

# retrieval/fragments.py
to_fragments(result) -> list[Fragment]   # [{cite: "S1", chunk_id, doc_id, title, section, page,
                                         #   period_end, url, text}]

# config/runtime.yaml (lo escribe la evaluación cuando se adopta una config)
retrieval: {index_id: ..., cfg: {...}, tau: 0.xx, tau_source: "EXP-0xx dev best_threshold"}
```

## Cambios
1. **Filtros explícitos** (los pasa el agente) además del filtro por reglas existente. El explícito tiene precedencia.
   - `ticker`: excluye docs de **otros** tickers y conserva políticas y guías (misma semántica de exclusión que `query_filters`).
   - `section_kind`: estricto.
   - `latest=True`: solo el último filing por (ticker, doc_type).
2. **`query_en`:** el agente manda la consulta también en inglés. Por defecto, la etapa densa usa `query` y BM25 usa `query_en`. La alternativa (densa con `query_en`) se decide con EXP-011.
3. **Abstención:** `abstain = confidence < tau`, con τ por `index_id` leído de `runtime.yaml`. **τ se recalibra siempre** que cambian el índice o el modelo de embeddings: la escala de coseno difiere entre modelos y τ = 0.513 solo vale para embeddinggemma.
4. **Degradación:** si la etapa densa falla (API de embeddings caída), se activa BM25 de forma perezosa sobre `query_en or query`. Se marca `degraded=True` y se registra el error. Con `degraded=True` **no** se abstiene por τ (BM25 no está calibrado) y el fragmento lleva un aviso para el agente.
5. **Caché LRU** de embeddings de consulta (1,024 entradas).
6. **Limpieza:**
   - Se borra `IndexView.vectors`, que no se usa.
   - `evaluation/*.py` se mueve a `evaluation/retrieval/`.
   - Se quitan MLflow (`_log_mlflow`, la dependencia, `mlflow.db`, `mlruns/`) y `MLFLOW_DISABLE_AGENT_HINT`.
   - Se borra el índice de EXP-001 en disco cuando EXP-007 esté hecho.

## Golden y experimentos
- **`retrieval_v2.yaml`** = v1 + 4 a 6 casos de BAP (riesgos y un hecho), escritos sobre el catálogo con la evidencia por sección o cita literal (nunca por LLM). Mismo esquema y split por grupo. v1 queda congelado.
- **Regla de comparación:** solo dentro del mismo corpus y el mismo golden. Al cambiar de corpus se crea una línea base nueva.

| Exp | Un solo cambio frente a su padre | Padre | Hipótesis / qué decide |
|---|---|---|---|
| EXP-007 | corpus v2 (+ BAP), mismo modelo local que EXP-002, golden v2 | EXP-002 | Línea base del corpus v2. Mide si el 20-F agrega distractores |
| EXP-008 | `openai:text-embedding-3-small` | EXP-007 | **Decide el modelo productivo** (regla de abajo) |
| EXP-009 | `openai:text-embedding-3-large@1024` | EXP-008 | ¿Paga la diferencia de costo? |
| EXP-010 | `metadata_filter: true` | el mejor de 008/009 | "Último reporte" (10-K 2025 frente a 2026) |
| EXP-011 | densa con `query_en` | el mejor anterior | Puente de idioma (88% de las preguntas en español frente a docs en inglés) |
| EXP-012 *(si sobra tiempo)* | rerank multilingüe (fastembed; verificar disponibilidad) | el mejor anterior | Brecha entre Hit@1 0.35 y candidate recall 0.83 |

**Regla de adopción:**
- **EXP-008 (modelo por API):** se adopta si es **no inferior** a EXP-007, es decir, si el límite inferior del IC95 de ΔMRR@8 es > −0.05. Si no lo es, se informa y decides tú.
- **Resto de los experimentos:** se adoptan si el límite inferior del IC95 de ΔMRR@8 es > 0, o si Δ ≥ 0 con mejor costo o latencia.
- **Siempre:** ningún estrato puede perder más de 1 caso neto (lista `broken`) y el p95 de búsqueda debe quedar por debajo de 500 ms.
- **Al final:** se recalibra τ en dev con la config final. El split **test** se corre **una sola vez**, al final, para el README.

## Requirements
| ID | Requisito |
|---|---|
| RT-1 | `to_fragments` numera las citas `S1..Sn` en orden de rango y cada fragmento trae título, sección, periodo y URL |
| RT-2 | `abstain` se calcula con el τ del `index_id` activo. Si falta τ para ese índice, la carga del `Retriever` falla (no hay τ por defecto silencioso) |
| RT-3 | Ningún fallo de etapa (densa, BM25, rerank) tumba `search`. Siempre devuelve un resultado y su `trace.errors` |
| RT-4 | Los filtros explícitos nunca **incluyen** documentos que el ticker excluiría (solo excluyen) |
| RT-5 | `evaluation.retrieval.run` escribe `metrics.json`, `per_query.csv`, `retrievals.jsonl` y `comparison.json`, y regenera `LEADERBOARD.md`, sin MLflow |

## Testing
| Test | Nivel | Pasa si |
|---|---|---|
| Filtros: `ticker=AAPL` conserva políticas y quita MSFT; `section_kind=risk_factor` es estricto; `latest` elige el 10-K 2026 | unit (índice de juguete) | verde |
| Abstención: confianza < τ → `abstain`; τ ausente → error al cargar | unit | verde |
| Degradación: la etapa densa lanza error → hay resultados BM25, `degraded=True`, sin abstención por τ | unit | verde |
| `to_fragments`: numeración, campos completos, orden | unit | verde |
| Tras mover `evaluation/`, EXP-002 reproduce sus métricas (MRR 0.510) | integración | Δ = 0 |
| EXP-007 a 011 corridos y la columna Decision llena | evaluación | regla de adopción aplicada |
| Latencia p50/p95 de `search` con la config adoptada | evaluación | p95 < 500 ms |

## Boundaries
- **Siempre:** un cambio por experimento; registrar la decisión y su motivo en `LEADERBOARD.md` y en `NOTES.md` del experimento.
- **Preguntar primero:** mirar test antes del final; tocar la evidencia de v1.
- **Nunca:** τ por defecto silencioso; comparar experimentos con corpus o golden distintos.

## Success criteria
- [ ] Configuración adoptada escrita en `config/runtime.yaml`, con τ recalibrado.
- [ ] Dev con la config adoptada: Hit@8 ≥ 0.76, MRR@8 ≥ 0.51 y AUROC de no-respuesta ≥ 0.90 (no inferior a EXP-002). Si no se alcanza, se documenta el porqué.
- [ ] Unit tests en verde y MLflow fuera del repo y de las dependencias.

## Open questions
- Ninguna bloqueante.

## Implementado / desviaciones (T10 a T12 y T13 parcial, 2026-12-18)
- **Reproducción:** EXP-002 con golden v1 da MRR@8 = 0.510 desde `evaluation.retrieval`, sin diferencias por pregunta salvo la latencia.
- **Golden v2:** los 6 casos de BAP están en `status: proposed`. Además, **u07 (agencias del BCP) parece respondible con el corpus v2**; la etiqueta no se cambió y requiere tu decisión.
- **Filtros:** `doc_type` es estricto (el spec no lo definía). Si el agente pasa algún filtro explícito, las reglas no se aplican. Un filtro que excluye todo devuelve 0 resultados. La regla "anual" conserva el 20-F.
- **τ:** `Retriever` falla al cargar si falta τ o si se calibró con otra fuente de confianza (`dense`, `rerank_model`). `tau=None` desactiva la abstención de forma explícita y solo lo usan la evaluación y `verify`.
- **`degraded`:** también se marca si falla el rerank, porque la confianza cambia de escala.
- **Evaluación:** `--golden` corre otro golden y guarda en `results/<split>@<golden>/`. Solo se compara con el padre si el golden es el mismo. Un error de etapa aborta la corrida.
- **EXP-007 (provisional):** con golden v1, ΔMRR@8 = -0.002 [-0.005, 0.000] frente a EXP-002, sin casos rotos. **El AUROC de no-respuesta baja de 0.927 a 0.736** por u05 y u07 (detalle en sus NOTES). Con golden v2 no se cumplen los success criteria (Hit@8 0.731, MRR@8 0.494, AUROC 0.757).
- **Pendiente de T13:** EXP-008, la adopción final y la corrida de test.
