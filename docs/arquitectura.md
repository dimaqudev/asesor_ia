# Arquitectura de AsesorIA

Un agente asesor que decide qué consultar y cuándo proponer una orden, y un agente evaluador que lo mide desde fuera. El detalle de cada módulo está en los [specs](specs/CAPABILITY-MAP.md).

![Diagrama de arquitectura](arquitectura.png)

<details>
<summary>Fuente del diagrama (Mermaid)</summary>

```mermaid
flowchart LR
    U["Asesor de inversiones"] <--> UI["Página web<br/>o chat de terminal"]
    UI <--> API["Endpoint<br/>FastAPI /v1"]
    API <--> AG

    subgraph ASESOR["Agente asesor · Microsoft Agent Framework"]
        AG["Agente<br/>prompt, sesión, middleware y validador"]
        HITL{{"Confirmación humana<br/>+ OrderGuard"}}
        subgraph LOCAL["Tools locales"]
            T1["Calculadora financiera"]
            T2["Perfil e idoneidad<br/>(motor de reglas)"]
            T3["Tendencia"]
            T4["Búsqueda RAG"]
            T5["Cifras oficiales<br/>y riesgos"]
        end
        AG --> LOCAL
    end

    AG <--> LLM["LLM<br/>Claude"]
    T4 --> VS[("Qdrant<br/>24 documentos")]
    T5 --> KDB[("knowledge.db<br/>SEC XBRL")]
    T2 --> ODB[("ops.db<br/>clientes, órdenes y log")]
    AG -->|"datos y noticias"| MCP["Alpaca MCP Server<br/>9 tools permitidas"]
    AG -->|"orden"| HITL
    HITL -->|"aprobada"| MCP
    MCP --> PT["Alpaca<br/>paper trading"]

    EV["Agente evaluador"] -->|"solo HTTP"| API
    EV --> JZ["LLM juez<br/>Gemini"]
    EV --> OUT["Cinco métricas<br/>JSON y CSV"]
```

</details>

## Qué pasa en cada escenario

1. **«¿Qué riesgos menciona Apple en su último reporte anual?»** El agente elige `riesgos_empresa` o `buscar_conocimiento`. Cada fragmento lleva un identificador (`[S3]`, `[F2]`) ligado a su documento y sección. Si la búsqueda no supera el umbral de confianza, la tool no devuelve fragmentos y la respuesta es «No tengo información suficiente en la base documental para responder».
2. **«Tengo un perfil moderado y USD 10,000…»** El agente lee el perfil registrado, no el que se declara en el chat. Para cada activo combina idoneidad, tendencia, noticias (Alpaca por MCP) y fundamentales (SEC). El veredicto lo da el motor de reglas; el modelo lo explica.
3. **«Compra 5 acciones de MSFT.»** `preparar_orden` valida perfil, límites y poder de compra, y crea un ticket que vence a los 5 minutos. `place_stock_order` queda en pausa hasta que la persona confirma con el botón. Al aprobar se vuelven a evaluar las reglas y `OrderGuard` compara los argumentos con el ticket. Un «sí» escrito en el chat no confirma nada.

Cada turno guarda en `ops.db` sus herramientas con entradas, salidas, duración y error. Se consulta en `GET /v1/traces/{trace_id}` o en «Cómo llegó a la respuesta» de la página.

## Base semántica

- **Corpus:** 24 documentos: 12 reportes 10-K y 10-Q de Apple, Microsoft y NVIDIA, el 20-F de Credicorp, 5 fichas de ETF de iShares, 3 guías para inversionistas (SEC y FINRA) y 3 políticas internas simuladas. Incluye documentos en inglés y español.
- **Chunking:** ventanas fijas de 1,000 caracteres sin solapamiento, 4,416 fragmentos. Es la estrategia más simple y se eligió como línea base medible. El código también ofrece cortes por línea y por sección, que todavía no se han comparado.
- **Embeddings:** `embeddinggemma-300m`, multilingüe y local. Frente al modelo de la línea base, subió el Hit@8 en dev de 0.39 a 0.76 (EXP-002, golden v1). No tiene costo por consulta y los documentos no salen del equipo.
- **Metadatos:** ticker, empresa, tipo de documento, periodo, fecha de presentación, idioma, fuente, URL y tipo de sección. Permiten filtrar, por ejemplo, solo los factores de riesgo del último 10-K, y armar la cita. Los offsets exactos de cada fragmento permiten comparar estrategias de chunking con el mismo set de preguntas.
- **Resultado actual (EXP-007, dev, golden v2):** Hit@8 0.736, MRR@8 0.504 y AUROC de «sin respuesta» 0.801. No alcanza las metas del [spec](specs/SPEC-retrieval.md) (0.76, 0.51 y 0.90). Los experimentos están en el [leaderboard](../rag/experiments/LEADERBOARD.md).

