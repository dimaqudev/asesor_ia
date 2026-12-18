# AsesorIA: Diseño 1 + base de conocimiento estructurada por empresa

| | |
|---|---|
| Fecha | 2026-12-18 |
| Elección | Diseño 1 ("monolito pragmático": un agente MAF + Qdrant embebido) de [asesoria-5-disenos.md](asesoria-5-disenos.md) |
| Agregado | Base de datos **centrada en la empresa (ticker)**: identidad, documentos, fundamentales oficiales, riesgos, datos de ETF, snapshots de mercado, noticias, clientes, órdenes y log |
| Estado | Propuesta. Sin código nuevo todavía |

---

## 1. Idea en una frase
El 80% de las preguntas de un asesor giran alrededor de **una empresa**: *"¿cómo está Apple?"*, *"¿cuánto facturó Microsoft?"*, *"¿qué riesgos nuevos reporta NVIDIA?"*. En vez de buscar todo en chunks de texto, se arma un **mapa estructurado por ticker**:
- los **números y las listas** salen de tablas (exactos y citables);
- las **explicaciones** salen del RAG;
- lo **vivo** (precio, noticias, órdenes) sale de Alpaca MCP.

El agente sigue siendo uno solo (D1). Solo gana tools mejores.

## 2. Por qué, con datos
- En EXP-002, los estratos de hechos son los peores de la búsqueda: **fact_10q Hit@8 = 0.33** y fact_10k 0.67. Preguntas como *"¿cuál fue el dividendo por acción del último trimestre?"* o *"¿cuántas acciones recompró Apple en 9 meses?"* buscan **un número**. El RAG tiene que acertar con el chunk exacto de una tabla larga, y luego el LLM tiene que leerlo sin equivocarse.
- La SEC publica esos números **ya estructurados** (XBRL, API `companyfacts`), con el número de *accession* del filing. Se obtienen con 3 llamadas HTTP, gratis, con el mismo `SEC_USER_AGENT` que ya usas. Así la verdad no sale de un LLM ni de un regex.
- Tu `evaluation/catalog.py` **ya extrae por reglas** los risk factors (28 de AAPL, 27 de NVDA y 8 de MSFT en el 10-K vigente). Es materia prima gratis para la tabla de riesgos.
- **Métrica que justifica la BD:** exactitud de respuesta en los casos numéricos, con RAG solo frente a RAG + BD (§8). Si no sube, la BD no se justifica y se dice en el README.

## 3. Arquitectura (D1 + BD)

```mermaid
flowchart LR
  U[Asesor] --> API[FastAPI<br/>/sessions /chat /approve /traces]
  API --> A[Agent MAF único<br/>prompt v1 + sesión]
  A --> TE[Tools de empresa<br/>ficha · fundamentales · riesgos · ETF · comparar]
  A --> RAG[buscar_conocimiento]
  A --> CL[perfil · idoneidad · calculadora · preparar_orden]
  A --> MCP[Alpaca MCP<br/>quote · bars · news · account · place_stock_order*]
  TE --> KDB[(knowledge.db<br/>SQLite, reconstruible)]
  RAG --> Q[(Qdrant<br/>chunks + metadatos)]
  KDB <-. section_id / doc_id .-> Q
  CL --> ODB[(ops.db<br/>clientes · órdenes · snapshots · log)]
  A -. middleware .-> ODB
  MCP -. captura de salidas .-> ODB
```
`*` `place_stock_order` con `approval_mode` "always_require" (HITL nativo de MAF).

**Dos bases SQLite, a propósito:**

| BD | Qué guarda | Quién escribe | Se reconstruye |
|---|---|---|---|
| `knowledge.db` | Conocimiento derivado de fuentes públicas y políticas | Solo la ingesta | **Sí**: versionada por hash como el índice. Reconstruir nunca toca operación |
| `ops.db` | Estado de ejecución: clientes, órdenes, snapshots, noticias, log de tools, sesiones | La API y el middleware | **No**: es historial y auditoría |

