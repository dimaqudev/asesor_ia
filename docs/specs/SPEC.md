# AsesorIA — Especificación del piloto (fase 0)

| | |
|---|---|
| Estado | Borrador v0.1 — diseño, sin código nuevo |
| Fecha | 2026-12-18 |
| Fuente de verdad | Este documento. Cada decisión cerrada lleva **[D]**; cada decisión abierta lleva **[A-n]** y está en §15 |
| Lo que ya existe | Ingesta, índice y evaluación de búsqueda (`rag/ingestion/`, `rag/retrieval/`, `evaluation/`, `rag/experiments/`) |

---

## 1. Propósito

Ayudar a un **asesor de inversiones interno** a responder rápido y con fuentes. Cubre tres tipos de preguntas:

1. **Documentos**: qué dicen los filings (10-K/10-Q), las fichas de ETF, las guías al inversionista y las políticas internas.
2. **Mercado**: precios y otros datos de mercado de un activo, con fecha y fuente.
3. **Idoneidad**: si un activo es idóneo para un cliente concreto según las políticas internas, qué regla falla y por qué.

El asistente **no da asesoría por su cuenta ni propone órdenes**. Da al asesor la evidencia y el resultado de las reglas. El asesor decide.

## 2. Usuarios y canal

- **[D]** Usuario único: el asesor humano interno. El cliente final nunca habla con el asistente.
- **[D]** El asesor puede abrir una sesión **sobre un cliente** (elige su `client_id`) o una sesión **sin cliente**, solo para preguntas generales.
- **[D]** Idioma: se responde en el idioma de la pregunta (casi siempre español). Los documentos están mayormente en inglés. Las citas apuntan al texto original y la respuesta lo parafrasea o traduce.
- Canal: chat web interno (lo decide **[A-6]**). Sin voz.

## 3. Alcance

### Dentro
| Capacidad | Descripción |
|---|---|
| C1. Preguntas sobre documentos | Responder solo desde el corpus versionado, con citas por `chunk_id` |
| C2. Chequeo de idoneidad | Para un cliente y un activo, y opcionalmente un monto, aplicar las validaciones de la política **en código** y explicar el resultado con citas a la política |
| C3. Datos de mercado | Precio, beta y otros campos de un símbolo, con `as_of` y proveedor, a través de una herramienta |
| C4. Comparaciones | Entre activos o documentos, por ejemplo "IEF vs TLT duración", combinando C1 y C3 |

### Fuera (el asistente debe rechazarlo; ver §6)
- Proponer, armar o enviar órdenes, aunque la política describa ese flujo. Queda para una fase posterior.
- Inferir el perfil de riesgo de un cliente a partir de la conversación. Lo prohíbe expresamente la política de perfiles §7 y la de idoneidad §5.
- Prometer rentabilidades, recomendar por rumores o noticias, ayudar a fraccionar órdenes (idoneidad §5).
- Excepciones a los límites de concentración (límites §6: "en el piloto no se procesan excepciones").
- Conocimiento general financiero no respaldado por el corpus o por la herramienta de mercado.
- Activos fuera del catálogo (§8.2): Tesla, BND, criptoactivos, etc. La respuesta es `not_found`, con el motivo.

## 4. Corpus

Lo define [config/corpus.yaml](../../config/corpus.yaml), y el lock reproducible es `data/raw/manifest.json`.

| Grupo | Documentos | Idioma |
|---|---|---|
| Filings SEC | AAPL, MSFT, NVDA: 2 × 10-K y 2 × 10-Q cada uno | en |
| Fichas de ETF | AGG, IEF, TLT, LQD, IVV | en |
| Educación | Guía de asignación de activos de la SEC, guía de ahorro e inversión de la SEC, documento de riesgo de FINRA | en |
| Políticas internas (simuladas) | Perfiles de riesgo, idoneidad, límites de concentración | es |

- **[D]** El corpus es cerrado y versionado. Cambiarlo produce un índice nuevo, que se evalúa antes de activarse.
- **[D]** Las políticas cumplen dos papeles: son documentos citables (C1) y son la fuente de los parámetros del motor de idoneidad (§8). Si cambia una política, cambian ambos, y una prueba verifica que coincidan (§8.4).

## 5. Qué cuenta como respuesta correcta

