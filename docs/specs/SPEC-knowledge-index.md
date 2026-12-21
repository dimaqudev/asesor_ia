# SPEC: knowledge-index

| | |
|---|---|
| Módulo | `knowledge-index` (sin dependencias) · ola 1 |
| Convenciones | [CONVENTIONS.md](CONVENTIONS.md) |
| Estado | Borrador, requiere aprobación |
| Código existente | `rag/ingestion/` (download, parse, chunking, pipeline), `common/` |

## Objective
Producir el **índice semántico versionado** que consume `retrieval`, y el texto parseado con secciones clasificadas que consume `company-db`. Este spec cubre cinco cambios:
1. **Corpus v2:** + 20-F FY2025 de Credicorp (BAP).
2. **Embeddings por API directa de OpenAI** (`text-embedding-3-small`) con caché. El local queda como respaldo.
3. **Clasificación de secciones** (`section_kind`, `section_id`), con una sola definición compartida.
4. **Arreglo de offsets** (posiciones del chunk = texto recortado).
5. **Verificación de integridad** automática.

**Éxito:** un índice construido por API en menos de 3 minutos, con costo registrado, verificación en verde, y reconstruirlo con la misma config no llama a la API.

## Cambios

### C1. Corpus v2
- `config/corpus.yaml`: `{ticker: BAP, cik: 1001290, company: "Credicorp Ltd.", forms: {"20-F": 1}}`. `download.resolve_sec` ya es genérico por formulario.
- **Estructura de un 20-F:** los riesgos están en *Item 3. Key Information → D. Risk Factors*, y no en un *Item 1A*. El parser marca los Items como nivel 1 y las líneas en negrita como nivel 2, así que "D. Risk Factors" y los títulos de cada riesgo quedan al mismo nivel. `sections.classify` (C3) maneja este caso.
- Las cifras del 20-F de BAP están en soles (PEN, en miles: "S/(000)"). La moneda vive en `config/assets.yaml` (`company-db`), no en la metadata del documento.
- **Hecho (T8a, 2026-12-18):** descarga incremental que respeta el lock (los 23 sha256 no cambiaron) y `parse.SEC_FORMS` incluye `20-F`. Antes, el 20-F caía en el parser web genérico y quedaba con 0 secciones; ahora tiene 23 Items y 355 subsecciones. Los 23 parseados previos son byte a byte idénticos.
- Para `classify` (T6/T8b): en el 20-F, los riesgos son los títulos de nivel 2 dentro de *Item 3* que siguen a "3. DRisk Factors" y van hasta el siguiente Item. Los encabezados de categoría ("Macroeconomic Risks", "Legal and Regulatory Risks"…) son cortos y casi vacíos: se excluyen con el mismo umbral de > 600 caracteres que usa el catálogo.

### C2. Embeddings por API (OpenAI directo)
- `common/embeddings.py`: el `embedding_model` de la config acepta `openai:<model>[@<dims>]` (p. ej. `openai:text-embedding-3-small`, `openai:text-embedding-3-large@1024`). Sin prefijo, o con `local:`, se usa fastembed (compatibilidad con EXP-001 y EXP-002).
- `OpenAIEmbedder`: SDK `openai`, lotes de 128, reintentos con espera exponencial ante 429/5xx/timeout (máx. 5), `timeout=60`. Valida n de salida = n de entrada, dimensión constante, sin NaN y normalización L2.
- **Caché** `artifacts/emb_cache.sqlite`, clave `(model, dims, sha256(prefix + text))`. Reconstruir, o cambiar solo la búsqueda, no vuelve a pagar.
- El manifest del índice agrega `embedding_provider`, `tokens`, `usd_estimate`, `cache_hits` y `api_calls`.
- Las consultas se embeben con el mismo backend leído del manifest (ya ocurre hoy).

### C3. Clasificación de secciones (`rag/ingestion/sections.py`)
- `classify(doc) -> list[SectionInfo(section_id, kind, title, path, start, end)]`. Valores de `kind`: `risk_factor`, `mdna`, `financial_statements`, `business`, `item`, `policy`, `guide`, `factsheet`, `other`.
- `section_id = f"{doc_id}#s{n:04d}"`, estable para un mismo `PARSE_VERSION`.
- Reglas por tipo de documento: 10-K y 10-Q (Item 1A → `risk_factor` para los títulos de nivel 2 dentro), 20-F (títulos entre "D. Risk Factors" y el siguiente apartado con letra de Item 3), políticas y guías (sección → `policy`/`guide`) y fact sheets (`factsheet`).
- `chunking` agrega `section_id` y `section_kind` a `Chunk.meta` (el chunk toma la sección de su inicio). `company-db` reutiliza `classify`, y `rag/evaluation/catalog.py` también, en lugar de su regla propia.

### C4. Arreglo de offsets
`start` y `end` del chunk se ajustan al texto recortado. Así `parsed[start:end] == text`, exacto. Se agrega `chunk_version: 2` a las claves del hash del índice, para que los índices viejos no se confundan con los nuevos.