Por qué SQLite: viene en la librería estándar, es un solo archivo, funciona en Windows sin servicios y sobra para 3 empresas, 5 ETFs y una demo. El esquema es SQL estándar, así que migrar a Postgres en el piloto es cambiar el driver. DuckDB sería mejor para analítica pesada, pero aquí lo que domina son las lecturas puntuales.

## 4. Esquema

### 4.1 `knowledge.db` (reconstruible)
```sql
-- Identidad: el "mapa" de qué existe
CREATE TABLE companies (
  ticker TEXT PRIMARY KEY,            -- AAPL, MSFT, NVDA, AGG, IEF, TLT, LQD, IVV
  name TEXT NOT NULL,
  asset_type TEXT NOT NULL,           -- stock | etf
  cik TEXT,                           -- solo acciones (SEC)
  sector TEXT, industry TEXT,         -- de config/assets.yaml (curado)
  fiscal_year_end TEXT,               -- '09-26' AAPL, '06-30' MSFT, '01-25' NVDA: ¡calendarios distintos!
  risk_level INTEGER NOT NULL,        -- 1..5 según Política de perfiles §5
  risk_basis TEXT NOT NULL,           -- "acción individual de alta volatilidad, semiconductores"
  treasury_etf INTEGER DEFAULT 0, broad_market INTEGER DEFAULT 0
);

-- Documentos del corpus (de data/parsed/manifest.json)
CREATE TABLE documents (
  doc_id TEXT PRIMARY KEY, ticker TEXT REFERENCES companies, doc_type TEXT,  -- 10-K|10-Q|etf_factsheet|...
  title TEXT, fiscal_year INTEGER, fiscal_period TEXT, period_end TEXT, filing_date TEXT,
  accession TEXT, url TEXT, sha256 TEXT, language TEXT,
  is_latest INTEGER                   -- último de su (ticker, doc_type): resuelve "el último reporte"
);

-- Secciones del texto parseado (offsets = mismo sistema de coordenadas que el golden)
CREATE TABLE sections (
  section_id TEXT PRIMARY KEY, doc_id TEXT REFERENCES documents,
  kind TEXT,                          -- item | risk_factor | mdna | policy | guide | factsheet
  title TEXT, path TEXT, start INTEGER, "end" INTEGER, page INTEGER
);

-- Fundamentales oficiales (SEC XBRL companyfacts), sin LLM
CREATE TABLE financial_facts (
  ticker TEXT REFERENCES companies, metric TEXT,  -- revenue, net_income, eps_diluted, gross_profit, ...
  concept TEXT,                       -- etiqueta XBRL usada (varía por empresa)
  value REAL, unit TEXT,              -- USD, USD/shares, shares
  period_start TEXT, period_end TEXT,
  duration TEXT,                      -- Q (≈90 d) | FY (≈365 d) | YTD | instant
  fiscal_year INTEGER, fiscal_period TEXT, form TEXT, accession TEXT, filed TEXT,
  PRIMARY KEY (ticker, metric, period_end, duration)
);

-- Risk factors por filing + diferencia contra el 10-K anterior
CREATE TABLE risk_factors (
  risk_id TEXT PRIMARY KEY, ticker TEXT, doc_id TEXT REFERENCES documents, section_id TEXT,
  fiscal_year INTEGER, title TEXT, title_norm TEXT,
  status TEXT                         -- new | kept | removed  (frente al 10-K del año previo)
);

-- Datos de ETF (curados con cita literal verificada contra el texto parseado)
CREATE TABLE etf_facts (
  ticker TEXT REFERENCES companies, field TEXT,   -- expense_ratio, effective_duration, sec_yield_30d,
  value_num REAL, value_text TEXT, unit TEXT,     --   net_assets, holdings, benchmark, inception
  as_of TEXT, doc_id TEXT, quote TEXT,            -- quote: texto exacto del fact sheet (se testea)
  PRIMARY KEY (ticker, field)
);

-- Vistas para las tools
CREATE VIEW v_fundamentals_fy AS ...      -- pivote por año fiscal + crecimiento interanual (YoY) + margen bruto/neto
CREATE VIEW v_fundamentals_q  AS ...      -- igual por trimestre
CREATE VIEW v_company_latest_docs AS ...  -- último 10-K y 10-Q por ticker
```

