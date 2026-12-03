# Recomendaciones por relaciones MusicBrainz

`graph_pagerank` usa exclusivamente el catálogo PostgreSQL local, con fuente y DSN fijados durante toda la petición. La lectura de relaciones, identidades, contenido explícito y metadatos se hace en una transacción de solo lectura `REPEATABLE READ`. El motor mantiene la fuente fijada durante la solicitud. Si una consulta del diagnóstico adicional falla después de completar el cupo, la transacción de lectura se revierte y la tanda ya verificada se conserva con search_limit para las semillas pendientes. Si falla una consulta necesaria para completar la tanda, el error es recuperable. Las exclusiones, incluidos los rechazos persistentes, se resuelven por identidad canónica en esa misma fuente antes de calcular candidatos.

## Vocabulario y modelo v1

La configuración ejecutable está en `app/graph_recommendations.py` y su versión es `musicbrainz-relations-pagerank-v1`. Los identificadores de nodo son `recording:<MBID>` y `artist:<MBID>`. Todos los MBID son canónicos. Cada arista tiene ID estable `tipo:origen:destino` y peso positivo:

| Tipo | Dirección | Peso | Procedencia |
| --- | --- | --- | --- |
| `credited_artist` | recording → artist | 1 | La grabación acredita al artista mediante `artist_credit_name`. |
| `artist_recording` | artist → recording | 1 | Inversa derivada del mismo crédito observado. |
| `collaboration` | artist entity0 → artist entity1 | 0.7 | `l_artist_artist` con tipo `collaboration`. |
| `collaboration_reverse` | artist entity1 → artist entity0 | 0.7 | Inversa derivada de esa relación. |
| `member_of_band` | artist entity0 → artist entity1 | 0.7 | `l_artist_artist` con tipo `member of band`. |
| `member_of_band_reverse` | artist entity1 → artist entity0 | 0.7 | Inversa derivada de esa relación. |

La fuente puede contener varios tipos de afirmación entre los mismos nodos. Se conservan las aristas tipadas y PageRank suma sus pesos para la transición entre ese par; el camino ilustrativo elige el primer tipo en orden estable. El vocabulario permite descubrir grabaciones de artistas acreditados y, dentro de la profundidad disponible, de artistas relacionados. No presupone cobertura determinada de esas relaciones en un catálogo concreto.

El adaptador `musicbrainz_graph.neighbors(dsn, node, limit=...)` es una frontera reutilizable de solo lectura para un nodo tipado. Devuelve hasta 100 vecinos y un indicador de omisión. Para artistas reparte primero el cupo entre tipos antes de ordenar; el recorrido BFS ordena raíces y vecinos y limita a profundidad 3, 300 nodos y 800 aristas. Cualquier omisión por vecinos, profundidad, nodos o aristas activa `truncated`. Cada consulta está sujeta al timeout del catálogo y el recorrido a un plazo total de 35 segundos entre consultas; si vence antes de completar el cupo, se devuelve un fallo recuperable. Si vence durante el diagnóstico adicional con el cupo lleno, se conservan los resultados verificados y se señala search_limit en las semillas pendientes con candidatos sin revisar. El campo truncated describe el recorte del subgrafo. Estos presupuestos acotan el trabajo y su latencia bajo carga queda pendiente de medición.

## Cálculo y explicación

NetworkX calcula PageRank dirigido con `alpha=0.85`, `max_iter=100`, `tol=1e-6` y pesos por arista. La personalización es uniforme sobre las semillas canónicas distintas; los nodos sin salidas redistribuyen su masa según esa misma personalización. Solo se emiten nodos recording, ordenados por puntuación descendente y MBID; las semillas, exclusiones y resultados sin metadatos elegibles se omiten. No hacen falta tags para que una grabación sea candidata. La no convergencia produce `GRAPH_DID_NOT_CONVERGE` (503).

La respuesta contiene `modelVersion` y `datasetVersion`. Esta última es `subgraph-sha256:<hash>` calculada sobre los nodos y aristas efectivamente extraídos, incluida su etiqueta, y **no identifica una versión global del volcado MusicBrainz**. Permite identificar el subgrafo usado, no reconstruir por sí sola un catálogo cambiante. Las razones enumeran IDs de aristas de un camino dirigido observado para cada semilla alcanzable; la puntuación existe únicamente en la recomendación completa. El camino es una explicación ilustrativa, no una descomposición de PageRank. La evidencia relevante también se guarda con cada resultado persistido.

## Contrato para T08

La respuesta agrega `relationGraph: {version, nodes, edges, seedNodes, truncated, limits}`. Cada nodo contiene `{id, type, mbid, label}` y cada arista `{id, source, target, type, weight, provenance}`; `provenance` es `observed` o `derived_reverse`. `seedNodes` mapea cada MBID solicitado y localizado al ID de su nodo canónico, incluso tras una redirección. Cada razón de una recomendación contiene `seedId` y `connectionIds` ordenados desde ese nodo hasta la grabación candidata. La representación histórica `graph` se mantiene para tags e híbrida; para PageRank se deja vacía.

`GET /api/graph/neighbors?type=recording|artist&mbid=<UUID>&version=<versión>` consulta un solo vecindario, con un máximo de 50 aristas y `truncated` si hay omisiones. Devuelve `{version,node,nodes,edges,truncated,limit}` con IDs y procedencia del mismo vocabulario; `node` identifica el nodo canónico. La ruta del servicio exige autenticación interna, fija el catálogo local y usa una transacción de solo lectura; Next.js expone el BFF homónimo. Una versión incompatible responde 409 `GRAPH_VERSION_MISMATCH`. La expansión consulta el catálogo actual: no modifica ni certifica el `datasetVersion` del subgrafo original, que solo identifica lo utilizado en PageRank. La interfaz limita además la acumulación a 500 nodos y 1200 aristas y comunica sus omisiones por separado.

RNF-01/RNF-02 requieren medición posterior en T09 con hardware, carga y caché documentados. Las pruebas sintéticas no constituyen evidencia de cobertura ni rendimiento del catálogo real.

Para reproducir la validación de T08, ejecuta desde la raíz `backend\.venv\Scripts\python -m pytest backend\tests\test_graph_expansion_api.py -q` y `npx vitest run tests/relation-graph-state.test.ts tests/relation-explorer.test.tsx`; estos casos usan fixtures. Para la comprobación real, configura una base de aplicación aislada y un catálogo MusicBrainz local de solo lectura siguiendo [docs/backend/README.md](README.md), inicia backend y Next.js, añade una grabación a Mi lista y genera una tanda con «Relaciones de MusicBrainz». En la tanda usa «Ver grafo de esta tanda», selecciona cada paso con teclado, abre sus fichas, amplía un nodo y comprueba que repetirlo no duplica relaciones. Repite a ancho móvil y de escritorio, con nodo sin vecinos, grafo truncado y fallo de red; cambia de nodo durante una consulta retrasada y desmonta/remonta la vista. Registra por separado los datos reales empleados y los resultados de los fixtures.
