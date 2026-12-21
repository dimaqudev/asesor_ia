# SPEC: company-db

| | |
|---|---|
| Módulo | `company-db` · depende de `knowledge-index` · ola 1 |
| Convenciones | [CONVENTIONS.md](CONVENTIONS.md) |
| Estado | Borrador, requiere aprobación |
| Diseño de origen | [asesoria-d1-base-empresas.md §4.1, §5, §6](../ideas/asesoria-d1-base-empresas.md) |

## Objective
Construir `data/knowledge.db`, un **mapa estructurado por ticker** (AAPL, MSFT, NVDA, BAP y los 5 ETFs), para que el agente responda **números y listas** con datos exactos y citables, en lugar de depender de que el RAG acierte con una tabla. En EXP-002, `fact_10q` tiene Hit@8 = 0.33.

**Usuarios:** `advisor-agent` (tools `ficha_empresa`, `fundamentales`, `comparar_empresas`, `riesgos_empresa`, `datos_etf`), `policy-engine` (`risk_level`) y `evaluator` (verdad de las preguntas numéricas).

**Éxito:** las preguntas numéricas del set e2e se responden con la cifra exacta y su cita `[F#]`, y la BD pasa sus pruebas de calidad de datos.

## Fuentes
| Tabla | Fuente | Notas |
|---|---|---|
| `companies` | `config/corpus.yaml` + **`config/assets.yaml`** (curado: sector, `asset_type`, `risk_level` 1–5 con `risk_basis` que cita Perfiles §5, `currency`, `fiscal_year_end`, flags de ETF) | BAP: financiero/banca Perú, nivel 4, `currency: PEN` en fundamentales, cotiza en NYSE en USD |
| `documents`, `sections` | `data/parsed/*.json` + `rag.ingestion.sections.classify()` | una sola definición de `section_kind` |
| `financial_facts` | SEC `companyfacts` (`https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json`), guardado en `data/raw/xbrl/` con sha256 | AAPL, MSFT y NVDA: `us-gaap`, USD. **BAP: `ifrs-full`, PEN, hasta FY2024** (verificado: el 20-F FY2025 no aporta hechos financieros a `companyfacts`) |
| BAP FY2025 | **No se cura a mano por ahora** (decisión del 2026-12-18). La BD tiene BAP hasta FY2024. `ficha` y `fundamentales` devuelven `stale: true` con la nota "cifras FY2025 no disponibles en la base estructurada; ver el 20-F FY2025", y el agente busca esas cifras con `buscar_conocimiento(ticker="BAP")` | se reconsidera si el evaluador muestra fallos en preguntas FY2025 de BAP |
| `risk_factors` | `sections` con `kind=risk_factor`, en todos los 10-K, 10-Q y el 20-F. Diff entre 10-K consecutivos por título normalizado (similitud ≥ 0.9) → `new / kept / removed` | BAP tiene un solo 20-F → `status = n/a` |
| `etf_facts` | **`config/etf_facts.yaml`** curado (5 ETFs × ~7 campos: expense ratio, duración efectiva, SEC yield 30d, activos netos, n.º de holdings, benchmark, inicio), cada valor con `quote` literal | el regex del catálogo captura filas de tabla ruidosas; por eso se curan a mano |

**Mapa de métricas** (`config/xbrl_metrics.yaml`): para cada métrica (`revenue`, `net_income`, `eps_diluted`, `eps_basic`, `gross_profit`, `operating_income`, `total_assets`, `total_equity`, `cash`, `operating_cash_flow`, `dividends_per_share`, `buyback_amount`) define una lista de conceptos alternativos por taxonomía. Se elige el primero con datos en el periodo.

**Normalización:**
- Duración por días entre `start` y `end`: ≈ 90 → `Q`, ≈ 365 → `FY`, otros → `YTD`; sin `start` → `instant`.
- Duplicados: gana el último `filed`.
- **Q4 derivado** = FY − 9M YTD, marcado `derived=1`.
- Se guarda `currency`. **No hay conversión de moneda**: las respuestas dicen "PEN".