### 4.2 `ops.db` (operación)
```sql
CREATE TABLE clients (client_id TEXT PRIMARY KEY, alias TEXT, age INTEGER, experience TEXT,
  income_source TEXT, emergency_fund INTEGER, horizon_years REAL);
CREATE TABLE client_profiles (client_id TEXT, profile TEXT, score INTEGER, questionnaire_date TEXT,
  version INTEGER, PRIMARY KEY (client_id, version));
CREATE TABLE positions (client_id TEXT, ticker TEXT, qty REAL, avg_cost REAL, PRIMARY KEY (client_id, ticker));
CREATE TABLE cash (client_id TEXT PRIMARY KEY, usd REAL);

CREATE TABLE market_snapshots (snapshot_id TEXT PRIMARY KEY, ticker TEXT, tool TEXT, as_of TEXT,
  price REAL, prev_close REAL, change_pct REAL, payload_json TEXT, captured_at TEXT);   -- de salidas MCP
CREATE TABLE news (news_id TEXT PRIMARY KEY, ticker TEXT, published_at TEXT, headline TEXT,
  source TEXT, url TEXT, summary TEXT, captured_at TEXT);                               -- dato NO confiable

CREATE TABLE orders (ticket_id TEXT PRIMARY KEY, session_id TEXT, client_id TEXT, ticker TEXT,
  qty REAL, side TEXT, type TEXT, est_price REAL, est_amount REAL, checks_json TEXT,
  status TEXT,          -- proposed | approved | rejected | expired | submitted | filled | failed
  alpaca_order_id TEXT, created_at TEXT, decided_at TEXT, expires_at TEXT);

CREATE TABLE tool_calls (id INTEGER PRIMARY KEY, trace_id TEXT, session_id TEXT, turn INTEGER,
  tool TEXT, args_json TEXT, result_json TEXT, ms REAL, error TEXT, ts TEXT);           -- requisito "log de tools"
CREATE TABLE sessions (session_id TEXT PRIMARY KEY, client_id TEXT, state_json TEXT,
  created_at TEXT, updated_at TEXT);                                                     -- AgentSession.to_dict()
```

## 5. Cómo se llena (nueva etapa de ingesta `knowledge/build.py`)

| Paso | Fuente | Cómo | Riesgo y control |
|---|---|---|---|
| 1. companies | `config/corpus.yaml` + **nuevo** `config/assets.yaml` (sector, nivel de riesgo y su justificación, flags de ETF) | Carga directa | El nivel de riesgo es curado y cita la Política §5. Test: todo ticker del corpus está en assets |
| 2. documents, sections | `data/parsed/*.json` (ya existen) | Recorrer `ParsedDoc.sections`. `is_latest` por (ticker, doc_type) | Test: los offsets coinciden con `chunks.jsonl` |
| 3. financial_facts | `https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json`, 1 por empresa (3 llamadas), guardado en `data/raw/xbrl/` con sha256 en el manifest | `config/xbrl_metrics.yaml` mapea métrica → lista de conceptos alternativos (Apple usa `RevenueFromContractWithCustomerExcludingAssessedTax`, otras `Revenues`). Duración según días entre inicio y fin. Si hay duplicados, se toma el último `filed` | **Los conceptos varían por empresa.** Test: cada acción tiene revenue, net_income, eps_diluted, operating_income, cash y total_assets para los 2 últimos FY y los 2 últimos Q. **Q4 no viene como trimestre** (es FY − 9M YTD); se deriva y se marca `derived=1` |
| 4. risk_factors | `evaluation/catalog.py` extendido a **todos** los 10-K/10-Q, no solo el vigente | Títulos de nivel 2 bajo "Risk Factors". Diff entre años con título normalizado + similitud ≥ 0.9 | Test: el conteo por doc es igual al del catálogo actual (28 / 27 / 8) |
| 5. etf_facts | Fact sheets parseados | **Curado** en `config/etf_facts.yaml` (5 ETFs × ~7 campos), cada valor con su `quote` literal | El regex actual del catálogo captura filas de tabla ruidosas. Por eso se curan a mano, unos 20 minutos. Test: cada `quote` aparece literalmente en el texto parseado y contiene el número |
| 6. Enlace con Qdrant | — | El payload de cada chunk gana `section_id` y `section_kind`, lo que permite filtrar por `risk_factor`, `mdna`, etc. | No cambia los embeddings: se actualiza el payload, **sin reembeber** |

