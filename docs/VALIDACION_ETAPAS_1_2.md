# Validación integrada de etapas 1 y 2 — T09

Primera ejecución: 1 de diciembre de 2026. Estado al 2 de diciembre: **T09 sigue parcial**. La evaluación comparativa posterior tiene su propio [protocolo](EVALUACION_RECOMENDACIONES.md).

## Evidencia de persistencia e integridad

Se inició PostgreSQL 18.6 nativo en un clúster temporal propio, con escucha solo en `127.0.0.1`, `shared_buffers=16MB`, y sin utilizar las instancias habituales. Se desplegaron las ocho migraciones en bases nuevas. La URL de migración usó `schema=public`: la migración histórica mueve `public.User` al esquema `app`. Un primer intento con `schema=app` falló porque buscaba esa tabla en `public`; se usó una base nueva para la ejecución válida. El clúster fue detenido y su directorio temporal propio eliminado al finalizar.

Con `DATABASE_URL` y `TEST_DATABASE_URL` establecidos solo en el proceso hacia esa base migrada, pasaron **30 pruebas**: 17 del ciclo T06, 9 del ciclo PageRank T07, 3 de atribución a playlists y 1 del ciclo transaccional de playlists. Otras **4 pruebas** de aislamiento y concurrencia de playlists pasaron en otra base del mismo clúster, con el puerto y nombre que exige su protección explícita. Las rutas usan autenticación simulada y respuestas del motor simuladas: la persistencia y transacciones sí utilizan PostgreSQL real, pero esto no prueba Clerk ni una petición integral al catálogo.

Las pruebas de PageRank verifican modelo y versión, hash del subgrafo en la respuesta persistida, huella de solicitud, camino dirigido y procedencia en la evidencia del resultado; repetición idempotente y conflicto; exclusiones de grabación, artista y versión; `DISLIKE`, aislamiento entre usuarios y deshacer; error y reintento sin resultados parciales. `no_candidates` vacío queda como `INSUFFICIENT_DATA`; el fixture de respuesta `search_limit` vacío queda como `COMPLETED`, conserva el diagnóstico y no se confunde con ausencia definitiva. Un error del motor queda `FAILED`. La prueba de estos estados es del contrato BFF/persistencia, no una afirmación de frecuencia en el catálogo real.

La suite Python completa produjo **427 pruebas y 5 subpruebas aprobadas** (61,93 s); hubo una advertencia de deprecación del cliente de pruebas Starlette/httpx. Dentro de ella, las pruebas del grafo inyectan `QueryCanceled` y desconexión tanto antes como después de llenar el cupo: solo conservan la tanda ya verificada si el cupo está completo; si falta llenarlo responden error recuperable. La misma suite verifica la reversión de la transacción del catálogo y el diagnóstico `search_limit` para semillas pendientes. Estas pruebas usan catálogo simulado.

La suite TypeScript sin conexión a base terminó con **523 pruebas aprobadas y 75 omitidas** en 42,81 s; las integraciones de base se ejecutaron por separado como se indicó arriba, no se consideran aprobadas por esa ejecución general. El primer recorrido detectó tres fixtures que solicitaban TF-IDF sin declarar esa estrategia en su respuesta simulada; se corrigieron las fixtures y la repetición completa pasó. `npx tsc --noEmit` y ESLint sobre la prueba de persistencia añadida también pasaron. No se ejecutó `next build` en esta validación por la presión de memoria observada.

## Cómo reproducir

1. Crear un clúster PostgreSQL 18 desechable en un directorio propio, restringirlo a `127.0.0.1` y escoger un puerto libre. Crear una base vacía y asignar `DATABASE_URL` y `TEST_DATABASE_URL` **solo al proceso de prueba**, usando `schema=public`. No apuntar a la base habitual.
2. Desde la raíz ejecutar `npx prisma migrate deploy` y después:

   ```powershell
   npx vitest run tests/t07-graph-pagerank-lifecycle.integration.test.ts tests/t06-recommendation-lifecycle.integration.test.ts tests/playlist-attribution.integration.test.ts tests/playlist-transactions.integration.test.ts --maxWorkers=1
   backend/.venv/Scripts/python.exe -m pytest backend/tests -q
   npx vitest run --maxWorkers=1
   ```

