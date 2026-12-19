# SPEC: api

| | |
|---|---|
| Módulo | `api` (depende de `advisor-agent` y `ops-store`) · ola 2, último |
| Convenciones | [CONVENTIONS.md](CONVENTIONS.md) |
| Estado | Borrador, requiere aprobación |

## Objective
Exponer el agente por HTTP con un contrato OpenAPI estable. La capa es delgada: valida, autentica y traduce; no contiene reglas de negocio.

**Usuarios:** el asesor (Swagger en `/docs`, o la página mínima) y el `evaluator`, que solo conoce este contrato. **Éxito:** los 3 escenarios se completan solo con HTTP.

## Rutas
| Ruta | Entrada → salida |
|---|---|
| `GET /health` | → estado de índice, `knowledge.db`, `ops.db`, Alpaca y modelo; `order_mode`. Sin autenticación y sin detalles sensibles |
| `POST /v1/sessions` | `{client_id}` → `201 {session_id, client_id}` |
| `POST /v1/chat` | `{session_id, message}` → `TurnResult` |
| `POST /v1/approvals/{request_id}` | `{session_id, approved: bool}` → `TurnResult` |
| `GET /v1/orders/{ticket_id}` | → orden, checks e historial de estados. Si está `accepted`, consulta a Alpaca y actualiza |
| `GET /v1/traces/{trace_id}` | → turno y tools con entradas y salidas (requisito de log) |
| `GET /v1/companies/{ticker}` · `POST /v1/search` | → ficha y fragmentos crudos, para depurar |

`TurnResult` es el modelo de [SPEC-advisor-agent](SPEC-advisor-agent.md).

## Errores
Formato único: `{"error": {"code", "message", "trace_id"?}}`, con `message` en español y sin trazas internas.

| HTTP | `code` | Cuándo |
|---|---|---|
| 401 | `unauthorized` | falta `X-API-Key` o es incorrecta |
| 404 | `not_found` | sesión, cliente, aprobación, orden, traza o ticker inexistente; también si la aprobación es de otra sesión |
| 409 | `approval_pending` | llega un mensaje con una orden por confirmar. Incluye el `request_id` |
| 409 | `already_decided` · `session_busy` | aprobación ya resuelta · otro turno en curso en la misma sesión |
| 410 | `approval_expired` | pasaron 5 minutos |
| 422 | `validation_error` | cuerpo inválido; mensaje vacío o de más de 4,000 caracteres |
| 502 / 504 | `model_error` · `turn_timeout` | falla del LLM · más de 90 s |

Un rechazo de negocio (compra no idónea, límite superado) es un `200`: es una respuesta del agente, no un error.

## Decisiones
- **La confirmación es un booleano en su propia ruta.** Un "ok, veremos" en el chat nunca confirma (Límites §5). Con una orden pendiente el chat responde 409, así que no hay ambigüedad. Si ya venció, el siguiente mensaje la descarta y continúa.
- **Un turno a la vez por sesión** y **un solo proceso** (`--workers 1`): Qdrant embebido y las aprobaciones en memoria lo exigen. Se documenta como límite del piloto.
- **Autenticación:** `X-API-Key` contra `ASESORIA_API_KEY`, con comparación en tiempo constante. Sin la clave configurada, el servicio no arranca. Escucha en `127.0.0.1`.
- **Arranque:** abre el índice, las bases y la conexión MCP una sola vez. Si Alpaca falla, arranca degradado y lo dice en `/health`.
- **Sin streaming:** no lo pide el reto y complica las aprobaciones.

## Página mínima (recortable)
Un solo HTML servido en `/`: elegir cliente, conversar, ver citas, y una tarjeta de orden con los checks, la cuenta regresiva y los botones **Confirmar** y **Rechazar**. No es requisito; hace legible el video. El contenido se inserta como texto, nunca como HTML. Se hace solo si la ola 3 ya está encaminada.

## Testing
Con `TestClient` y un `Advisor` falso, sin red.

| Test | Pasa si |
|---|---|
| Cada código de la tabla de errores | verde |
| Doble aprobación simultánea → una ejecución y un 409 | verde |
| Aprobar con el `session_id` de otra sesión → 404 y sin cambios | verde |
| Ninguna respuesta ni log contiene valores de claves | verde |
| `openapi.json` igual al versionado en `docs/openapi.json` | verde; cambiarlo es una decisión explícita |
| Los 3 escenarios por HTTP con LLM guionado y `dry_run` | verde |

## Boundaries
- **Siempre:** modelos Pydantic en entradas y salidas; `trace_id` en cada turno.
- **Preguntar primero:** romper el contrato; exponer el servicio fuera de la máquina.
- **Nunca:** lógica de idoneidad en la API; una ruta que envíe órdenes sin pasar por la aprobación.

## Success criteria
- [ ] `uv run uvicorn api.main:app` levanta y `/docs` permite completar los 3 escenarios.
- [ ] Tests de contrato en verde y `openapi.json` versionado.

## Open questions
- Ninguna.