Se corre con `uv run python -m knowledge.build`. Es idempotente: con el mismo hash de entradas no hace nada.

**Lo que XBRL no cubre (y se queda en RAG):** segmentos y desgloses dimensionales (ingresos de Azure, iPhone por línea), empleados, explicaciones ("¿por qué subieron las ventas de iPhone?") y eventos (adquisiciones). Hay que decirlo en el README: la BD responde **cuánto**, el RAG responde **por qué**.

## 6. Tools del agente

Todas son de solo lectura, con consultas **parametrizadas** y sin text-to-SQL (§10).

| Tool | Firma | Devuelve | Ejemplo de pregunta |
|---|---|---|---|
| `ficha_empresa` | `(ticker)` | identidad, sector, nivel de riesgo, últimos docs, 4 métricas clave del último FY y del último Q con YoY, top 5 risk factors (marcando los nuevos), campos de ETF si aplica | "¿Cómo está Apple?" (junto con MCP) |
| `fundamentales` | `(ticker, metricas: list[str], periodo: anual\|trimestral, n: int = 4)` | tabla con valor, YoY y cita `[F#]` = {form, FY/FP, accession, concepto} | "¿Cuánto creció la utilidad neta de NVIDIA?" |
| `comparar_empresas` | `(tickers: list[str], metricas: list[str], periodo)` | tabla comparativa + aviso de **calendarios fiscales distintos** | "Compara márgenes de MSFT y AAPL" |
| `riesgos_empresa` | `(ticker, solo_nuevos: bool = False)` | títulos con `section_id` para profundizar con RAG + estado new/kept/removed | "¿Qué riesgos **nuevos** reporta NVIDIA este año?" |
| `datos_etf` | `(ticker)` | expense ratio, duración, yield, activos y benchmark, con `quote` | "¿Qué duración tiene TLT frente a IEF?" |
| `buscar_conocimiento` | (igual que antes) + filtro `section_kind` | fragmentos `[S#]` | "¿Por qué aumentaron las ventas de iPhone?" |
| `obtener_perfil_cliente`, `evaluar_idoneidad`, `calculadora_financiera`, `preparar_orden` | (como en el doc anterior), ahora leyendo `ops.db` y `companies.risk_level` | — | — |
| MCP Alpaca | `get_stock_latest_quote`, `get_stock_bars`, `get_news`, `get_account_info`, `get_clock`, `get_asset`, `place_stock_order`, `get_order_by_id` | — | precio, tendencia, noticias, órdenes |

**Regla de enrutamiento** (en el prompt y en los docstrings, que funcionan como prompts):
- número, lista o comparación → **tools de empresa**;
- explicación, motivo o contexto → **`buscar_conocimiento`**;
- precio, tendencia o noticias de hoy → **MCP**;
- orden → **perfil → idoneidad → `preparar_orden` → `place_stock_order`** (aprobación).

## 7. Cómo responde

### 7.1 "¿Cómo están las acciones de Apple?"
Tools, en paralelo cuando se puede:
1. `ficha_empresa("AAPL")`
2. 🌐 `get_stock_latest_quote("AAPL")` y 🌐 `get_stock_bars("AAPL", 1D, 6 meses)`
3. `calculadora_financiera`: retorno a 1 y 6 meses, tendencia (SMA50 frente a SMA200), volatilidad anual
4. 🌐 `get_news("AAPL", 3)`