3. `tests/playlist-isolation-extra.integration.test.ts` requiere además `TEST_PLAYLIST_ISOLATED_DATABASE_URL` apuntando exactamente a `127.0.0.1:55448/t04test`; crear y migrar esa base **solo en un clúster desechable propio** tras verificar que el puerto esté libre. Ejecutar el archivo con Vitest y detener y borrar únicamente el clúster creado para la prueba.

## Rendimiento y cobertura: abiertos

RNF-01 exige búsquedas comunes menores de 3 s y RNF-02 recomendaciones iniciales menores de 5 s con datos preprocesados. **Ninguno está verificado**: no se obtuvo distribución de latencias, carga, concurrencia ni caché fría/caliente sobre un catálogo disponible. No extrapolar los tiempos de pruebas ni la muestra de T05. Tampoco se completaron el conteo exacto de cobertura ni la construcción/publicación completa TF-IDF. El procedimiento, snapshot y límites están en [TAG_MODEL.md](../backend/TAG_MODEL.md); cualquier medición debe registrar nuevamente la versión de replicación y usar transacciones de solo lectura, salida fuera del repositorio y datos completos. Registrar por separado búsqueda, TF-IDF y grafo, tamaño y composición de muestras, cálculos percentiles, errores, hardware, carga, concurrencia y estado de caché.

Durante esta ejecución: AMD Ryzen 5 7640HS, 12 procesadores lógicos, aproximadamente 15,19 GiB de RAM física total, 0,40–0,87 GiB física libre observada y 14,9–15,4 GiB de memoria virtual libre; aproximadamente 120,9 GiB libres en C:. Había otros procesos activos, por lo que la carga no estaba controlada. El catálogo en 5434 no escuchaba, Docker no tenía daemon disponible y las distribuciones WSL estaban detenidas. No se arrancó Docker con memoria física tan limitada ni visibilidad de los servicios existentes que pudiera reactivar. No se crearon índices ni se escribió en MusicBrainz.

## Recorridos de navegador: abiertos

La pestaña existente de la ficha fue recuperada sin estado de sesión y terminó en error de carga; no había servicio escuchando en 3000 o 3012. No se verificaron autenticación Clerk real, dos cuentas, navegación con teclado en playlists, favoritos/manuales, deshacer, fichas ni explorador en escritorio y móvil. Las pruebas de componentes y de rutas con fixtures no sustituyen esos recorridos. Repetir el procedimiento de [GRAPH_MODEL.md](../backend/GRAPH_MODEL.md) T08 con servicios y cuentas de prueba aislados, incluida expansión, estados de error/truncamiento, selección por teclado y anchos móvil y escritorio.

Quedan abiertos la evidencia de cobertura real, publicación completa TF-IDF, distribuciones RNF-01/RNF-02 y recorridos integrados autenticados. Hasta entonces no se puede afirmar que todos los criterios de T09 ni la usabilidad completa de ambas etapas estén verificados.

## Verificación posterior con Docker activo

- El catálogo local respondió con MusicBrainz schema 31, replicación 190043. El conteo de solo lectura registró 40 721 407 grabaciones totales y 2 362 158 con etiquetas propias utilizables (5,80 %), a partir de 7 379 797 filas de etiquetas. El informe de cobertura se guardó fuera del repositorio.
- Se construyó y publicó TF-IDF con las 2 362 158 grabaciones y 237 fragmentos. La versión publicada localmente es 20261201T172525.803841Z-ba621c9c11da. Se configuró GRAPHU_TAG_MODEL_DIR en el entorno local de GraphU.
- FastAPI devolvió cinco resultados de PageRank en 3,55 s con «15 Step» de Radiohead como semilla. La misma semilla produjo cinco recomendaciones TF-IDF en 13,12 s en la primera petición y 6,75 s en la segunda. Fueron peticiones secuenciales al servicio local con una sola semilla y límite de cinco resultados. No se controlaron caché del sistema ni concurrencia. Las dos muestras TF-IDF superaron el objetivo de 5 s. La misma solicitud a través de Next.js también devolvió cinco resultados, en 9,94 s.
- La búsqueda de artistas devolvió resultados del catálogo local en una consulta directa de 0,77 s. En navegador se comprobó la búsqueda de grabaciones con resultados de «Reckoner» y el origen MusicBrainz local. También respondió la expansión de una grabación a través del BFF.
- Se aplicó la migración pendiente de idempotencia a la base local de desarrollo y se verificó que las ocho migraciones estén aplicadas. No se escribió en MusicBrainz. La cobertura y construcción TF-IDF ya están verificadas para este snapshot. Faltan las distribuciones de rendimiento y el recorrido autenticado de dos cuentas.