## Esquema
El de [asesoria-d1-base-empresas.md §4.1](../ideas/asesoria-d1-base-empresas.md), con estos cambios:
- `financial_facts` gana `currency`, `derived` y `source` (hoy siempre `xbrl`; la columna queda para una curación futura).
- Las respuestas de `ficha` y `fundamentales` ganan `stale: bool` + `stale_note` cuando el último periodo en la BD es anterior al último filing del corpus.
- `companies` gana `currency`.
- Hay una tabla `meta(build_hash, built_at, sources_json)`.

Vistas: `v_fundamentals_fy` y `v_fundamentals_q` (pivote + YoY + márgenes) y `v_company_latest_docs`.

## Interface
```python
# knowledge/repo.py  (solo lectura, consultas parametrizadas, salidas Pydantic)
company(ticker) -> Company
ficha(ticker) -> Ficha                     # identidad, nivel de riesgo, últimos docs, KPIs FY y Q con YoY,
                                           # top 5 riesgos (marca new), datos de ETF si aplica
fundamentales(ticker, metricas, periodo: "anual"|"trimestral", n=4) -> FactTable   # filas con cita [F#]
comparar(tickers, metricas, periodo) -> Comparison                                  # + aviso de calendarios/monedas
riesgos(ticker, solo_nuevos=False) -> list[RiskFactor]                              # con section_id para el RAG
etf(ticker) -> EtfFacts
# Errores tipados: UnknownTicker, NoData(metric, period), InvalidMetric
```
Cita `[F#]` = `{source, form, fiscal_year, fiscal_period, accession, concept | quote, currency}`.

**Build:** `uv run python -m knowledge.build`. Es idempotente por hash de sus entradas (parsed manifest, JSON XBRL y YAMLs curados) y atómico (escribe en un temporal y renombra). Las descargas XBRL usan `SEC_USER_AGENT` y una pausa de 0.2 s entre llamadas.

## Requirements
| ID | Requisito |
|---|---|
| CD-1 | Sin LLM en la construcción. Todo valor sale de XBRL, o de `etf_facts.yaml` con `quote` verificable |
| CD-2 | Toda fila de `financial_facts` tiene `accession` |
| CD-6 | Si el último periodo estructurado es anterior al último filing del corpus (BAP: FY2024 frente al 20-F FY2025), la respuesta lo marca `stale` y no presenta la cifra vieja como "la última" |
| CD-3 | `comparar` avisa si los tickers tienen distinto `fiscal_year_end` o distinta `currency` |
| CD-4 | El repo nunca construye SQL con texto del usuario: solo parámetros, y métricas validadas contra el mapa |
| CD-5 | Reconstruir no toca `ops.db` |

## Testing (calidad de datos, sobre la BD construida)
| Test | Pasa si |
|---|---|
| Cobertura: AAPL, MSFT y NVDA tienen `revenue`, `net_income`, `eps_diluted`, `operating_income`, `total_assets` y `cash` para los 2 últimos FY y los 2 últimos Q | 100% |
| BAP: FY2024 desde XBRL para las 5 métricas clave (en PEN) y `fundamentales("BAP", …)` con `stale=true` | 100% |
| **Cruce entre fuentes:** `revenue` y `net_income` del último FY de AAPL, MSFT y NVDA (en millones, con separador de miles) aparecen literalmente en el texto parseado de su 10-K | 6/6 |
| Cada `quote` de ETF aparece literalmente en el texto parseado y contiene el número | 100% |
| Conteo de `risk_factors` del 10-K vigente = catálogo (AAPL 28, NVDA 27, MSFT 8); new + kept = conteo actual | igualdad |
| Integridad referencial (FK) y PKs sin duplicados | 0 violaciones |
| Repo: ticker desconocido → `UnknownTicker`; métrica inválida → `InvalidMetric`; `comparar(MSFT, AAPL)` incluye el aviso de calendario | verde |
| Latencia del repo p95 | < 20 ms |
| *(Opcional, humano)* `tests/fixtures/human_verified.yaml`: 5 cifras verificadas a mano en los PDF = valor en la BD | 5/5 |