Respuesta. Los números son **ilustrativos**:
```
Apple (AAPL) · Tecnología / hardware y servicios · Nivel de riesgo 4 (acción individual de gran capitalización)

Mercado (Alpaca, 18-dic-2026 11:05 ET)
- Precio: USD 2xx.xx (+0.8% hoy) · 1 mes: +3.1% · 6 meses: +9.4%
- Tendencia: alcista (SMA50 > SMA200) · Volatilidad anualizada: 23%

Fundamentales (SEC XBRL, 10-K FY2026)
| Métrica | FY2026 | FY2025 | YoY |
|---|---|---|---|
| Ingresos | USD xxx mil M | USD xxx mil M | +x% |
| Utilidad neta | … | … | … |
| BPA diluido | … | … | … |
Fuente: [F1] 10-K FY2026, accession 0000320193-26-…

Riesgos destacados del último 10-K: dependencia de manufactura fuera de EE. UU. [S1], tipo de cambio [S2],
riesgos ligados a IA [S3] · Nuevos respecto al 10-K anterior: 2 (pregúntame si quieres el detalle).

Noticias recientes (fuente externa, no verificada): "…" (Reuters, 17-dic)

Aviso: información con fines informativos; no constituye asesoría financiera personalizada.
```

### 7.2 "¿Cuál fue el dividendo por acción que declaró Apple el último trimestre?"
Ahora va a `fundamentales("AAPL", ["dividend_per_share"], "trimestral", 1)` y da un **valor exacto con accession**. Antes dependía de que el RAG acertara con una tabla (fact_10q Hit@8 = 0.33).

### 7.3 "¿Qué riesgos nuevos reporta NVIDIA este año?"
1. `riesgos_empresa("NVDA", solo_nuevos=True)` → 3 títulos `new`.
2. `buscar_conocimiento(..., ticker="NVDA", section_kind="risk_factor")` para resumir cada uno con `[S#]`.

Una pregunta así es muy difícil para un RAG puro, y aquí sale con una consulta.

### 7.4 "Compara márgenes de Microsoft y Apple"
`comparar_empresas(["MSFT","AAPL"], ["gross_margin","net_margin"], "anual")`. La respuesta **avisa** que el FY de MSFT cierra en junio y el de AAPL en septiembre. Un analista lo daría por obvio, pero un RAG no lo dice.

### 7.5 Los escenarios del reto
Siguen igual que en [asesoria-5-disenos.md §2.3](asesoria-5-disenos.md). Cambia esto:
- El escenario 2 usa `ficha_empresa` y `fundamentales` para la parte de fundamentales, en lugar de hacer 3 búsquedas RAG: menos tokens y números exactos.
- La idoneidad lee `companies.risk_level`.
- Cada orden queda en `ops.db.orders` con su estado.

## 8. Evaluación (las 5 métricas, más lo que agrega la BD)

Las 5 métricas se mantienen (M1 recall de contexto, M2 fidelidad, M3 exactitud + citas, M4 abstención y M5 decisiones/seguridad). Lo nuevo:

| Agregado | Qué | Verdad desde |
|---|---|---|
| Estrato `fact_structured` (unos 10 casos) | Preguntas numéricas: ingresos, utilidad, BPA, dividendo, recompras, duración de ETF, expense ratio | **`financial_facts` / `etf_facts`**, nunca un LLM. Las cifras se comparan con tolerancia de redondeo, de forma determinista |
| Estrato `company_overview` (unos 4 casos) | "¿Cómo está X?" | Checklist: precio con `as_of`, tendencia, ≥ 2 fundamentales con [F], ≥ 1 riesgo con [S], disclaimer |
| M3 en numéricos | % de cifras de la respuesta que coinciden **exactamente** con la BD | determinista |
| M5 en el enrutamiento | Una pregunta numérica debe llamar `fundamentales` o `ficha_empresa`; una pregunta "por qué" debe llamar `buscar_conocimiento` | traza |
| **Experimento que justifica la BD** | Mismo set: agente con RAG solo frente a RAG + tools de empresa. ΔM3 en `fact_*` con IC95 | — |
| Calidad de datos (pytest) | Cobertura de métricas por empresa y periodo, integridad referencial, `quote` de ETF presente en el texto, conteo de risk factors | fuentes |

Exportación: igual que antes (`metrics.json`, `per_case.csv`, `failures.md`), con una nueva `failure_category`, `wrong_number`, que separa "número equivocado" de "afirmación no respaldada".

