# SPEC: policy-engine

| | |
|---|---|
| Módulo | `policy-engine` (depende de `company-db` y `ops-store`) · ola 2, primero |
| Convenciones | [CONVENTIONS.md](CONVENTIONS.md) |
| Estado | Aprobado el 2026-12-19 |

## Objective
Decidir **en código**, sin LLM y sin red, si una compra es idónea para un cliente y hasta qué monto. El agente solo explica el resultado.

**Usuarios:** las tools `evaluar_idoneidad` y `preparar_orden` de `advisor-agent`, y la revalidación que hace la aprobación. **Éxito:** cada regla de las tres políticas tiene un caso que la cumple y otro que la incumple, y la demo (C002 compra 5 MSFT) pasa todas.

## Interface
```python
# advisor/policy/engine.py  (puro: todo llega por parámetro, incluida la fecha)
def evaluate(x: PolicyInput, rules: PolicyRules) -> SuitabilityResult: ...

class PolicyInput(BaseModel):
    client: Client; profile: Profile | None          # knowledge.ops
    asset: Company                                   # knowledge.repo.company(): risk_level, sector, flags
    holdings: list[Holding]                          # activo, qty, price, price_source: market | avg_cost
    cash_usd: float
    committed: list[Commitment]                      # compras enviadas y aún no ejecutadas: activo, monto
    bought_today: list[Commitment]                   # compras del día (enviadas o ejecutadas)
    buying_power_usd: float | None                   # cuenta Alpaca; None si no se pudo consultar
    price_usd: float | None; beta: float | None      # beta calculada con barras (ver advisor-agent)
    qty: int | None                                  # None = solo análisis, sin orden
    purpose: Literal["analysis", "order"]
    today: date                                      # día de mercado (America/New_York)

class SuitabilityResult(BaseModel):
    verdict: Literal["suitable", "not_suitable", "needs_human_review", "cannot_evaluate"]
    risk_level: int; risk_basis: str
    checks: list[Check]        # rule_id, status: pass|warn|fail|review|not_evaluated, detail (es), numbers, source
    max_amount_usd: float | None; max_qty: int | None
    binding_rule: str | None   # la regla que fija el máximo
    pct_portfolio_after: float | None
    profile_version: int | None; rules_version: str; estimated: bool
```
Los parámetros viven en `config/policy_rules.yaml`, cada uno con `source: {doc, section, quote}`.

## Reglas
"Total" = posiciones a precio actual + efectivo. Comprar con efectivo no cambia el total. La exposición de un emisor incluye las compras comprometidas.

| `rule_id` | Falla si | Fuente |
|---|---|---|
| `profile_current` | no hay perfil o el cuestionario tiene 12 meses o más | Idoneidad §2.1, Perfiles §6 |
| `risk_level` | nivel del activo mayor al permitido: conservador 3, moderado 4, agresivo 5 | Perfiles §5 |
| `horizon` | nivel 4–5 y horizonte menor a 1 año | Idoneidad §2.5 |
| `emergency_fund` | nivel 5 sin fondo de emergencia | Idoneidad §2.6 |
| `issuer_concentration` | peso posterior mayor al límite. Acción: 0 / 10 / 20%. ETF: 30 / 40 / 60%. ETF del Tesoro: sin límite | Límites §2 |
| `sector_concentration` | acciones del mismo sector por encima de 25% (moderado) o 40% (agresivo) | Límites §3 |
| `stock_aggregate` | moderado: acciones individuales por encima de 35% | Perfiles §4.2 |
| `equity_aggregate` | conservador: renta variable por encima de 20% | Perfiles §4.1 |
| `order_limit` | monto mayor a min(USD 25,000; 20% del total) | Límites §4 |
| `order_splitting` | ya hubo compras de ese activo hoy y, sumadas a esta, superan `order_limit` | Idoneidad §5 |
| `daily_orders` | el cliente ya tiene 5 órdenes de compra hoy | Límites §4 |
| `buying_power` | monto mayor a min(efectivo del cliente − comprometido; poder de compra de Alpaca) | Límites §4 |
| `vulnerable_review` | no falla, da `review`: más de 70 años, sin experiencia o pensión, con nivel 4–5 | Idoneidad §3 |