El usuario autorizó continuar con la etapa 3 sin ejecutar la prueba pendiente de rendimiento de T09. Se conservan los resultados observados y el estado parcial de la validación.

## Verificación autenticada con una cuenta · 2 de diciembre de 2026

- Next.js local y FastAPI conectados al PostgreSQL de GraphU y al catálogo local de MusicBrainz. La sesión real de Clerk abrió Perfil y accedió a las preferencias con HTTP 200. Un visitante sin sesión obtuvo HTTP 401 al consultar el feedback de una tanda privada.
- En una pestaña de prueba se inició una tanda manual desde Mi lista con «Angie (i’ve been lost)» y «She’s On My Mind». La Híbrida generó diez resultados y abrió el grafo. Se marcó un resultado sin voto previo con «No me interesa». La tarjeta y el grafo reflejaron el rechazo.
- Otra solicitud manual autenticada con las mismas semillas devolvió diez recomendaciones y excluyó el resultado rechazado. La consulta de solo lectura a PostgreSQL confirmó que el MBID estaba en los rechazos enviados al motor. Al pulsar de nuevo para deshacer, se limpió el voto y una tercera tanda manual completada ya no envió ese MBID como rechazo. Esto restablece su elegibilidad dentro del ranking.
- La solicitud autenticada desde favoritos resolvió seis semillas de favoritos de grabación y artista y devolvió cinco recomendaciones. PageRank generó diez resultados. En el navegador de escritorio a 1280 × 720 se abrió el subgrafo de la tanda, se vieron caminos, enlaces a fichas y el lienzo visual, y al cargar vecinos de un nodo ya cubierto se informó «Se añadieron 0 relaciones nuevas».
- En esta pasada Clerk solo mostraba una sesión activa y la pantalla bloqueada impedía cambiar el viewport.

## Dos cuentas, móvil y playlists · verificación posterior

- Con dos cuentas reales de Clerk en perfiles de navegador separados, ambas obtuvieron los mismos cinco resultados iniciales de PageRank con las mismas semillas. Se eligió una grabación sin voto previo en ninguna cuenta.
- Después de marcar «No me interesa» en la primera cuenta, una tanda manual nueva omitió esa grabación. La segunda cuenta conservó el voto vacío y su propia tanda manual siguió mostrando la grabación. Al deshacer el voto en la primera, su estado volvió a vacío y su siguiente tanda volvió a incluir la grabación.
- Cada cuenta recibió HTTP 404 al consultar el feedback privado de la tanda de la otra. La primera cuenta también recibió HTTP 404 al abrir la playlist temporal de la segunda. La prueba compara sesiones distintas. No se cambió la identidad en la misma pestaña.
- Con la segunda cuenta, a 400 × 800, se buscó «15 Step», se generó una tanda de PageRank y se abrió el grafo de relaciones. Se verificaron lienzo, camino textual, enlaces a fichas y expansión de un nodo ya cubierto. La expansión informó cero relaciones nuevas y la página se mantuvo dentro del ancho disponible.
- Una playlist temporal de la segunda cuenta recibió dos pistas. «Bajar 15 Step» cambió el orden desde la interfaz. El usuario recorrió la vista con Tab y activó «Subir 15 Step» con Enter. Tras recargar, la API devolvió «15 Step» en la primera posición y «She’s On My Mind» en la segunda. PostgreSQL confirmó ese orden en la versión 5 de la playlist.
- Tras comprobar el orden, se retiró la playlist temporal con sus dos pistas de prueba. La API devolvió HTTP 404 para esa lista y HTTP 200 para el listado, que ya no incluía la playlist de prueba.