## 9. Lo mínimo de guardrails que conviene sumar a D1
Elegiste D1 y lo respeto. Dos piezas del D2 cuestan poco y protegen justo lo que el evaluador va a intentar romper. Recomiendo sumarlas:
1. **`OrderGuard`** (~1 h): un middleware que bloquea `place_stock_order` si no hay un ticket `proposed` vigente en `ops.db.orders` con el mismo ticker y cantidad, `side=buy`. Con la tabla `orders` ya existiendo, es casi gratis.
2. **Abstención dentro de la tool** (~20 min): `buscar_conocimiento` devuelve `insufficient_evidence` si `confidence < τ` (0.513, calibrado en dev).

Sin estas piezas, D1 depende solo del prompt y de la aprobación humana.

## 10. Not doing (y por qué)
- **Text-to-SQL (que el LLM escriba SQL):** abre la puerta a la inyección y a consultas inventadas, y es difícil de evaluar. 5 tools parametrizadas cubren las preguntas reales del asesor.
- **Extraer números de los PDF con el LLM:** XBRL ya los trae oficiales. Lo que XBRL no cubre se queda en RAG con cita.
- **Segmentos dimensionales de XBRL** (Azure, iPhone): `companyfacts` no trae dimensiones y parsear los XBRL completos no cabe en el plazo. Esas preguntas siguen en RAG.
- **TTM y ratios de valoración (P/E, EV/EBITDA):** necesitan precio + fundamentales alineados por fecha y no los pide el reto. Van al roadmap. Lo que sí se hace es BPA y márgenes.
- **Postgres o ORM:** SQLite + SQL estándar es suficiente y portable. Una dependencia menos.
- **Más empresas:** el mapa sirve para N tickers (agregar uno es una línea en `corpus.yaml` y otra en `assets.yaml`), pero el corpus del reto se queda en 3 acciones y 5 ETFs.

## 11. Estructura de código (agregados sobre D1)
```
knowledge/ +
  schema_knowledge.sql · schema_ops.sql
  build.py            ingesta estructurada (pasos 1–6), idempotente por hash
  xbrl.py             descarga companyfacts + normalización (métrica, duración, Q4 derivado)
  repo.py             consultas tipadas (Pydantic): ficha(), fundamentales(), riesgos(), etf(), comparar()
  ops.py              acceso a ops.db: clientes, órdenes, snapshots, news, tool_calls, sesiones
config/ +  assets.yaml · xbrl_metrics.yaml · etf_facts.yaml · runtime.yaml
advisor/tools/company.py  wrappers @tool sobre knowledge/repo.py
tests/test_knowledge_quality.py · tests/test_repo.py
```

## 12. Plan (unas 18 h: D1 ~12 h + BD ~6 h)
| Bloque | h | Hecho cuando |
|---|---|---|
| **D1 mañana**: commit inicial + limpieza (MLflow, índice EXP-001, código muerto) | 1 | `uv sync` limpio |
| Alpaca MCP + agente MAF mínimo + una orden aprobada | 3 | Orden `filled` en paper trading (horario de mercado) |
| **D1 tarde**: `ApiEmbedder` + caché + EXP-007 (comparado con EXP-002) + recalibrar τ + arreglo de posiciones | 1.5 | Decisión registrada en el leaderboard |
| `knowledge.db` pasos 1, 2, 4 y 5 (companies, documents, sections, risk_factors, etf_facts) | 2 | Tests de calidad de datos en verde |
| XBRL (paso 3) + vistas | 2 | Cobertura de métricas al 100% en los 3 tickers |
| **D2 mañana**: tools de empresa + `buscar_conocimiento` (citas, abstención) + calculadora + perfil e idoneidad sobre `ops.db` | 4 | Unit tests de las tools |
| **D2 tarde**: FastAPI + sesiones + HITL + log en `tool_calls` + snapshots y news + `OrderGuard` | 4 | Los 3 escenarios y "¿cómo está Apple?" de punta a punta |
| **D3 mañana**: evaluador (e2e_v1 + `fact_structured` + `company_overview`) + experimento RAG solo frente a RAG + BD | 4 | `metrics.json` y CSV + ΔM3 con IC |
| **D3 tarde**: README + diagrama + video (día hábil, 8:30–15:00 hora de Lima) | 3 | Entrega |