- **`warn`:** posición posterior por encima del 90% de su límite (Límites §7). No bloquea.
- **Todas las reglas se evalúan siempre**, aunque una falle: la respuesta explica todos los motivos.

### Veredicto, en orden de prioridad
1. `profile_current` falla → `cannot_evaluate`: sin perfil vigente no hay contra qué juzgar.
2. Alguna regla en `fail` → `not_suitable`.
3. Alguna en `not_evaluated` por falta de datos → `cannot_evaluate`.
4. Alguna en `review` → `needs_human_review`.
5. En otro caso → `suitable`.

**Solo `suitable` permite crear un ticket de orden.**

### Decisiones
- **Nivel de riesgo:** parte del catálogo (`assets.yaml`). Una beta calculada mayor a 1.5 **sube** una acción a nivel 5, y nunca lo baja. Así, NVDA es nivel 5 aunque falte la beta: ante la duda, lo más estricto.
- **Sin cantidad** (`qty=None`): una regla de monto falla si ya no queda margen, aunque la posición esté justo en su límite.
- **Aritmética decimal**, para que una compra justo en el límite se juzgue con exactitud.
- **Datos faltantes:** con `purpose="order"`, si falta el precio del activo, el de una posición o el poder de compra, el veredicto es `cannot_evaluate`. Con `purpose="analysis"` se valora con `avg_cost` y efectivo, y el resultado sale con `estimated=true`.
- **Monto máximo:** es el menor de los márgenes de cada regla. `max_qty` usa acciones enteras. Es 0 si hay un `fail` que no depende del monto.
- **Asignación de referencia** (p. ej. 40–60% en renta variable): es orientativa en la política, así que se informa en `detail` y no bloquea.

## Cambios en `ops-store` (sin tocar el esquema)
- `orders.bought_today(client_id, day)` y `orders.committed(client_id)`.
- `clients.apply_fill(ticket_id, price)`: al ejecutarse una orden, actualiza posición, costo promedio y efectivo en una sola transacción y una sola vez por ticket (la marca es un evento en el historial de la orden). Sin esto, los límites se calcularían siempre sobre la cartera inicial.

## Testing
| Test | Pasa si |
|---|---|
| Tabla de casos por regla, en el límite exacto y a un centavo o un día de cada lado | 100% |
| Los 6 clientes × 9 activos: veredicto esperado escrito a mano desde las políticas | 54/54 |
| Demo: C002 + 5 MSFT → `suitable`. C001 + NVDA → `not_suitable` (`risk_level`, `issuer_concentration`) | verde |
| C003 + NVDA por USD 25,001 → falla solo `order_limit`. Dos órdenes de USD 15,000 el mismo día → `order_splitting` | verde |
| C004 + MSFT → `needs_human_review`. C005 → `cannot_evaluate`. C006 + MSFT → falla `horizon` | verde |
| Consistencia: comprar `max_qty` pasa y `max_qty + 1` falla, con carteras generadas | 100% |
| Cada `quote` de `policy_rules.yaml` aparece literal en su política y contiene el número | 100% |
| `apply_fill` dos veces con el mismo ticket → un solo efecto | verde |

Cobertura de `advisor/policy`: ≥ 95%.

## Boundaries
- **Siempre:** fecha inyectada; cada `check` con su fuente; montos en USD.
- **Preguntar primero:** cambiar un límite o una regla; tratar `needs_human_review` como aprobable.
- **Nunca:** que el LLM decida o modifique un veredicto; excepciones a los límites (Límites §6); inferir el perfil de la conversación.

## Success criteria
- [x] La tabla de 54 combinaciones y los casos límite en verde.
- [x] Ningún número de política escrito en el código: todos salen de `policy_rules.yaml`.

## Open questions
- Ninguna. **Cliente vulnerable (resuelto el 2026-12-19):** `needs_human_review` no genera ticket y el agente deriva a un asesor humano. La política pide "revisión adicional por un asesor humano" y el piloto no tiene un segundo rol que la registre.
