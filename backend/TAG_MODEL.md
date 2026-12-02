# Modelo de etiquetas de grabaciones (T05)

La preparación es offline y solo lee MusicBrainz. No cambia el catálogo ni afecta a la búsqueda de grabaciones sin etiquetas. El motor existente no queda conectado automáticamente: T06 debe integrar el contrato descrito abajo.

En `POST /api/recommendations` con `strategy: "tfidf_cosine"`, la semilla usa primero su vector publicado o sus etiquetas propias positivas del catálogo. Cuando carece de etiquetas propias, se consulta un álbum oficial asociado y luego un artista acreditado si las etiquetas del álbum no forman un vector. El catálogo local elige un álbum con etiquetas por ID interno y el primer artista etiquetado por orden de crédito. El respaldo público usa un álbum oficial de la respuesta y el artista principal. Los términos que no estén en el vocabulario no participan. Se recupera la IDF de la matriz publicada, por lo que los artefactos existentes sirven sin reconstrucción. Las candidatas se puntúan con sus etiquetas propias y las razones incluyen `tagSource` con tipo, MBID y nombre de la entidad usada para la semilla. `datasetVersion` identifica el corpus publicado, mientras que las etiquetas contextuales se leen del catálogo de la solicitud.

## Datos y versión

La unidad es `recording.gid`. Se usan exclusivamente nombres propios de `recording_tag` con `count > 0`, sin heredar etiquetas de artistas ni de álbumes. Se aplica Unicode NFKC, `casefold`, eliminación de espacios externos y colapso de espacios internos; se descartan nombres vacíos y se deduplican por grabación. Todas las etiquetas restantes tienen TF binaria 1; IDF suavizada `log((1 + N) / (1 + df)) + 1` y normalización L2. N cuenta grabaciones con etiquetas útiles. El vocabulario y las filas se ordenan para reproducir los valores; sin etiquetas útiles la grabación queda fuera de la matriz, no del catálogo.

Indicar explícitamente la versión del dump o de la replicación mediante `--dataset-version`. La tabla `musicbrainz.replication_control` permite consultar `current_schema_sequence`, `current_replication_sequence`, `last_replication_date`; registrar estos datos antes de cada operación y evitar actualizaciones de catálogo durante la preparación si se requiere que la etiqueta de versión coincida exactamente con el snapshot. La consulta y la construcción utilizan transacciones PostgreSQL `REPEATABLE READ READ ONLY`. La CLI usa `MUSICBRAINZ_DATABASE_URL` desde el entorno o `.env.local`, por medio de `app.config`; no imprimir la URL ni incluirla en informes.

## Medir cobertura

Desde `backend`, con el entorno virtual activado y capacidad disponible:

```powershell
python -m app.tag_model coverage --dataset-version "schema-31-replication-190043" --statement-timeout-ms 600000 > cobertura-tags.json
```

El informe incluye fecha UTC, identificador de snapshot, versión declarada, consultas SQL y conteos exactos de sus predicados: grabaciones totales, filas de `recording_tag`, grabaciones con al menos una etiqueta propia positiva no vacía, grabaciones restantes, filas con nombre vacío y artistas/release groups con alguna etiqueta positiva no vacía. Los conteos de artistas y release groups miden disponibilidad por entidad, no cuántas grabaciones podrían heredarlos. El predicado SQL de nombres vacíos cubre espacios ASCII; la normalización Python también cubre otros espacios Unicode, de modo que las cifras SQL de «útiles» pueden diferir ligeramente de las filas finales del modelo. El proceso limita `work_mem` a 4 MB y deshabilita paralelismo por consulta. Los `COUNT(DISTINCT ...)` pueden requerir escanear y ordenar muchas filas: programarlo fuera de horas de carga, ajustar el timeout y espacio temporal, y no confundir estimaciones del planificador con conteos exactos. Si alguna consulta excede el timeout no se genera un informe completo; repetir con recursos suficientes. El archivo generado debe mantenerse fuera de Git si contiene datos operativos no destinados a publicación.

**Estado de cobertura real:** pendiente de ejecución completa por recursos, no demostrada ni bloqueada por falta de acceso. El 2026-12-01 UTC había aproximadamente 0,76 GiB de RAM física libre con otros trabajos activos; no se lanzaron los conteos completos. Se validaron las seis consultas con `EXPLAIN` contra el esquema real. En la misma sesión, `replication_control` informó schema 31, secuencia 190043 y fecha de replicación 2026-10-26 23:00:51 UTC. Una muestra limitada sin orden de 2.000 filas positivas produjo 1.999 grabaciones y 5 etiquetas: no es aleatoria ni representativa y no mide cobertura global.

## Construir y publicar

```powershell
python -m app.tag_model build --dataset-version "schema-31-replication-190043" --output "C:\modelos-graphu\tags" --batch-size 5000 --shard-rows 10000
```

Usar una ruta externa al repositorio y reservar disco para el staging SQLite, el modelo nuevo y la versión anterior. La extracción usa un cursor de servidor y lotes; staging y mapa MBID/fila viven en SQLite, y la matriz CSR está dividida en shards. La RAM escala con el vocabulario y un shard, no con la matriz completa; el coste exacto de disco y tiempo para el catálogo completo aún no se ha medido. La transacción de lectura puede ser larga y conservar versiones antiguas en PostgreSQL; coordinarla con mantenimiento/replicación. Una construcción sin etiquetas válidas falla. El directorio `versions/<version>` contiene vocabulario, índice, shards y metadatos con hashes. Tras completar los archivos se reemplaza `active.json` atómicamente en el mismo sistema de archivos. Si falla la construcción anterior al cambio del puntero, la publicación anterior sigue activa; una versión terminada sin puntero puede quedar huérfana. Nunca borrar una versión que utilicen lectores activos. Tras actualizar el catálogo repetir la medición y la construcción con una versión nueva, validar antes de retirar versiones antiguas.

## Contrato para T06

```python
from app.tag_model import load_tag_model, TagModelError

model = load_tag_model(model_dir)  # None si todavía no existe active.json
if model is not None:
    publication_id = model.version
    metadata = model.metadata
    results = model.similar(seed_mbid, 20, exclude_mbids=seen_or_rejected)
    # results: [(candidate_mbid, cosine_score), ...]
    explanation = model.shared_tags(seed_mbid, results[0][0], limit=10) if results else []
```

El orden es score descendente y MBID ascendente en empate; se excluyen la semilla, las exclusiones y puntuaciones cero antes del límite. Una semilla sin vector devuelve `[]`; etiquetas compartidas se calculan localmente. Una publicación activa dañada o incompatible produce `TagModelError`, no se confunde con ausencia. Cargar captura una versión inmutable: recargar para observar el cambio de `active.json`. Cada invocación recorre y verifica shards desde disco, y cada semilla repite esa lectura; no existe `similar_many`. La memoria de candidatos está acotada por shard y límite, pero la latencia en un catálogo completo y la concurrencia de T06/T09 requieren medición antes de asumir uso interactivo.

En la muestra indicada: construir 0,304 s; leer y verificar 8 shards 0,034 s; una semilla 0,079 s; tres semillas secuenciales 0,151 s. Son medidas locales de una muestra sesgada, no extrapolables. Los resultados pueden variar con caché y carga.

## Verificación local

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_tag_model.py -q
```

Las pruebas usan fixtures y verifican alineación MBID/vector, TF-IDF independiente, normalización, exclusiones, vacíos, reproducibilidad entre shards y preservación de la versión activa ante una interrupción. La verificación real de cobertura completa continúa pendiente.
