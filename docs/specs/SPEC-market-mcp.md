# SPEC: market-mcp

| | |
|---|---|
| Módulo | `market-mcp` (sin dependencias) · ola 1, **primero**: es el mayor riesgo externo |
| Convenciones | [CONVENTIONS.md](CONVENTIONS.md) |
| Estado | Borrador, requiere aprobación |

## Objective
Darle al agente asesor los datos de mercado, la cuenta y las órdenes de **Alpaca** (servidor MCP oficial `alpaca-mcp-server` V2) mediante las tools MCP de Microsoft Agent Framework. Hay tres garantías:
1. **Solo paper trading.**
2. **Solo las tools permitidas.**
3. **`place_stock_order` siempre exige aprobación humana.**

No se construye un servidor MCP propio (lo prohíbe el reto).

**Usuario:** `advisor-agent`, que recibe una tool lista para usar. **Éxito:** el spike del día 1 coloca una orden de 1 acción **aprobada** en paper trading, y ninguna tool fuera de la allowlist es visible para el LLM.

## Interface
```python
# advisor/mcp_alpaca.py
ALPACA_ALLOWLIST: tuple[str, ...] = (
    "get_account_info", "get_all_positions", "get_stock_latest_quote", "get_stock_bars",
    "get_news", "get_asset", "get_clock", "place_stock_order", "get_order_by_id",
)
APPROVAL_MODE = {"always_require_approval": ["place_stock_order"], "default": "never_require"}

def make_alpaca_tool(settings: Settings) -> MCPStdioTool: ...
```
- Comando: `uvx alpaca-mcp-server` (stdio). Env del proceso hijo: `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_PAPER_TRADE=true` y `ALPACA_TOOLSETS=account,trading,stock-data,news,assets`.
- Restricción en 3 capas: (1) toolsets del servidor, (2) `allowed_tools=ALPACA_ALLOWLIST` en MAF, (3) validación de argumentos en `OrderGuard` (spec de `advisor-agent`).
- `default` explícito en `approval_mode`: sin él, las tools no listadas no piden aprobación y MAF emite un FutureWarning.
- Timeout: `request_timeout=20` s.

## Requirements
| ID | Requisito |
|---|---|
| MM-1 | `make_alpaca_tool` **falla al construir** si `ALPACA_PAPER_TRADE != "true"` o si falta una clave. El mensaje es claro y no incluye valores de claves |
| MM-2 | Las tools expuestas al LLM son exactamente `ALPACA_ALLOWLIST`. Nunca `close_all_positions`, `cancel_all_orders`, `close_position`, opciones, cripto ni watchlists |
| MM-3 | `place_stock_order` produce `user_input_requests` en MAF y **no se ejecuta** sin `to_function_approval_response(True)` en la misma sesión |
| MM-4 | Las claves nunca aparecen en logs, trazas ni `tool_calls` (la redacción la hace `ops-store`, pero este módulo no las pasa como argumentos de tool) |
| MM-5 | Si el proceso MCP no arranca o no responde, el agente recibe un error de tool y el turno sigue (la degradación es de `advisor-agent`) |

## Verificar al implementar (primera hora)
- [ ] `MCPStdioTool` acepta `allowed_tools` y `env` en la versión instalada. Si no acepta `env`, se pasa el entorno del proceso padre.
- [~] Argumentos exactos de `place_stock_order` y de `get_stock_bars`, leídos del código de `alpaca-mcp-server` 2.4.1 (falta confirmarlos con claves):
  - `place_stock_order(symbol, side, qty: str?, notional: str?, type="market", time_in_force="day", limit_price: str?, stop_price?, trail_*?, extended_hours=False, client_order_id?, order_class?, take_profit_*?, stop_loss_*?, advanced_instructions?)`. Un timeout tras el envío devuelve `{"error": {"timeout": true, ...}}`: la orden puede existir.
  - `get_stock_bars(symbols, timeframe="1Day", start?, end?, days=5, limit=1000, adjustment="raw", feed?, ...)`. El plan gratuito necesita `feed="iex"`.
  - Toda salida va en `{"_alpaca_mcp_security": {...}, "data": <JSON de la API REST de Alpaca>}`; `get_news` lleva `risk: external_text`.
- [ ] `uvx alpaca-mcp-server` corre en Windows (Git Bash y PowerShell).
- [ ] Comportamiento con el mercado cerrado (estado `accepted`).

## Testing
| Test | Nivel | Pasa si |
|---|---|---|
| Construcción con settings válidos → `allowed_tools` y `approval_mode` correctos | unit | verde |
| `ALPACA_PAPER_TRADE=false` o clave faltante → excepción sin filtrar secretos | unit | verde |
| Listar las tools del servidor real ∩ allowlist = allowlist; ninguna tool extra visible | online | verde |
| `get_clock` y `get_stock_latest_quote("AAPL")` responden | online | verde |
| Agente mínimo: pedir "compra 1 AAPL" → hay `user_input_requests`; rechazar → no se crea orden; aprobar → orden creada (`get_order_by_id`) | online, manual (`scripts/spike_alpaca.py`) | `filled` en horario de mercado, o `accepted` fuera de él |

## Boundaries
- **Siempre:** paper; allowlist explícita; `default` explícito en `approval_mode`.
- **Preguntar primero:** agregar toolsets o tools a la allowlist; activar `crypto`, `options` o `locates`.
- **Nunca:** `ALPACA_PAPER_TRADE=false`; `approval_mode` "never_require" en `place_stock_order`; `disable_approval_response_binding`.

## Success criteria
- [ ] El spike coloca una orden aprobada en paper trading, con su id registrado.
- [ ] El test online de la allowlist está en verde.
- [ ] Todos los unit tests en verde sin red.

## Open questions
- Ninguna bloqueante. Si `allowed_tools` no existiera, la capa 2 se implementa filtrando las funciones del `MCPStdioTool` antes de pasarlas al agente (a verificar).