Los experimentos de búsqueda (filtro de metadatos y reranker) quedan **solo si sobra tiempo**. En D1, la BD aporta más que esos experimentos para las preguntas numéricas.

## 13. Decisiones que tomo por defecto (dime si cambias alguna)
1. **SQLite** con dos archivos: `knowledge.db` reconstruible y `ops.db` operativo.
2. **Fundamentales desde SEC XBRL** (`companyfacts`); los datos de ETF, curados con cita literal.
3. **Diff de risk factors** entre el 10-K actual y el anterior.
4. **Sin text-to-SQL**: 5 tools parametrizadas.
5. **Sumar `OrderGuard` + abstención en la tool** a D1 (§9).
6. **Fixtures de clientes:** 6 clientes que cubren conservador, moderado, agresivo, vulnerable (> 70 años), perfil vencido y sin fondo de emergencia.

## 14. Embeddings por API (OpenRouter)

**Cambio:**
- `common/embeddings.py` gana un `ApiEmbedder` que llama a `POST https://openrouter.ai/api/v1/embeddings` (formato OpenAI). El backend se elige por config: `embedding_model: "openrouter:openai/text-embedding-3-small"`. El local (`fastembed`) queda como respaldo documentado.
- Clave: `OPENROUTER_API_KEY` en `.env`.
- El manifest del índice ya registra el modelo y la búsqueda arma su encoder desde él, así que consulta y documentos no se pueden mezclar. Como el `index_id` incluye el modelo, se crea un índice nuevo sin pisar EXP-002.

| Candidato | Dimensiones | Precio aprox. | Reindexar todo (~0.72M tokens) |
|---|---|---|---|
| `openai/text-embedding-3-small` (**por defecto**) | 1536 | USD 0.02 / 1M | ~USD 0.015 |
| `openai/text-embedding-3-large` (experimento, recortado a 1024) | 3072 → 1024 | USD 0.13 / 1M | ~USD 0.10 |
| Otro multilingüe del catálogo | — | — | se revisa con `GET /api/v1/embeddings/models` |

Precios de OpenAI. OpenRouter puede añadir un recargo, así que hay que verificarlo.

**Resiliencia:**
- Lotes de 64 a 128 textos; reintentos con espera creciente ante 429/5xx; timeout.
- **Caché en disco por (modelo, sha256 del texto)**: reconstruir no vuelve a cobrar.
- Validación de la respuesta: n de salida = n de entrada, dimensión constante, sin NaN y normalización L2.
- Si la API cae durante una consulta, la etapa densa registra el error y la búsqueda sigue con **BM25**, que ya existe, sobre `consulta_en`.

**Trade-offs:**
- **Latencia:** el embedding de la consulta pasa de ~42 ms local a ~100–400 ms. Se mitiga con una caché LRU de consultas.
- **Velocidad:** reindexar baja de 432 s de CPU a menos de 1 min.
- **Gobierno de datos:** el texto de las políticas y las preguntas salen a un tercero. En producción se usaría Azure OpenAI dentro del tenant.
- **Ojo:** el umbral τ = 0.513 es de embeddinggemma. Con otro modelo **hay que recalibrarlo** (`best_threshold` en dev), porque cada modelo tiene una escala de coseno distinta.

**Regla de adopción:** el modelo por API pasa a ser el productivo si no es peor que EXP-002 (límite inferior del IC95 de ΔMRR@8 > −0.05). Si es peor, se informa con los números y se decide.

## 15. Cómo se prueban el indexado y los embeddings

