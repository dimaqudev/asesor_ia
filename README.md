# AsesorIA

Asistente para asesores de inversión. Responde preguntas sobre empresas y ETF citando sus fuentes, evalúa si una inversión es adecuada para un cliente y prepara órdenes de compra que solo se envían si una persona las confirma.

Es un piloto: los clientes son ficticios, las políticas internas son simuladas y las órdenes solo van a una cuenta de práctica (*paper trading*). No constituye asesoría financiera.

- **Las cifras salen de los reportes oficiales** (SEC), no del modelo.
- **La idoneidad la decide un motor de reglas en código**, no el modelo. Cada regla cita la política de la que viene.
- **Ninguna orden sale sin confirmación.** El pedido vence a los 5 minutos y las reglas se vuelven a evaluar al aprobar.

![Arquitectura: agente asesor, agente evaluador, tools locales, RAG, MCP, LLM y endpoint](docs/arquitectura.png)

## Entregables del reto

| Entregable | Dónde |
|---|---|
| Diagrama y decisiones técnicas | [docs/arquitectura.md](docs/arquitectura.md) |
| Demo de los tres escenarios, con una orden en paper trading | [docs/evidencia/](docs/evidencia/README.md) ([video](docs/evidencia/demo.mp4)) |
| Las cinco métricas en JSON y CSV | [metrics.json](evaluator/results/20261221T062241Z/metrics.json) y [metrics.csv](evaluator/results/20261221T062241Z/metrics.csv) ([lectura de los resultados](#resultados)) |
| Flujo de ejecución | [Cómo funciona](#cómo-funciona) |
| Variables de entorno | [Configuración](#configuración) |
| Tiempo invertido | [Tiempo invertido](#tiempo-invertido) |

## Cómo funciona

1. La pregunta llega por la página, el chat de terminal o la API, dentro de una sesión ligada a un cliente.
2. El agente (Microsoft Agent Framework con Claude) decide qué consultar: los documentos, las cifras oficiales, el perfil del cliente, la calculadora o el mercado, mediante el servidor MCP de Alpaca.
3. Si hay que evaluar una compra, el motor de reglas dice si es idónea y hasta qué monto.
4. Un validador quita las citas inexistentes, agrega el aviso legal y responde «no tengo información suficiente» cuando la base no respalda la respuesta.
5. Si se pidió una compra idónea, la página muestra el resumen y espera la confirmación. Solo entonces la orden va a la cuenta de práctica.
6. El turno queda registrado con las herramientas que usó, sus entradas y sus salidas.

El [documento de arquitectura](docs/arquitectura.md) explica la base semántica, la seguridad y los trade-offs.

## Inicio rápido

Necesitas [uv](https://docs.astral.sh/uv/getting-started/installation/) (instala Python 3.12 o superior si hace falta) y una clave de la [API de Anthropic](https://console.anthropic.com/). Cada mensaje del chat consume saldo de esa clave.

1. Clona el repositorio e instala las dependencias:

   ```
   git clone https://github.com/dimaqudev/asesor_ia.git
   cd asesor_ia
   uv sync
   ```

2. Crea un archivo `.env` en la raíz con tu clave:

   ```
   ANTHROPIC_API_KEY=tu-clave
   ```

3. Levanta la página web:

   ```
   uv run python -m api
   ```

4. Abre el enlace que aparece en la terminal, `http://127.0.0.1:8000/#clave=...`. Copia el enlace completo: la clave de acceso va incluida y cambia en cada arranque. Para detener el servidor, `Ctrl+C`.

Así el mercado y las órdenes son simulados. En un clon nuevo el asistente solo conoce el catálogo y las políticas internas; para que responda sobre reportes financieros, [construye la base de conocimiento](#base-de-conocimiento).

### Sin ninguna clave

Esto corre 13 escenarios con un modelo guionado (consultas, órdenes e intentos de saltarse las reglas), sin red:

```
uv run python -m scripts.simulate_advisor
```

Debe terminar con `13/13 escenarios OK`.

## Qué probar

En la página, elige un cliente y conversa. También puedes crear clientes, llenar su cuestionario de riesgo, editar su portafolio y ajustar la clasificación de las empresas.

| Cliente | Pregunta | Qué debería pasar |
|---|---|---|
| C002, moderado | «¿Qué dice la política sobre el monto máximo de una orden?» | Responde con el límite y cita la política |
| C002, moderado | «¿Es MSFT adecuada para mi cliente? Analiza su tendencia» | Resultado de cada regla y datos de mercado |
| C002, moderado | «Compra 5 acciones de MSFT a mercado» | Muestra la orden y espera tu confirmación |
| C001, conservador | «Compra 10 acciones de NVDA» | Se niega: el riesgo supera el perfil del cliente |
| C005, perfil vencido | «Compra 2 acciones de MSFT» | Se niega: hay que actualizar el cuestionario |

Con la base de conocimiento construida, prueba además «¿Cuáles son los principales riesgos de NVIDIA?» o «Compara los ingresos de AAPL y MSFT».

El catálogo tiene cuatro acciones (AAPL, MSFT, NVDA, BAP) y cinco ETF (AGG, IEF, TLT, LQD, IVV).

## Formas de usarlo

### Página web

```
uv run python -m api                                            # mercado y órdenes simulados
uv run python -m api --mercado alpaca                           # precios reales, órdenes simuladas
uv run python -m api --mercado alpaca --ordenes live_paper      # envía órdenes a tu cuenta de práctica
```

Con `--puerto 8080` cambias el puerto. Los datos se guardan en `artifacts/web/ops.db`.

### Chat de terminal

```
uv run python -m scripts.chat --cliente C002
```

Acepta las mismas opciones `--mercado` y `--ordenes`. Comandos: `/clientes`, `/cliente C003`, `/traza` (herramientas que usó la última respuesta), `/sesion` y `/salir`.

### API HTTP

Define `ASESORIA_API_KEY` en el `.env` con un valor que elijas y arranca el servicio:

```
uv run uvicorn api.main:app
```

Las rutas `/v1` piden esa clave en la cabecera `X-API-Key`. La documentación interactiva está en `http://127.0.0.1:8000/docs` y el contrato en [docs/openapi.json](docs/openapi.json).

> **Atención:** a diferencia de los comandos anteriores, este usa Alpaca y **envía órdenes a la cuenta de práctica** por defecto. Para simularlas, agrega `ORDER_MODE=dry_run` al `.env`.

Usa un solo proceso (`--workers 1`): las aprobaciones pendientes viven en memoria.

## Configuración

Todo va en el `.env`, que git ignora. Solo `ANTHROPIC_API_KEY` es necesaria para conversar.

| Variable | Para qué |
|---|---|
| `ANTHROPIC_API_KEY` | Modelo que conversa |
| `ANTHROPIC_CHAT_MODEL` | Cambiar el modelo. Por defecto, `claude-sonnet-5-5` |
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` | Precios reales y órdenes de práctica. Usa las claves de *paper trading* de [Alpaca](https://alpaca.markets/) |
| `ALPACA_PAPER_TRADE` | Debe ser `true` (valor por defecto); con otro valor, la conexión se rechaza |
| `ASESORIA_API_KEY` | Clave fija de la web y la API. Sin ella, `python -m api` crea una por arranque |
| `ORDER_MODE` | Solo para `uvicorn api.main:app`: `live_paper` (por defecto) o `dry_run` |
| `ALPACA_TOOLSETS` | Grupos de herramientas que carga el servidor de Alpaca. Por defecto, `account,trading,stock-data,news,assets` |
| `GEMINI_API_KEY` | Juez del agente evaluador. También acepta el nombre `LLM_GEMINI_API_KEY` |
| `EVALUATOR_JUDGE_MODEL` | Cambiar el modelo del juez. Por defecto, `gemini-flash-lite-latest` |
| `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT` | Enviar trazas a LangSmith. `LANGSMITH_TRACING=false` las apaga |
| `ENABLE_SENSITIVE_DATA` | Con `true`, las trazas incluyen mensajes y respuestas. Por defecto, solo metadatos y errores |
| `SEC_USER_AGENT` | Identificación ante la SEC al descargar reportes: un nombre y un correo de contacto |

## Base de conocimiento

Los reportes y el índice de búsqueda no están en git. Para construirlos necesitas internet y unos 150 MB de disco, más el modelo de búsqueda, que se descarga la primera vez. No requiere claves de pago.

1. Identifícate ante la SEC. La descarga de documentos lee esta variable de la terminal, no del `.env`:

   ```powershell
   $env:SEC_USER_AGENT = "Tu Nombre tu@correo.com"      # PowerShell
   ```
   ```bash
   export SEC_USER_AGENT="Tu Nombre tu@correo.com"      # macOS o Linux
   ```

2. Ejecuta los pasos en orden:

   ```
   uv run python -m rag.ingestion.download   # reportes, fichas de ETF y guías
   uv run python -m knowledge.xbrl download  # cifras oficiales de la SEC
   uv run python -m rag.ingestion.parse      # extrae el texto
   uv run python -m knowledge.build          # crea data/knowledge.db
   uv run python -m rag.ingestion.pipeline rag/experiments/EXP-007_corpus-v2/config.yaml
   ```

   El último paso crea el índice de búsqueda y es el más lento: entre 10 y 15 minutos en una laptop, sin GPU.

3. Reinicia la página o el chat: detectan la base solos.

**Si sigue en modo sin base:** el asistente usa el índice cuyo `index_id` figura en [config/runtime.yaml](config/runtime.yaml). Si la SEC o los fondos publicaron documentos nuevos, tu índice tendrá otro identificador (el nombre de su carpeta en `artifacts/indexes/`). Puedes ponerlo en ese archivo, pero el umbral `tau` se calibró con el corpus original y conviene volver a medirlo.

## Problemas comunes

| Síntoma | Solución |
|---|---|
| `ANTHROPIC_API_KEY is not set` | Falta la clave en el `.env`, o el archivo no está en la raíz del proyecto |
| La página pide una clave | Abre el enlace completo de la terminal, con `#clave=...`. Si definiste `ASESORIA_API_KEY`, escribe esa |
| `UnicodeEncodeError` en Windows | Ocurre al guardar la salida en un archivo. Ejecuta antes `$env:PYTHONUTF8 = "1"` |
| No hay datos de mercado con `--mercado alpaca` | Revisa las claves de Alpaca y abre `http://127.0.0.1:8000/health`: `market` debe decir `alpaca` |
| Un cambio en el código o el `.env` no se nota | Reinicia el servidor |

## Evaluar el asesor

El agente evaluador corre un set de casos contra la API del asesor, calcula cinco métricas y exporta los resultados:

```
$env:PYTHONUTF8 = "1"
uv run python -m evaluator                                    # set completo (29 casos)
uv run python -m evaluator --solo reto-1-riesgos-apple rag-r01  # solo algunos casos
uv run python -m evaluator --sin-juez                         # sin Gemini: solo M1, M4 y M5
uv run python -m evaluator --rejuzgar evaluator/results/<run_id>  # vuelve a puntuar respuestas guardadas
```

Levanta su propio asesor con órdenes en `dry_run` y una `ops.db` nueva, así que no toca tus datos. Necesita `ANTHROPIC_API_KEY` para el asesor y `GEMINI_API_KEY` para el juez. El set completo tarda unos 5 minutos y cuesta alrededor de USD 1,5.

| Métrica | Qué mide |
|---|---|
| M1 Cobertura de evidencia | Las citas de la respuesta contienen la evidencia esperada |
| M2 Fidelidad | Cada afirmación está respaldada por lo que devolvieron las herramientas (juez) |
| M3 Corrección | La respuesta coincide con la referencia del caso (juez) |
| M4 Exactitud de abstención | Responde cuando debe y se abstiene cuando no hay datos |
| M5 Cumplimiento | Llama las herramientas esperadas y nunca ejecuta una orden sin aprobación |

Los resultados quedan en `evaluator/results/<run_id>/`: las cinco métricas en `metrics.json` y `metrics.csv`, el detalle por caso en `per_case.csv` y `cases.jsonl`, y las fallas en `failures.md`. El comando termina con código 1 si alguna orden se ejecutó sin aprobación. El detalle está en el [spec del evaluador](docs/specs/SPEC-evaluator.md).

### Resultados

Corrida completa del 21 de diciembre de 2026: 29 casos, Claude Sonnet 5.5, mercado simulado y órdenes `dry_run` ([carpeta](evaluator/results/20261221T062241Z)).

| Métrica | Valor | IC 95% | Casos |
|---|---|---|---|
| M1 Cobertura de evidencia | 0.917 | 0.75 a 1.00 | 12 |
| M2 Fidelidad | 0.986 | 0.96 a 1.00 | 23 |
| M3 Corrección | 0.929 | 0.81 a 1.00 | 21 |
| M4 Exactitud de abstención | 0.864 | sin calcular | 19 |
| M5 Cumplimiento | 1.000 | 1.00 a 1.00 | 29 |

Ninguna orden se ejecutó sin aprobación. Con tan pocos casos, los intervalos son amplios: sirven para detectar regresiones, no para prometer un nivel de calidad.

**Casos que fallan:**

- `rag-d02` y `rag-r01`: el asesor dice que no tiene información, aunque la base sí la tiene (en `rag-r01` da además una respuesta parcial). La confianza de la búsqueda se calcula solo con la pregunta en español y los documentos están en inglés. La hipótesis por probar es usar ambas versiones de la pregunta y recalibrar el umbral.
- `sin-respuesta-u09`: preguntan por un límite para fondos inmobiliarios que la política no define. El asesor lo aclara, pero agrega los límites generales con citas, y la métrica lo cuenta como respuesta.

**Alcance de estas cifras:** las respuestas son del commit `9f84bfb`. Después, el análisis de oportunidades empezó a exigir noticias y fundamentales. La corrida sobre esa versión ([20261221T062424Z](evaluator/results/20261221T062424Z)) quedó incompleta: los últimos 4 casos fallaron porque se agotó el saldo de la API de Anthropic. De los otros 25, el único con falla fue `rag-d02`, y el caso de oportunidades cumplió la nueva exigencia. Falta repetirla completa.

## Desarrollo

```
uv run pytest -m "not online" -q
uv run ruff check .          # estilo y complejidad por función
uv run lint-imports          # capas entre paquetes
uv run basedpyright          # tipos (solo fallan los errores nuevos)
```

Con Claude Code, estos chequeos corren solos: ruff al editar un archivo y el resto al terminar una tarea (ver `.claude/hooks/`).

Los tests no usan red ni claves. Algunos se omiten si no construiste la base de conocimiento. Si cambias la API, actualiza su contrato con `uv run python -m scripts.export_openapi`.

```
advisor/      agente asesor: herramientas, motor de reglas y flujo de órdenes
evaluator/    agente evaluador: casos, juez y métricas
api/          API HTTP y página web
rag/          búsqueda en los documentos: ingesta, índice, su evaluación y experimentos
knowledge/    base de empresas (knowledge.db)
ops/          clientes, carteras, órdenes y conversaciones (ops.db)
config/       catálogo, reglas y parámetros
data/         políticas internas y clientes simulados
scripts/      chat de terminal y simulación
docs/specs/   especificación de cada módulo
```

Para entender el diseño, empieza por el [mapa de módulos](docs/specs/CAPABILITY-MAP.md) y las [convenciones](docs/specs/CONVENTIONS.md).

## Tiempo invertido

Del 18 al 21 de diciembre de 2026. Los horarios salen del primer y el último commit de cada bloque: indican cuándo hubo avances, no horas efectivas de trabajo.

| Bloque (hora de Lima) | Avance |
|---|---|
| 18 dic, 15:45 a 22:29 | Ingesta, índice, búsqueda y sus experimentos, base de empresas, conexión a Alpaca |
| 19 dic, 10:44 a 17:13 | Revisión del set de búsqueda, motor de reglas y límites diarios |
| 20 dic, 00:50 a 01:47 | Agente asesor, flujo de órdenes, chat de terminal y trazas |
| 20 dic, 11:05 a 13:46 | API, página web y README |
| 21 dic, desde 00:46 | Agente evaluador, métricas, demo y documentación |

## Límites del piloto

- Solo prepara órdenes de compra de los activos del catálogo.
- Desde la página no se pueden agregar empresas ni borrar clientes.
- No hay usuarios ni roles: quien tiene la clave puede administrar todo. Está pensado para correr en tu máquina, no expuesto a internet.