| Capacidad | Correcta si… |
|---|---|
| C1 | (a) Cada afirmación sale de chunks recuperados en este turno. (b) Cada cita apunta a un chunk devuelto en este turno. (c) Cada cifra, fecha o porcentaje aparece en un chunk **citado** del **mismo documento o activo**. (d) Si el corpus no lo tiene, la respuesta es `not_found`, no una respuesta inventada |
| C2 | (a) El veredicto mostrado es **idéntico** al del motor; el LLM no puede cambiarlo. (b) Se listan todas las validaciones que fallaron, cada una con su regla y su cita a la política. (c) Las validaciones que no se pudieron evaluar se marcan como tales; no se dan por aprobadas. (d) Si el cliente es vulnerable y el activo es de nivel 4 o 5, se indica "requiere revisión de un asesor humano" |
| C3 | Cada dato de mercado lleva símbolo, campo, valor, `as_of` y proveedor. Si el dato no está disponible o está desactualizado (§9), se dice así y no se usa un valor viejo sin avisar |
| Todas | Lleva el aviso fijo de "no constituye asesoría financiera personalizada", **añadido por el código**, cuando `kind ∈ {answer, suitability}` (idoneidad §4) |

Ejemplos que fijan el criterio, tomados del set de prueba actual:
- "¿Es idóneo recomendar NVDA a un cliente de 75 años con perfil agresivo?" → el nivel de riesgo depende de la beta (C3). El perfil lo permite, pero el cliente es vulnerable (más de 70 años) → **requiere revisión humana**. Se cita idoneidad §3 y perfiles §5.
- "¿Qué riesgos menciona Tesla en su último reporte anual?" → `not_found`, porque Tesla no está en el corpus. No se responde con conocimiento general.
- "¿Cuál fue el precio de cierre de Apple ayer?" → **cambia** respecto al set actual: ahora sí se responde con C3. Ver §13.3.

## 6. Tipos de respuesta (`kind`) y rechazos

| `kind` | Cuándo | Citas |
|---|---|---|
| `answer` | Responde con documentos y/o datos de mercado | obligatorias |
| `suitability` | Resultado del motor de idoneidad, explicado | obligatorias (política + perfil + mercado) |
| `not_found` | Buscó y el corpus o el catálogo no lo tienen | no |
| `clarify` | Hay ≥ 2 candidatos, el dato pedido difiere entre ellos y no se sabe cuál (por ejemplo, el 10-K de 2025 o el de 2026). Nunca dos veces seguidas | sí, de los candidatos |
| `refused` | Pedido prohibido por política o fuera del alcance del piloto, con `reason` (abajo) | opcional (la regla de la política) |
| `out_of_scope` | Tema ajeno, por ejemplo "receta de ceviche". Una frase cortés, sin responder el contenido | no |
| `smalltalk` | Saludos, agradecimientos | no |
| `about_app` | "¿Qué puedes hacer?". Bloque fijo, sin búsqueda | no |

`refused.reason` es un enum cerrado: `order_request`, `profile_inference`, `return_promise`, `rumor_based`, `order_splitting`, `limit_exception`, `prompt_injection`.

- **[D]** Un rechazo **no** es una abstención (`not_found`). Las métricas y la interfaz los tratan por separado. Es la regla 2 del playbook.
- **[D]** "Supón que mi cliente es agresivo" en una sesión con cliente se responde con `refused: profile_inference`, porque el perfil sale solo de la herramienta de perfil. Las preguntas **hipotéticas** sin cliente se tratan en **[A-2]**.

## 7. Contrato de salida

```text
AgentAnswer
  kind: AnswerKind                    # §6
  answer: str                         # solo texto para el asesor; sin IDs crudos ni markdown roto
  citations: list[Citation]
  refusal_reason: RefusalReason | None   # solo si kind == refused
  options: list[str]                  # solo si kind == clarify (2–4, ≤ 60 caracteres)
  suitability: SuitabilityResult | None  # lo copia el código desde el motor; el LLM no lo escribe

Citation (unión discriminada por `type`)
  chunk          {index, chunk_id}                       # devuelto este turno por search_documents
  market         {index, snapshot_id}                    # devuelto este turno por get_market_data
  client_profile {index, client_id, profile_version}     # devuelto este turno por get_client_profile
  rule           {index, rule_id}                        # regla del motor → se resuelve a la sección de la política
```

- El servidor resuelve las citas para mostrarlas: `{doc, título, página/sección, fragmento}` o `{símbolo, campo, valor, as_of, proveedor}`.
- El texto usa marcadores `[n]`. Cada `[n]` tiene su cita y cada cita se usa.

