# SPEC: api

| | |
|---|---|
| Módulo | `api` (depende de `advisor-agent` y `ops-store`) · ola 2, último |
| Convenciones | [CONVENTIONS.md](CONVENTIONS.md) |
| Estado | Aprobado el 2026-12-19 |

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
| `GET /v1/sessions?client_id=` · `GET /v1/sessions/{id}` | → conversaciones anteriores · turnos y orden por confirmar, para que recargar la página no pierda nada |

### Administración (agregado el 2026-12-20, a pedido)
| Ruta | Entrada → salida |
|---|---|
| `GET /v1/clients` · `GET /v1/clients/{id}` | → lista · ficha con cartera, cuestionarios y órdenes |
| `POST /v1/clients` | situación, cuestionario, efectivo y posiciones → `201`; el id `C###` lo asigna el servidor |
| `PUT /v1/clients/{id}` | situación declarada. No incluye el perfil |
| `POST /v1/clients/{id}/profiles` | `{score, questionnaire_date, no_loss_tolerance}` → nueva versión. El perfil sale del puntaje (Perfiles §3); nadie lo elige a mano |
| `PUT /v1/clients/{id}/portfolio` | cartera completa + `version` leída. Si la cartera cambió entretanto (p. ej. se ejecutó una orden) → `409 conflict` |
| `GET /v1/companies` · `PUT /v1/companies/{ticker}` | → catálogo · cambia sector, industria, nivel de riesgo y sustento en `config/assets.yaml` y reconstruye `knowledge.db`; si falla, deshace el cambio |

- **Nada se borra:** quitar una posición la deja en cantidad 0 y los cuestionarios anteriores se conservan. No hay ruta para eliminar clientes.
- **Agregar una empresa no es una edición:** requiere la ingesta (documentos, XBRL, índice).
- **Sin roles:** quien tiene la clave también administra. La situación declarada y la cartera no guardan historial de ediciones; hacerlo exige cambiar el esquema de `ops.db`.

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
| 409 · 503 | `conflict` · `rebuild_failed` | dato cambiado desde que se leyó · no se pudo reconstruir `knowledge.db` |
| 500 | `internal_error` | error no previsto, sin detalles |
| 502 / 504 | `model_error` · `turn_timeout` | falla del LLM · más de 90 s |

Un rechazo de negocio (compra no idónea, límite superado) es un `200`: es una respuesta del agente, no un error.

## Decisiones
- **La confirmación es un booleano en su propia ruta.** Un "ok, veremos" en el chat nunca confirma (Límites §5). Con una orden pendiente el chat responde 409, así que no hay ambigüedad. Si ya venció, el siguiente mensaje la descarta y continúa.
- **Un turno a la vez por sesión** y **un solo proceso** (`--workers 1`): Qdrant embebido y las aprobaciones en memoria lo exigen. Se documenta como límite del piloto.
- **Autenticación:** `X-API-Key` contra `ASESORIA_API_KEY`, con comparación en tiempo constante. Sin la clave configurada, el servicio no arranca. Escucha en `127.0.0.1`.
- **Arranque:** abre el índice, las bases y la conexión MCP una sola vez. Si Alpaca falla, arranca degradado y lo dice en `/health`.
- **Sin streaming:** no lo pide el reto y complica las aprobaciones.

## Página web
*(Ampliada el 2026-12-20: chat, clientes y empresas. `uv run python -m api` la levanta con mercado y órdenes simulados; sin `ASESORIA_API_KEY` crea una clave para esa ejecución y la entrega en el enlace.)*

Servida en `/`, sin dependencias ni compilación: elegir cliente, conversar, ver citas, y una tarjeta de orden con los checks, la cuenta regresiva y los botones **Confirmar** y **Rechazar**. El contenido se inserta como texto, nunca como HTML.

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
- [x] Tests de contrato en verde y `openapi.json` versionado.

## Open questions
- Ninguna.