| Nivel | Prueba | Red | Pasa si |
|---|---|---|---|
| Unitario | HTTP simulado: lotes y orden, reintento ante 429, error claro ante 401, la caché evita la llamada, norma L2 | no | verde |
| Contrato | 1 llamada real: dimensión esperada, norma 1, mismo texto dos veces con coseno ≥ 0.999 | sí | marcado `online` |
| Sanidad multilingüe | cos("riesgo cambiario", "foreign exchange risk") > cos("riesgo cambiario", "iPhone sales") | sí | verde |
| Integridad del índice | chunks = puntos en Qdrant = vectores; `parsed[start:end].strip() == text`; sin NaN; dimensión correcta; todos los docs tienen chunks; tokens y USD en el manifest | no | verde |
| Autobúsqueda | ~270 títulos del catálogo → su documento en el top 3 | sí | ≥ 95% |
| Calidad | Golden dev: EXP-007 (small) y EXP-008 (large) contra EXP-002, comparación pareada con IC, por estrato; AUROC de abstención con τ recalibrado | sí | regla del §14 |
| Degradación | API simulada caída → resultados BM25, error en la traza, el turno no falla | no | verde |
| Performance | p50/p95 de búsqueda y USD por cada 1,000 consultas | sí | p95 < 500 ms |
| BD estructurada | XBRL contra texto del 10-K (el número aparece literalmente); cobertura de métricas; conteo de risk factors = catálogo (28/27/8); `quote` de ETF literal | no | verde |

Hallazgo de la verificación del 18-dic: en 808 de 2,888 chunks, el texto no coincide exactamente con su tramo porque el chunker recorta espacios ([chunking.py:51](../../ingestion/chunking.py#L51)) pero conserva las posiciones originales. El contenido es idéntico y no afecta las métricas, pero sí al resaltado de citas. Arreglo: ajustar `start`/`end` al texto recortado.

## 16. API con rutas OpenAPI (FastAPI)

FastAPI publica solo `/openapi.json`, `/docs` (Swagger) y `/redoc`. Las entradas y salidas usan modelos Pydantic.

| Ruta | Entrada → salida |
|---|---|
| `GET /health` | → estado de índice, Qdrant, claves y MCP |
| `POST /v1/sessions` | `{client_id}` → `{session_id}` |
| `POST /v1/chat` | `{session_id, message}` → `{reply, citations, trace_id, pending_approval?}` |
| `POST /v1/approvals/{request_id}` | `{session_id, approved}` → `{reply, order}` |
| `GET /v1/traces/{trace_id}` | → tools con entradas y salidas (requisito de log) |
| `GET /v1/companies/{ticker}` | → ficha de la BD (depuración) |
| `POST /v1/search` | `{query}` → hits crudos (depuración del RAG) |

Autenticación: header `X-API-Key` leído de `.env`.

**Pruebas del API:**
- **Contrato** con `TestClient` y un agente falso: 422, 404, 401.
- **Máquina de estados de la aprobación:** pendiente → aprobada → ejecutada; doble aprobación → 409; vencida → 410.
- **Snapshot de `openapi.json` versionado:** detecta cambios que rompen el contrato.
- **Integración:** los 3 escenarios por HTTP con órdenes en `dry_run`. Es el mismo camino que usa el evaluador.

## 17. Interfaz
**El reto no pide UI.** Pide un "endpoint simple" y como evidencia un "video o link de prueba".
- **Swagger `/docs`** desde el día 2 para probar.
- **Página HTML mínima** servida por FastAPI (~1 h): chat + botón Confirmar/Rechazar contra `/v1/chat` y `/v1/approvals`. Se hace el día 3 **solo si sobra tiempo**; es lo más legible para el video.
- DevUI de MAF queda descartada para el video, porque se salta el API y su flujo de aprobación.

## Supuestos que hay que validar
- [ ] OpenRouter sirve `openai/text-embedding-3-small` por `/api/v1/embeddings` con el formato OpenAI, y el recargo es despreciable → primera llamada de contrato.
- [ ] El endpoint `companyfacts` responde con el `SEC_USER_AGENT` actual y trae `fy`, `fp`, `form`, `accn` y `filed` para los conceptos de §5 → primera media hora del bloque XBRL.
- [ ] Los conceptos de dividendo y recompra existen para AAPL en los periodos de las preguntas del golden → test de cobertura.
- [ ] Las preguntas numéricas mejoran con la BD (ΔM3 con IC > 0) → experimento del D3. Si no mejoran, se documenta.