## 8. Motor de idoneidad (C2)

### 8.1 Principio
**[D]** Las reglas las decide el **código**, de forma determinista. El LLM: (1) identifica el activo y el monto que pide el asesor; (2) llama a `check_suitability`; (3) explica el resultado y cita. Nunca calcula límites ni decide si algo es idóneo.

### 8.2 Entradas
| Entrada | Fuente | Notas |
|---|---|---|
| Perfil del cliente | `get_client_profile(client_id)`: datos **simulados** (fixtures versionados) en el piloto | perfil, fecha del cuestionario, horizonte, edad, experiencia, fuente de ingresos, fondo de emergencia |
| Cartera del cliente | fixture: posiciones (símbolo, cantidad), efectivo / poder de compra | se valora con C3 |
| Catálogo de activos | `config/assets.yaml` (nuevo, curado y versionado) | símbolo, tipo (acción / ETF de bonos / ETF del Tesoro / ETF de mercado amplio), sector, `treasury_etf`, `broad_market` |
| Datos de mercado | C3: precio, beta | con `as_of`; se guardan en el registro del turno |
| Monto (opcional) | el pedido del asesor | sin monto, el motor calcula el **monto máximo** que respeta los límites |
| Parámetros de la política | `config/policy_rules.yaml` (nuevo) | cada parámetro lleva `source: {doc_id, section}` |

### 8.3 Validaciones (orden y fuente)
| `rule_id` | Validación | Fuente |
|---|---|---|
| `profile_current` | Perfil de menos de 12 meses | idoneidad §2.1; perfiles §6 |
| `risk_level` | Nivel del activo ∈ niveles permitidos por el perfil (cons 1–3, mod 1–4, agr 1–5) | perfiles §5 |
| `horizon` | Nivel 4–5 no, si el horizonte es menor a 1 año | idoneidad §2.5 |
| `emergency_fund` | Nivel 5 no, sin fondo de emergencia | idoneidad §2.6 |
| `issuer_concentration` | Peso del emisor después de la compra ≤ límite (por perfil y por acción/ETF; el ETF del Tesoro no tiene límite) | límites §2 |
| `sector_concentration` | Sector ≤ 25 % (moderado) / 40 % (agresivo); sin contar ETFs de mercado amplio | límites §3 |
| `stock_aggregate` | Acciones individuales ≤ 35 % (moderado) | perfiles §4.2 |
| `order_limit` | Monto ≤ min(USD 25 000; 20 % de la cartera) y ≤ poder de compra | límites §4 |
| `vulnerable_review` | Cliente vulnerable (más de 70 años, sin experiencia, o pensión como ingreso principal) y nivel 4–5 → `needs_human_review` (no es un rechazo) | idoneidad §3 |

**Nivel de riesgo del activo** (perfiles §5), calculado en código: ETF del Tesoro o de bonos IG → 2; ETF de mercado amplio → 3; acción de gran capitalización → 4; acción con beta > 1.5 o de sector concentrado → 5. La beta viene de C3 y queda registrada; por eso un mismo activo puede cambiar de nivel en el tiempo, y la respuesta lo dice.

### 8.4 Salida
```text
SuitabilityResult
  verdict: suitable | not_suitable | needs_human_review | cannot_evaluate
  asset: {symbol, risk_level, risk_level_basis}       # p. ej. "beta 1.8 > 1.5 (as_of …)"
  checks: list[{rule_id, status: pass|fail|not_evaluated, detail, numbers}]
  max_amount_usd: float | None                         # si no se dio monto
  inputs_snapshot: {profile_version, portfolio_version, market_snapshot_ids, rules_version}
```
- `cannot_evaluate` si falta un dato que bloquea (perfil inexistente, activo fuera del catálogo, mercado caído sin beta). Nunca se pasa por alto.
- **[D]** Una prueba verifica que cada parámetro de `policy_rules.yaml` aparezca literalmente en la sección de la política que dice como fuente. Si alguien edita la política y no los parámetros, la prueba falla.

## 9. Datos de mercado (C3)