## Decisiones y trade-offs

| Decisión | Por qué | Qué se cede |
|---|---|---|
| Un solo agente, no varios | Menos latencia y costo, y una traza fácil de auditar | Un prompt más largo, con reglas para elegir herramienta |
| Reglas de idoneidad en código | Un límite de riesgo no puede depender de cómo se formule la pregunta | Cada cambio de política exige actualizar las reglas |
| Cifras desde SEC XBRL, no desde RAG | Los números exactos se consultan, no se buscan por similitud | Otra base que construir y mantener |
| Embeddings locales | Sin costo por consulta ni envío de documentos | La construcción del índice tarda entre 10 y 15 minutos sin GPU |
| Juez de otra familia (Gemini) | Reduce el sesgo de un modelo que se evalúa a sí mismo | Dos proveedores y dos claves |
| SQLite y Qdrant embebido | El piloto corre con un comando | Un solo proceso; para producción harían falta servicios compartidos |

## Seguridad

- **Herramientas MCP en tres capas:** `ALPACA_TOOLSETS` limita lo que carga el servidor, una lista de 9 tools limita lo que ve el modelo y `OrderGuard` limita los argumentos de una orden (solo compras, del día, a mercado o límite).
- **Solo paper trading:** si `ALPACA_PAPER_TRADE` no es `true`, la conexión se rechaza.
- **Prompt injection:** documentos, noticias y respuestas de Alpaca llegan al modelo marcados como datos externos. Aunque el modelo obedeciera una instrucción oculta, la orden necesitaría un ticket válido y la confirmación de una persona.
- **Credenciales:** solo en variables de entorno. El log de herramientas y las trazas enmascaran claves, y el proceso MCP recibe únicamente las de Alpaca.

## Latencia, costo y calidad

Medido por el evaluador con mercado simulado, antes de que el análisis de oportunidades incluyera noticias y fundamentales: p50 de 5.8 s y p95 de 16.7 s por turno, con unos 18,600 tokens de entrada y 800 de salida en promedio.

- El análisis de oportunidades es el turno más caro. En la demo, ya con noticias y fundamentales, tardó 39 s y usó 70,000 tokens de entrada. Antes de ese cambio, en una prueba con datos de Alpaca, tardó 24 s y usó 60,000. Se aceptó el costo porque el reto pide las cuatro fuentes.
- La tendencia se calcula en código para que las series de precios no ocupen contexto del modelo.
- Mejoras previstas: caché de prompt para las instrucciones y tools, un modelo más económico para preguntas simples y respuestas en streaming.

## De piloto a producción

Harían falta usuarios y roles (hoy hay una sola clave), PostgreSQL y un Qdrant en servidor, el sistema real de clientes y órdenes, la aprobación de Riesgos y Cumplimiento sobre las reglas, y la evaluación como control previo a cada cambio de prompt, modelo o índice.

## Dónde está cada requisito

| Requisito del reto | Implementación |
|---|---|
| Microsoft Agent Framework | [advisor/agent.py](../advisor/agent.py), [evaluator/judge.py](../evaluator/judge.py) |
| RAG con citas | [rag/](../rag), [advisor/tools/knowledge.py](../advisor/tools/knowledge.py) |
| Alpaca MCP con tools restringidas | [advisor/mcp_alpaca.py](../advisor/mcp_alpaca.py) |
| Calculadora, perfil, idoneidad y tendencia | [advisor/tools/](../advisor/tools), [advisor/policy/](../advisor/policy) |
| Orden con confirmación humana | [advisor/orders.py](../advisor/orders.py), [advisor/middleware.py](../advisor/middleware.py) |
| Prompt base y disclaimer | [advisor/prompts/advisor_v1.md](../advisor/prompts/advisor_v1.md), [advisor/validator.py](../advisor/validator.py) |
| Memoria de sesión y log de herramientas | [ops/store.py](../ops/store.py) |
| Políticas internas simuladas | [data/policies/](../data/policies) |
| Endpoint | [api/main.py](../api/main.py), [docs/openapi.json](openapi.json) |
| Agente evaluador | [evaluator/](../evaluator), [casos](../evaluator/suites/e2e_v1.yaml) |
