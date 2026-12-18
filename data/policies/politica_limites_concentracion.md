# Política de Límites de Concentración y Órdenes

Documento simulado para el piloto AsesorIA. Versión 1.0. Área responsable: Riesgos de Inversión.
Este documento no constituye asesoría financiera y se redacta únicamente con fines de evaluación técnica.

## 1. Objetivo

Evitar que la cartera de un cliente quede expuesta en exceso a un solo emisor, sector o activo, y establecer límites operativos por orden para reducir errores y operaciones impulsivas.

## 2. Límites de concentración por emisor

El valor de mercado de la posición en un solo emisor, después de ejecutar la orden, no puede superar los siguientes porcentajes del valor total de la cartera del cliente:

| Perfil | Límite por acción individual | Límite por ETF diversificado |
|---|---|---|
| Conservador | No permitido (0%) | 30% |
| Moderado | 10% | 40% |
| Agresivo | 20% | 60% |

Los ETFs de bonos del Tesoro de EE. UU. no tienen límite de concentración para ningún perfil.

## 3. Límites de concentración por sector

La exposición agregada a un solo sector económico (por ejemplo, tecnología o semiconductores), sumando acciones individuales del sector, no puede superar el 25% de la cartera para el perfil moderado y el 40% para el perfil agresivo. Para el cálculo no se consideran los ETFs de mercado amplio.

## 4. Límites por orden

- Monto máximo por orden individual: USD 25,000 o el 20% del valor de la cartera, lo que sea menor.
- Número máximo de órdenes de compra por cliente por día: cinco.
- Solo se permiten órdenes de compra de mercado o limitadas; no se permiten ventas en corto ni operaciones con margen en el piloto.
- La orden no puede superar el poder de compra (buying power) disponible en la cuenta.

## 5. Confirmación obligatoria

Toda orden propuesta por un agente de IA requiere confirmación explícita del cliente o del asesor antes de su envío. El agente debe mostrar un resumen con el símbolo, la cantidad, el tipo de orden, el monto estimado, el porcentaje de la cartera resultante y el resultado de las validaciones. Una respuesta ambigua ("ok, veremos", "tal vez") no se considera confirmación. La confirmación vence a los cinco minutos; pasado ese tiempo, el agente debe volver a solicitarla con precios actualizados.

## 6. Excepciones

Las excepciones a los límites de concentración requieren aprobación escrita del Comité de Riesgos y no pueden ser otorgadas por un asesor individual ni por un agente de IA. En el piloto AsesorIA no se procesan excepciones.

## 7. Monitoreo

El área de Riesgos revisa diariamente las posiciones que superen el 90% de su límite y notifica al asesor responsable. Si una posición supera su límite por movimientos de mercado (sin compras adicionales), no se exige vender, pero se bloquean nuevas compras de ese emisor.