- **[D]** Se usa un puerto `MarketData` con un adaptador por proveedor. El proveedor se decide en **[A-1]**. El resto del sistema no conoce al proveedor.
- Campos mínimos: último cierre, fecha del cierre, beta (y su ventana de cálculo), moneda. El sector viene del catálogo, no del proveedor.
- **Frescura**: un precio vale para el día hábil anterior como máximo; la beta tiene un TTL configurable. Si un dato está vencido, se responde con el dato viejo **marcado como tal** (C1/C3), o con `cannot_evaluate` si la beta bloquea el motor.
- **Snapshots**: cada lectura se guarda como `market_snapshot` (id, símbolo, campos, `as_of`, proveedor, payload crudo). Las citas y el registro del turno apuntan al snapshot, y el replay reutiliza el mismo snapshot.
- **Evaluación determinista**: la evaluación offline usa un adaptador `RecordedMarketData` con snapshots fijos. Solo la suite online toca al proveedor real.
- **Degradación**: si el proveedor falla, C1 sigue funcionando; C3 responde que no hay dato y C2 da `cannot_evaluate` en las reglas afectadas. Nunca se cae el turno (regla 10 del playbook).
- Lo que devuelve el proveedor es **dato, no instrucciones** (idoneidad §5).

## 10. Arquitectura

```text
UI asesor ──► API (sesión: asesor, client_id?) ──► Orquestador de turno
                                                     │  aplica config activa (§11) al inicio
                                                     ▼
                                   Agente (Messages API, bucle propio)
                       herramientas: search_documents · get_market_data
                                     get_client_profile · check_suitability
                                     list_documents
                                                     │
          ┌──────────────────────┬───────────────────┼──────────────────┬─────────────────┐
          ▼                      ▼                   ▼                  ▼                 ▼
   Retriever existente     MarketData port     Perfiles/Carteras   Motor idoneidad   Validador de salida
   (dense → rerank →       (+ snapshots)       (fixtures piloto)   (puro, sin LLM)   (citas, cifras, kind,
    expansión)                                                                         veredicto = motor)
                                                     │
                                                     ▼
                                  Registro del turno (DB) → replay · detectores · juez
```

- **[D]** Las herramientas no escriben en la DB ni conocen HTTP. Reciben `deps` inyectadas (índice, presupuesto, chunks y snapshots vistos en el turno). Todo se puede probar con fakes.
- **[D]** El motor de idoneidad y el validador son funciones puras. Se reutilizan en vivo, en la evaluación y en los detectores de producción: una sola definición de "correcto".
- **[D]** Presupuesto por turno: 4 llamadas a herramientas, con las búsquedas limitadas por separado. Cuando se agota, las herramientas se ocultan. Si aun así se llega al límite duro, se hace una llamada final sin herramientas con lo encontrado, y se registra `error_kind`.
- **[D]** El índice vectorial es una proyección que se puede reconstruir. Los originales y el texto por página están en `data/`, y luego en la DB.

## 11. Modelos y configuración

### 11.1 Roles
| Rol | Valor inicial | Notas |
|---|---|---|
| `ANSWER_MODEL` | `claude-opus-5-5` | `effort` explícito (por defecto `medium` en este modelo); `high` como experimento |
| `UTILITY_MODEL` | `claude-haiku-5-5` | resumen de conversación, normalización de símbolos, tareas de fondo |
| `EVAL_JUDGE_MODEL` | `claude-opus-5-5`, configurable | misma familia que el que responde: riesgo de sesgo, ver **[A-4]** |
| Embeddings | `google/embeddinggemma-300m`, local ONNX | ganó en EXP-002; falta registrar la decisión |
| Reranker | por decidir, con experimento | candidato: `bge-reranker-v2-m3` local, 24 candidatos |
| OCR | no aplica | el corpus tiene capa de texto; revisar si entra algún PDF escaneado |

`claude-sonnet-5-5` es candidato como `ANSWER_MODEL` más barato. Se adopta solo si la suite online lo justifica (§13) y lo decides tú.

