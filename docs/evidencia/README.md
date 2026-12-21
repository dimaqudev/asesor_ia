# Evidencia de ejecución

Los tres escenarios del reto en la página web, con Claude, la base documental completa y Alpaca por MCP en paper trading. Grabado el 21 de diciembre de 2026 a la 1:27 a. m. (Lima) con el cliente ficticio C002, de perfil moderado.

**[Ver el video (demo.mp4)](demo.mp4)**

La grabación es automática: [scripts/record_demo.py](../../scripts/record_demo.py) escribe las preguntas y pulsa el botón de confirmar en el lugar del usuario.

## 1. Riesgos de Apple, con citas

![Riesgos de Apple con citas a su 10-K](1-riesgos-apple.png)

## 2. Oportunidades entre MSFT, NVDA y un ETF de bonos

El agente combina idoneidad, tendencia, noticias y fundamentales. NVDA no es idónea para un perfil moderado.

![Análisis de oportunidades para el perfil moderado](2-oportunidades.png)

## 3. Compra de 5 acciones de MSFT

Primero se muestran el resumen y las 13 reglas evaluadas. La orden espera la confirmación:

![Orden por confirmar con sus reglas](3-orden-por-confirmar.png)

Tras confirmar, Alpaca recibe la orden:

![Orden confirmada y enviada a Alpaca](3-orden-confirmada.png)

El mercado estaba cerrado, así que Alpaca la aceptó y la dejó en cola para la apertura (9:30 a. m.). [orden.json](orden.json) guarda el estado que informa Alpaca. Para actualizarlo:

```
uv run python -m scripts.record_demo --estado
```

## Archivos

- [escenarios.json](escenarios.json): pregunta, respuesta, citas, herramientas con sus argumentos, duración y tokens de cada turno. Las salidas de las herramientas se omiten porque incluyen datos de la cuenta.
- [orden.json](orden.json): la orden según Alpaca. `client_order_id` es el ticket que validó el motor de reglas.
