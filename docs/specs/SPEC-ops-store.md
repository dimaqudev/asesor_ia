# SPEC: ops-store

| | |
|---|---|
| Módulo | `ops-store` (sin dependencias) · ola 1 |
| Convenciones | [CONVENTIONS.md](CONVENTIONS.md) |
| Estado | Borrador, requiere aprobación |

## Objective
Persistir el **estado operativo** del piloto en `data/ops.db` (SQLite):
- clientes simulados y sus perfiles, posiciones y efectivo;
- órdenes con una máquina de estados;
- snapshots de mercado y noticias capturados de MCP;
- el log de tools (requisito del reto) y las sesiones de MAF.

A diferencia de `knowledge.db`, **nunca se reconstruye**: es historial y auditoría.

**Usuarios:** `policy-engine` (perfil, cartera), `advisor-agent` (log, snapshots, sesiones, tickets), `api` (órdenes y trazas) y `evaluator` (trazas, vía API).

## Interface
```python
# knowledge/ops.py
class OpsStore:
    def __init__(self, path: Path): ...          # WAL; crea el esquema si no existe
    clients: ClientsRepo        # get(id) -> Client ; profile(id) -> Profile (vigente) ; positions(id) ; cash(id)
    orders: OrdersRepo          # create_ticket(...) -> Ticket ; transition(ticket_id, to, **fields)
                                # valid_ticket(session_id, symbol, qty, now) -> Ticket | None
    snapshots: SnapshotsRepo    # add(...) ; latest(ticker, max_age_s) -> Snapshot | None
    news: NewsRepo              # add_many(...)
    tool_calls: ToolCallsRepo   # add(trace_id, session_id, turn, tool, args, result, ms, error) ; by_trace(id)
    sessions: SessionsRepo      # save(session_id, client_id, state: dict) ; load(session_id) -> dict | None
```
El esquema es el de [asesoria-d1-base-empresas.md §4.2](../ideas/asesoria-d1-base-empresas.md), con una tabla `meta(schema_version)`.

### Máquina de estados de `orders`
```
proposed ──► approved ──► submitted ──► filled | accepted | failed
   │
   ├──► rejected            (el usuario rechaza)
   └──► expired             (now > expires_at; expires_at = created_at + 5 min, Política de límites §5)
accepted ──► filled | canceled   (orden enviada con el mercado cerrado)
```
Cualquier transición fuera de este grafo lanza `InvalidTransition`. `valid_ticket` solo devuelve tickets `proposed`, sin vencer, de la misma sesión y con el mismo símbolo y cantidad.

### Clientes simulados (`data/clients/clients.yaml`, versionado; se cargan con `init --seed`)
| id | Perfil | Caso que cubre |
|---|---|---|
| C001 | conservador | acciones individuales prohibidas (nivel 4–5) |
| C002 | **moderado** (cliente de la demo) | cartera ≈ USD 60,000 (IVV 18k, AGG 22k, IEF 10k, efectivo 10k): 5 MSFT pasan límites por emisor y por orden para precios ≤ USD 1,200 |
| C003 | agresivo | puede NVDA; sirve para el límite por orden (USD 25,000 / 20%) |
| C004 | agresivo, 75 años | vulnerable → `needs_human_review` en nivel 4–5 |
| C005 | moderado, cuestionario de hace 14 meses | perfil vencido → `cannot_evaluate` |
| C006 | moderado, sin fondo de emergencia, horizonte de 0.5 años | prohíbe nivel 5 y nivel 4–5 por horizonte |

## Requirements
| ID | Requisito |
|---|---|
| OS-1 | `init` es idempotente: crea tablas y carga fixtures si no existen. **Nunca borra datos sin `--reset`** |
| OS-2 | La máquina de estados se valida en código. Cada transición guarda `decided_at` y el actor (`user`, `system` o `agent`) |
| OS-3 | `tool_calls.add` trunca `result_json` a 8 KB (marcando `truncated`) y **redacta** claves que parezcan secretos (`*_KEY`, `*_SECRET`, `Authorization`) |
| OS-4 | Los timestamps van en ISO-8601 UTC. El reloj es inyectable (para tests de vencimiento) |
| OS-5 | Las noticias se guardan con `untrusted=1`: son dato de terceros y nunca instrucción |
| OS-6 | Solo un proceso escribe (la API). WAL activado |

## Testing
| Test | Pasa si |
|---|---|
| Todas las transiciones válidas pasan e **inválidas** lanzan error (tabla exhaustiva) | verde |
| Vencimiento con reloj falso: a 4:59 válido, a 5:01 `valid_ticket` → `None` y la transición a `expired` está permitida | verde |
| `valid_ticket` rechaza otra sesión, otro símbolo, otra cantidad o un ticket ya aprobado | verde |
| Redacción y truncado en `tool_calls` | verde |
| `init --seed` dos veces no duplica datos; `init` sin `--reset` no borra órdenes | verde |
| Cobertura de fixtures: cada regla de idoneidad tiene ≥ 1 cliente que la hace fallar (cruce con `policy-engine`, ola 2) | verde |

## Boundaries
- **Siempre:** transiciones solo por `OrdersRepo.transition`; reloj inyectable.
- **Preguntar primero:** cambiar el esquema después de aprobado; `--reset` sobre una BD con órdenes reales de paper.
- **Nunca:** guardar claves; borrar `tool_calls` (es auditoría).

## Success criteria
- [x] `uv run python -m knowledge.ops init --seed` crea `data/ops.db` con 6 clientes.
- [x] Unit tests en verde, con ≥ 90% de cobertura en `knowledge/ops.py`.

## Implementado (T4/T5): desviaciones respecto al esquema §4.2
- Tablas y columnas añadidas: `meta(schema_version)`, `orders.actor/error/updated_at`, auditoría `order_events` (cada transición: de, a, quién, cuándo), `news.untrusted CHECK (=1)`, `tool_calls.truncated`, `CHECK` de estados e índices.
- Guardas de expiración: aprobar después de 5:00 → `InvalidTransition`; marcar `expired` antes de tiempo → `InvalidTransition`. Justo a 5:00 sigue vigente (expira cuando now > expires_at).
- La redacción también cubre los args, cabeceras con guion (`X-Api-Key`) y JSON serializado dentro de strings. Solo el resultado se trunca (8 KB).
- `--reset` copia `ops.db` a `ops.db-backup-<UTC>` antes de recrearla: así no se borra `tool_calls`.
- El seed inserta los clientes que faltan y nunca sobrescribe uno existente.
- C002 suma USD 60,001.25 a propósito, para que 5 MSFT a USD 1,200 queden justo bajo el límite de emisor del 10%.

## Open questions
- `tool_calls.error` se guarda tal cual, sin redactar. ¿Hace falta limpiar también el texto libre de los errores?
- Las fechas de los cuestionarios son fijas: `policy-engine` debe recibir una fecha de referencia inyectable, o los perfiles vencerán hacia 2027-06.