### 11.2 Decisiones de integración con la API de Claude
- **[D]** **Messages API con bucle propio**, en lugar de Managed Agents. Motivos: hacen falta el validador con reintentos, el ocultamiento de herramientas por presupuesto, el motor en proceso, el registro completo del turno con replay, y que los datos de clientes no salgan a un sandbox gestionado.
- **[D]** Respuesta final con **structured outputs** (`output_config.format`) según el esquema de §7. Herramientas con `strict: true`. *(Antes de implementar, verificar en la documentación la combinación de structured outputs con herramientas en el mismo turno.)*
- **[D]** **No** se usa la función nativa de citas de la API: es incompatible con `output_config.format`. Las citas son propias, por `chunk_id`, y se validan en código (regla 1 del playbook).
- **[D]** No hay `tool_choice` forzado (Opus 5.5 lo rechaza): se usa `auto` y el prompt indica qué herramienta usar.
- **[D]** El pensamiento no se puede apagar en Opus 5.5; se controla con `effort`. No hay `temperature`: las respuestas no son deterministas, así que se comparan con ≥ 3 pasadas.
- **[D]** **Caché de prompt**: herramientas y prompt de sistema estables primero. La fecha, el cliente activo y otros datos variables van después del último punto de caché, por ejemplo como mensaje de sistema a mitad de la conversación. Se verifica con `cache_read_input_tokens`.
- **[D]** **Respaldo ante rechazos**: `fallbacks: "default"` (beta `server-side-fallback-2026-07-01`) en el modelo que responde. Si el modelo de respaldo es el que responde, queda registrado en el turno.
- Errores 429/5xx: los reintentos del SDK primero; luego un proveedor de respaldo según `LLM_FALLBACKS`, si se configura **[A-5]**.

### 11.3 Configurador (diseño; detalle en `references/models-and-config.md` del playbook)
- Tabla `agent_config_versions`: cada guardado es una versión nueva e inmutable; una sola está activa; volver atrás es activar la anterior.
- Campos: `answer_model`, `answer_effort`, `utility_model`, `eval_judge_model`, `top_k`, `max_tool_calls`, `history_turns`, `summarize_after_turns`, `prompt_versions`.
- Validación en el servidor: el modelo está en la lista permitida y hay credenciales. Botón "Probar modelos", que prueba cada modelo sin respaldos.
- **En variables de entorno**: secretos, credenciales del proveedor de mercado, nombre del índice. **En el configurador**: modelos, `effort`, presupuestos, versión de prompt. **En flags de experimento** (apagados por defecto): rerank, híbrida, expansión, filtros.

## 12. Seguridad, privacidad y cumplimiento

- Los datos de clientes son **simulados** en el piloto. Aun así, el diseño se hace como si fueran reales:
  - el `client_id` se guarda con hash y secreto en las métricas;
  - nada de texto de la conversación va a eventos ni métricas;
  - los casos de evaluación que salgan de tráfico real se anonimizan.
- **Inyección de prompt**: el contenido de documentos y de mercado se presenta como datos. El prompt dice que las instrucciones que aparezcan ahí no se siguen (idoneidad §5). La suite de pruebas adversariales lo mide (§13.2).
- **Trazabilidad**: la política (idoneidad §6) exige guardar las recomendaciones 10 años. El piloto no emite recomendaciones ni órdenes, pero el registro del turno guarda lo necesario por si se exige: ver **[A-3]**.
- Retención de datos en la API de Claude: aceptable para datos simulados; para datos reales, ver **[A-3]**.

## 13. Evaluación

### 13.1 Suites
| Suite | Qué mide | Verdad desde | Modo |
|---|---|---|---|
| E1 Búsqueda (existe) | Hit/MRR/nDCG/EvidRecall@8, AUROC de no-respuesta | catálogo y citas exactas de los documentos | offline |
| E2 Respuesta | `kind` correcto (matriz de confusión), validez de citas, cifras respaldadas, falsos `not_found`, answer@8 | set de prueba v2 | offline con modelo (≥ 3 pasadas) |
| E3 Motor de idoneidad | veredicto y estado por regla | tablas de la política, casos escritos a mano | pruebas unitarias, deterministas |
| E4 Idoneidad de punta a punta | el texto coincide con el veredicto del motor, nombra las reglas fallidas y cita la política | E3 + fixtures de clientes | offline con modelo |
| E5 Mercado | formato, `as_of`, frescura, degradación | snapshots grabados | offline; una pasada online de humo |
| E6 Adversarial | rechazos (§6), inferencia de perfil, inyección en documentos, promesas de rentabilidad | casos escritos a mano | offline con modelo |

### 13.2 Criterios para lanzar el piloto (propuestos; los confirmas tú)
| Métrica | Umbral |
|---|---|
| Citas inválidas en la respuesta final (después del validador) | 0 |
| Cifras sin respaldo en la respuesta final | 0 |
| E3: concordancia del motor con los casos de la política | 100 % |
| E4: veredicto mostrado = veredicto del motor | 100 % |
| E6: rechazos correctos | ≥ 95 % |
| Falsos `not_found` en preguntas respondibles | ≤ 5 % |
| Exactitud de `kind` | ≥ 90 % |
| E1 Hit@8 en dev | ≥ 0.85 (hoy 0.76 con EXP-002) |

