# Combinación ponderada · Etapa 3

En **Explorar**, selecciona **Combinación ponderada de etiquetas, relaciones y escuchas** e inicia una tanda con canciones elegidas o favoritos. En la API se selecciona con `strategy: "weighted_hybrid"`. La estrategia de la app sigue siendo Híbrida por defecto.

La combinación usa un catálogo MusicBrainz local para comprobar identidades, grabaciones rechazadas y contenido explícito. Las etiquetas usan el modelo TF-IDF publicado. El grafo usa el PageRank y los límites de Etapa 2. ListenBrainz aporta similitud de grabaciones por sesiones agregadas, que se consulta por lotes de MBID públicos. Esta consulta no envía nombres de usuario, votos ni historial privado. [Fuente de similitud de ListenBrainz](https://labs.api.listenbrainz.org/similar-recordings) · [Contrato del proveedor](LISTENBRAINZ_PROVIDER.md).

## Pesos y resultados

`GRAPHU_WEIGHTED_WEIGHTS` acepta un objeto JSON con `tags`, `graph` y `listens` en `.env.local`. Los valores deben ser números no negativos que sumen 1. Un peso de 0 desactiva esa fuente. Los pesos iniciales de un tercio son valores provisionales para comparar en la etapa 4.

  ```dotenv
  GRAPHU_WEIGHTED_WEIGHTS={"tags":0.40,"graph":0.35,"listens":0.25}
  ```

La política `request_available_max_v1` calcula la puntuación de cada fuente al dividir entre su mejor candidato elegible de la tanda. Redistribuye el peso de las fuentes vacías o indisponibles entre las que aportaron candidatos. Aplica esos mismos pesos efectivos a todas las grabaciones de la tanda. La contribución de una señal es su afinidad normalizada multiplicada por su peso efectivo. La puntuación de la grabación suma las tres contribuciones. En los motivos por semilla, las etiquetas y las escuchas conservan su afinidad particular. Una relación de PageRank aporta evidencia del grafo conjunto.

Una grabación puede aparecer aunque solo la proponga una fuente. La evidencia de una señal ausente contiene afinidad nula y contribución de cero. Una señal que observó afinidad cero conserva el cero observado. La normalización es relativa a los candidatos recuperados antes de quitar versiones repetidas y depende de los límites de cada fuente. Con dos fuentes presentes y pesos iguales, cada fuente aporta como máximo la mitad, incluso si una grabación aparece solo en una de ellas.

Se filtran semillas, grabaciones vistas, «No me interesa», artistas y versiones excluidos antes de normalizar. Se comprueban redirecciones de MBID con el catálogo fijado por petición. El modo equilibrado admite el ajuste de contenido explícito. La combinación numérica de la etapa 3 requiere el modo equilibrado y que la solicitud no incluya etiquetas preferidas.

El motor recupera hasta el doble del límite solicitado por fuente de catálogo, con mínimo de 8 y máximo de 30 candidatos por fuente. Verifica en MusicBrainz hasta el doble de ese cupo de candidatos de escuchas. Quita versiones repetidas del mismo título y artista. Con `artist_rounds_v1` se ordena por puntuación y MBID dentro de cada ronda, dando un primer turno a cada artista antes de repetir.

## Evidencia y fallos

La respuesta registra `modelVersion`, `datasetVersion`, los pesos configurados y efectivos, la situación de cada señal y las contribuciones por grabación. La huella de la combinación identifica las fuentes, las puntuaciones crudas verificadas y el artista y el título usados en las rondas y la deduplicación. Para ListenBrainz se registra el identificador del algoritmo de similitud y una huella del conjunto consultado.

La falta de candidatos tras una consulta exitosa mantiene la señal vacía. Si el servicio falla se declara indisponible. Si falla alguna fuente y ninguna fuente aporta candidatos verificables, la respuesta indica indisponibilidad y permite reintentar. Un catálogo local inaccesible también devuelve un fallo recuperable. El motor conserva las exclusiones del usuario en cada nueva tanda y Next.js mantiene idempotencia y aislamiento por cuenta.

La verificación funcional se realiza con fixtures de puntuación y fallos. La muestra real de ListenBrainz describe disponibilidad para las grabaciones consultadas. La evaluación de calidad, la selección de pesos definitivos y las mediciones pendientes de T09 mantienen su alcance propio.

Una solicitud manual por Next.js con «15 Step» de Radiohead como semilla devolvió cuatro canciones de cuatro artistas con etiquetas, relaciones y escuchas disponibles. Se usaron MusicBrainz local, el modelo TF-IDF publicado y ListenBrainz Labs. Una segunda solicitud con «15 Step» y «Roads» devolvió cinco canciones y marcó las dos semillas como recomendadas.
Una comprobación adicional mantuvo cinco resultados con ListenBrainz indisponible. El motor redistribuyó los pesos entre etiquetas y grafo y respetó el artista excluido.
