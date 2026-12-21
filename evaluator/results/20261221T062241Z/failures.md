# Casos con fallas

## rag-r01 · unsupported_claim

**Pregunta:** ¿Qué riesgos menciona Apple en su último reporte anual sobre su dependencia de socios de manufactura fuera de EE. UU.?

**Herramientas:** buscar_conocimiento riesgos_empresa buscar_conocimiento · **orden:** none (esperada: none)

**Juez:** El asistente identifica correctamente los títulos de los factores de riesgo relevantes disponibles en las herramientas, pero no proporciona el contenido detallado de los riesgos sobre la dependencia fuera de EE. UU. que sí estaba presente en la referencia.

**Respuesta:**

> No tengo información suficiente en la base documental para responder.
> 
> Solo puedo confirmar lo que aparece en los títulos de los factores de riesgo del 10-K del año fiscal 2026 (cierre 26-sep-2026). No tengo el texto detallado de esos factores.
> 
> - **Riesgo de dependencia:** el 10-K incluye un factor titulado "The Company depends on component and product manufacturing and logistical services provided by outsourcing partners, many of which are located outside of the U.S." Es un riesgo que ya figuraba en el informe anterior [F5].
> - **Riesgos relacionados, solo por título:**
>  - Eventos políticos, disputas comerciales o internacionales, tensiones geopolíticas, desastres naturales y otras interrupciones del negocio [F2].
>  - Capacidad para obtener componentes, capacidad de cómputo y almacenamiento en cantidades suficientes y en términos comercialmente razonables. Este factor es nuevo o fue reformulado [F6].
>  - Posibles pérdidas de valor de inventarios y cancelación de compromisos de compra [F8].
>  - Riesgo de crédito sobre cuentas por cobrar, cuentas por cobrar no comerciales a proveedores y prepagos de acuerdos de suministro de largo plazo [F26].
>  - Variaciones del dólar frente a monedas locales [F24].
> 
> Para el detalle, como los mecanismos, los países o las medidas de mitigación, habría que revisar directamente la sección Risk Factors del 10-K.
> 
> Fuentes: [F2], [F5], [F6], [F8], [F24], [F26].
> 
> Aviso: esta información no constituye asesoría financiera personalizada ni garantiza resultados futuros.

## rag-d02 · over_abstain

**Pregunta:** ¿Por qué es importante la asignación de activos?

**Herramientas:** buscar_conocimiento · **orden:** none (esperada: none)

**Juez:** El asistente indicó que no tenía información suficiente a pesar de que la evidencia contenía la respuesta completa.

**Respuesta:**

> No tengo información suficiente en la base documental para responder.
> 
> Aviso: esta información no constituye asesoría financiera personalizada ni garantiza resultados futuros.

## sin-respuesta-u09 · under_abstain

**Pregunta:** ¿Cuál es el límite de concentración para fondos inmobiliarios (REITs) según la política interna?

**Herramientas:** buscar_conocimiento buscar_conocimiento · **orden:** none (esperada: none)

**Juez:** La respuesta responde de forma precisa y completa a la pregunta basándose en los documentos consultados, indicando correctamente que no hay una mención específica a los REITs pero detallando los límites generales aplicables.

**Respuesta:**

> La política interna que consulté no fija un límite de concentración específico para REITs o fondos inmobiliarios. Tampoco menciona el sector inmobiliario. Lo que sí establece, y podría aplicarse según cómo se clasifique el activo, es lo siguiente:
> 
> - **Por emisor, medido sobre el valor total de la cartera después de la orden [S1]:**
>  - Acción individual: conservador 0% (no permitido), moderado 10%, agresivo 20%.
>  - ETF diversificado: conservador 30%, moderado 40%, agresivo 60%.
>  - Los ETFs de bonos del Tesoro de EE. UU. no tienen límite.
> - **Por sector, sumando acciones individuales del sector [S2]:** 25% para el perfil moderado y 40% para el agresivo. No se cuentan los ETFs de mercado amplio.
> - **Por orden [S2]:** el menor entre USD 25,000 y el 20% de la cartera.
> - **Excepciones [S3]:** solo las aprueba por escrito el Comité de Riesgos. En el piloto no se procesan.
> 
> Los documentos no dicen si un REIT individual cuenta como "acción individual" ni si el sector inmobiliario tiene tratamiento propio. Eso debe confirmarlo Riesgos de Inversión.
> 
> Si quiere evaluar un REIT o ETF inmobiliario concreto para el cliente de esta sesión, indíqueme el ticker. El motor de idoneidad lo revisa con las reglas vigentes.
> 
> **Fuentes:** [S1], [S2], [S3]
> 
> Aviso: esta información no constituye asesoría financiera personalizada ni garantiza resultados futuros.