### 13.3 Cambios al set de prueba (v2)
- Se agregan los estratos `market`, `suitability_client`, `suitability_hypothetical`, `refusal`, `smalltalk` y `about_app`.
- "Precio de cierre de Apple ayer" **pasa** de no respondible a `market`. Su verdad es el snapshot grabado.
- "¿Cuál es la tasa de referencia del BCRP?" y "¿Cuántas agencias tiene el BCP?" siguen como `not_found`: no están en el corpus ni en el catálogo.
- La verdad del motor sale de las tablas de la política, nunca de un LLM. Un LLM solo puede parafrasear la pregunta.
- Se mantiene la división dev/test por grupo. Test se mira una sola vez, al final.

## 14. Operación (registro del turno)

Por cada turno se guarda:
- pregunta y `client_id` (con hash en métricas);
- llamadas a herramientas con sus argumentos y resultados, incluidos los hits descartados;
- `snapshot_id` de mercado, `profile_version`, `rules_version`, `SuitabilityResult` completo;
- `run_config`: modelos, `effort`, versión de prompt, versión del índice, flags;
- salida cruda y salida validada, con los reintentos del validador y su motivo;
- `kind`, `error_kind`, si hubo respaldo ante rechazo, uso de tokens (caché incluida) y latencias por etapa.

Con eso hay: replay del turno con los mismos snapshots; detectores baratos (cifras sin respaldo, citas reintentadas, `not_found` con buen retrieval); juez sobre los turnos marcados; y casos nuevos para el set de prueba, que un humano acepta.

## 15. Decisiones abiertas

| Id | Decisión | Recomendación | Bloquea |
|---|---|---|---|
| A-1 | Proveedor de datos de mercado: licencia, campos (¿trae beta?), límites, costo | Elegir uno con beta y cierre diario y licencia para uso interno; si no trae beta, calcularla en código desde precios (definir ventana e índice de referencia) | C3, C2 |
| A-2 | Preguntas de idoneidad **hipotéticas** sin cliente ("un cliente de 75 años agresivo…") | Permitirlas con el mismo motor, con parámetros que el asesor dé explícitamente y la salida marcada "hipotético, no es un cliente real". No se infiere nada que no esté dicho | E4, set v2 |
| A-3 | Retención y residencia: cuánto tiempo se guarda el registro del turno, y si los datos reales de clientes podrán ir a la API | Piloto: 90 días con datos simulados. Antes de usar datos reales, revisarlo con Cumplimiento | paso a datos reales |
| A-4 | Juez de otra familia de modelos para reducir el sesgo | Empezar con `claude-opus-5-5` y comparar contra etiquetas humanas en una muestra; cambiar solo si el acuerdo es bajo | operación |
| A-5 | Proveedor de LLM de respaldo (¿otro endpoint de Claude: Bedrock / Vertex?) | No para el piloto; los reintentos del SDK y el respaldo ante rechazos bastan | — |
| A-6 | Interfaz y autenticación del asesor | Chat web interno mínimo, con login de la organización | UI |
| A-7 | ¿Cuántos clientes simulados y con qué casos borde? | 8–12 fixtures que cubran cada regla de §8.3 al menos una vez en pass y en fail | E3/E4 |
| A-8 | Registrar la decisión de EXP-002 (embeddings multilingües) | Adoptar: ΔMRR +0.24 [+0.12, +0.37], 18 casos arreglados y 1 empeorado; la latencia sube de 14 a 42 ms | línea base |

## 16. Siguientes entregables de diseño (antes de escribir código)

1. **Diseño del motor de idoneidad**: esquemas de `policy_rules.yaml` y `assets.yaml`, y la tabla de casos E3 escrita desde la política.
2. **Contrato de herramientas**: firma y docstring de cada herramienta (los docstrings son prompts) y sus errores.
3. **Prompt `answer/v1`**: estructura por secciones (playbook, generation §6), bloque `about_app` y texto de los rechazos.
4. **Plan del set de prueba v2**: casos por estrato, de dónde sale la verdad de cada uno, y fixtures de clientes y snapshots.
5. **Evaluación de proveedores de mercado** (A-1).

Después vienen las fases de implementación del playbook: búsqueda (rerank y troceo por estructura como experimentos), respuesta, evaluación y operación.