### C5. Verificación (`rag/evaluation/verify.py <index_id>`)
| Chequeo | Umbral |
|---|---|
| n chunks = n puntos en Qdrant = n filas de vectores | igualdad |
| `parsed[start:end] == text` en todos los chunks | 100% |
| Todos los docs del manifest parseado tienen ≥ 1 chunk | 100% |
| Vectores con norma 1 ± 1e-3 y sin NaN; dimensión = la del manifest | 100% |
| Filings con `ticker`, `period_end`, `section_kind` no nulos | 100% |
| **Autobúsqueda:** cada título del catálogo (risk factors, secciones, campos de ETF) → su doc en el top 3 | ≥ 95% (se reportan los fallos) |
Salida: `artifacts/indexes/<id>/verify.json`. Código de salida ≠ 0 si un umbral falla.

## Requirements
| ID | Requisito |
|---|---|
| KI-1 | Construir con una config igual a una existente no llama a la API (100% de aciertos de caché) y devuelve el mismo `index_id` |
| KI-2 | Si la API falla de forma definitiva durante la ingesta, el build aborta **sin** dejar un índice a medias (se escribe en un directorio temporal y se renombra al final) |
| KI-3 | La clave solo se lee de `settings.openai_api_key` y nunca se escribe en manifest ni logs |
| KI-4 | `section_kind` lo define solo `rag/ingestion/sections.py` |
| KI-5 | El corpus v2 cambia el `index_id`. Los índices de corpus v1 siguen disponibles para comparar |

## Testing
| Test | Nivel | Pasa si |
|---|---|---|
| `OpenAIEmbedder`: lotes y orden, 429 → reintento → OK, 401 → error claro, caché evita la llamada, NaN → error | unit (`respx`) | verde |
| Contrato: 2 textos → dimensión esperada, norma 1, mismo texto dos veces con coseno ≥ 0.999 | online | verde |
| Sanidad multilingüe: cos("riesgo cambiario", "foreign exchange risk") > cos("riesgo cambiario", "iPhone sales") | online | verde |
| `classify`: sobre un 10-K, un 10-Q y el 20-F parseados → n de `risk_factor` = catálogo actual (AAPL 28, NVDA 27, MSFT 8) y BAP ≥ 1 (el valor real se fija en el test después de revisarlo a mano) | unit | verde |
| Offsets exactos tras C4 | unit | verde |
| `verify` sobre el índice nuevo | integración | todos los umbrales |
| Build atómico: API simulada caída a mitad → no queda directorio de índice | unit | verde |

## Boundaries
- **Siempre:** construir en un temporal y renombrar al final; registrar el costo en el manifest.
- **Preguntar primero:** gastar más de USD 1 en un solo build; cambiar `PARSE_VERSION` (mueve los spans del golden: requiere re-resolver la evidencia).
- **Nunca:** borrar `data/raw` (es la fuente de verdad); embeber con un modelo distinto al del manifest.

## Success criteria
- [ ] Corpus v2 descargado y parseado (24 docs), con el manifest actualizado (sha256).
- [ ] Índice `openai:text-embedding-3-small` sobre corpus v2 construido en < 3 min, con `usd_estimate` registrado (esperado < USD 0.05).
- [ ] `verify` en verde y unit tests en verde.

## Open questions
- Ninguna bloqueante. El conteo real de risk factors del 20-F de BAP se fija después de revisarlo a mano.

## Implementado / desviaciones (T9, 2026-12-18)
- **Build atómico (KI-2):** carpeta temporal `.tmp-<index_id>-*` y colección de Qdrant propia de cada build; el último paso es el renombrado. El nombre de la colección queda en `manifest["qdrant_collection"]`, porque Qdrant embebido no permite renombrar colecciones. Los índices viejos usan su `index_id`.
- **`exclude_docs` (clave nueva de ingesta):** fija un experimento a un subconjunto del corpus. EXP-001 y EXP-002 excluyen el 20-F de BAP; sin eso, volver a correrlos mediría el corpus v2. Forma parte del hash del índice.
- **Índice EXP-007** `idx_b14fc7c0cb11`: 24 docs, 4,416 chunks, 625 s de embeddings en CPU, USD 0. `verify` en verde.
- **EXP-008 no está construido** (falta `OPENAI_API_KEY`). El camino de OpenAI se probó con la API simulada: caída a mitad → no queda índice; reconstruir → 0 llamadas.
- **Autobúsqueda:** es opcional (`--self-retrieval`) y **no pasa**: 73.4% (188 de 256) frente al 95%. El umbral no se cambió. 31 de los 68 fallos son campos de fact sheets sin el nombre del ETF, y en 26 el mismo texto del título aparece en otro documento devuelto (p. ej. el 10-K del año anterior). Por decidir: agregar el título del documento a la consulta o aceptar documentos equivalentes.