## Boundaries
- **Siempre:** cita en cada fila; moneda explícita; build atómico.
- **Preguntar primero:** agregar métricas o tickers; cambiar el esquema después de aprobado.
- **Nunca:** extraer números con un LLM; convertir monedas sin fuente de tipo de cambio; text-to-SQL.

## Success criteria
- [x] `knowledge.build` genera `data/knowledge.db` en < 30 s desde JSON en caché.
- [x] Todas las pruebas de calidad de datos en verde.
- [x] `ficha("AAPL")`, `fundamentales("BAP", ["revenue"], "anual", 2)` y `riesgos("NVDA", solo_nuevos=True)` devuelven datos con cita.

## Implementado / desviaciones (T14–T16, 2026-12-18)
- **BPA trimestral (cambia "Q4 = FY − 9M"):** el BPA no se resta, porque cada periodo divide entre sus propias acciones promedio. El Q4 se **estima** como utilidad neta derivada / acciones promedio implícitas y se marca `estimated=1` (más una nota en la respuesta). Contraste con los Q4 que las empresas sí reportaban: 26 casos comparables, 21 exactos, 25 a ≤ USD 0.01, máximo 0.04. En la cobertura núcleo, 2 de 72 celdas son estimadas: `eps_diluted` Q4 FY2026 de AAPL y de MSFT.
- **Trimestres que se dejan vacíos** en vez de derivarse: métricas por acción a través de un split, montos reexpresados solo en uno de los dos acumulados, y resultados negativos en métricas que no pueden serlo. El YoY por acción tampoco cruza un split.
- Se derivan también Q2 y Q3 (6M − Q1, 9M − 6M) cuando el filing solo trae acumulados (flujo de caja, recompras).
- **Columnas extra:** `financial_facts.{derived_from, estimated, basis_shares}`, `risk_factors.{matched_risk_id, closest_title, similarity}`, `companies.{asset_class, exchange, listing_currency, xbrl_taxonomy}`. La PK de `financial_facts` incluye `fiscal_period`.
- **Riesgos `new`:** el diff es por título (≥ 0.9), así que un riesgo reformulado sale como `new` + `removed`. En AAPL salen 10 `new` y casi todos son reformulaciones; por eso se guardan `closest_title` y `similarity`. `riesgos(..., solo_nuevos=True)` lanza `NoData` si no hay informe anterior (BAP), porque una lista vacía se leería como "no hay riesgos nuevos".
- **`revenue` de BAP** (`ifrs-full:Revenue`) es el total consolidado de su nota de segmentos: ingresos brutos por intereses y similares más otros ingresos. No equivale a las ventas de las demás empresas.
- **ETF:** `config/etf_facts.yaml` está vacío a propósito; `etf()` devuelve `available=false` con la indicación de usar `buscar_conocimiento`. El build ya valida las citas literales de lo que se agregue.
- Errores tipados extra: `DatabaseMissing` e `InvalidArgument`.
- Sin hacer: `tests/fixtures/human_verified.yaml` (opcional, requiere una persona).

## Open questions
- Resuelto (2026-12-18): las cifras FY2025 de BAP no se curan por ahora; se responden vía RAG del 20-F, con `stale` en la BD.
- Por confirmar: los datos de ETF (`etf_facts.yaml`) también son curados a mano (unos 35 valores con cita literal). Siguen en el spec aprobado. Si "aún no curar a mano" también aplica a ellos, `datos_etf` pasa a responder vía RAG de los fact sheets.
