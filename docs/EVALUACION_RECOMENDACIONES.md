# Etapa 4 — Evaluación de recomendaciones

El módulo `backend/app/recommendation_evaluation.py` genera informes JSON con el protocolo `graphu-evaluation-v1`. Se ejecuta en un proceso separado del servicio. La comparación conserva los pesos y la estrategia predeterminada de GraphU.

## Historial observado

```powershell
cd backend
.\.venv\Scripts\python.exe -m app.recommendation_evaluation --k 10 history
```

Usa `DATABASE_URL` del entorno o de `.env.local`, en una transacción de solo lectura. El rango predeterminado cubre los últimos 30 días. Para fijar el periodo al repetir la evaluación, proporciona `--since` y `--until` en ISO 8601 con zona horaria. La cohorte y las interacciones se cortan antes de `until`.

- Agrupa solicitudes por modelo, versión y pesos registrados. Informa solicitudes fallidas, pendientes, sin datos y con resultados. La cobertura de solicitudes se calcula sobre las finalizadas.
- Incluye los primeros **K** resultados por solicitud. Cuenta una impresión por resultado y toma la última acción de voto registrada. Deshacer deja el resultado sin juicio. Los votos sin impresión se muestran aparte de las tasas de aprobación y cobertura de voto.
- La aprobación observada divide los «Me gusta» entre los votos explícitos sobre impresiones. La cobertura de voto divide dichos votos entre todas las impresiones. Un denominador vacío se representa con `null`.
- Un favorito de grabación vigente puede acreditarse a su última impresión previa en la cohorte si se creó dentro de los siete días siguientes. Los eventos de guardado en favorito y playlist se cuentan por separado y describen acciones. Los favoritos de artista se contabilizan como contexto. Los rechazos activos describen el estado al ejecutar el informe.
- Solo exporta agregados. El historial depende de las estrategias elegidas por cada usuario, los resultados que vio y la instrumentación activa cuando los vio. Antes de atribuir diferencias al algoritmo, hay que controlar esos factores.

## Comparación controlada

```powershell
cd backend
.\.venv\Scripts\python.exe -m app.recommendation_evaluation --k 10 benchmark --manifest evaluation/cases.json --repeats 2
```

Usa el catálogo y el modelo de etiquetas configurados en el backend. Compara la híbrida predeterminada, TF-IDF, PageRank, escuchas solas y cuatro configuraciones ponderadas. Los pesos se aplican solo al proceso de evaluación. Las solicitudes pasan por ASGI dentro de un proceso, con concurrencia 1, sin calentamiento previo y con el orden de variantes rotado. Cada variante recibe las mismas semillas y el mismo cupo. El manifiesto inicial usa tres conjuntos públicos que incluyen tanto grabaciones con etiquetas propias como el caso de etiquetas heredadas. También mide tres búsquedas representativas del flujo original.

| Medida | Definición |
|---|---|
| Cobertura por semilla | Proporción de semillas representadas en las recomendaciones de la tanda. |
| Llenado | Resultados devueltos divididos entre K, con cobertura y llenado reportados para respuestas exitosas. Los errores se cuentan por separado. |
| Diversidad | Proporción de artistas principales distintos por tanda y total de artistas y grabaciones distintos en la corrida. |
| Calidad | El campo `relevant` de cada caso contiene MBID juzgados relevantes y `irrelevant` contiene juicios negativos. `precision_at_k` se calcula solo si se devuelven K resultados y todos tienen juicio. Con juicios parciales se informan su cobertura y la fracción positiva entre las sugerencias juzgadas. |
| Latencia | Mediana y p95 por rango más próximo sobre todos los intentos, incluidos errores. El conteo bajo el objetivo exige una respuesta exitosa en menos de 3 s para búsqueda o de 5 s para recomendación. |
| Disponibilidad | Cuenta errores por código y estados por señal. Conserva versiones y pesos efectivos por intento para detectar comparaciones entre señales distintas de las configuradas. |

Guarda ambos JSON junto al manifiesto, la revisión del código y un registro del hardware y de los otros procesos con carga. El informe incluye huella del manifiesto, versión de Python, CPUs lógicas, tamaño estimado y estado de replicación del catálogo al inicio y al final. La primera petición puede incluir carga del modelo. Las cachés del proceso y del catálogo se comparten entre variantes. El ranking híbrido predeterminado puede variar entre repeticiones y los proveedores externos pueden cambiar su respuesta.

Para comparar relevancia, reúne en un conjunto común los resultados de todas las variantes, fija los criterios de juicio por semilla y califica sin mostrar el origen ni el puesto de cada resultado. Separa los casos usados para ajustar pesos de los casos reservados para la evaluación final. El manifiesto inicial permite reproducir una comparación técnica y deja la precisión como `null` hasta contar con juicios.

La latencia mide FastAPI y sus dependencias. Para verificar el objetivo del recorrido completo hay que repetir un conjunto representativo a través de Next.js, con los niveles de carga y estados de caché definidos para el despliegue.
