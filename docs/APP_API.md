# API de consultas de la aplicación

Estos endpoints `GET` consultan las tablas del esquema PostgreSQL `app` mediante Prisma. Se implementan en Next.js dentro de `app/api/`; el navegador llama a estas rutas y el servidor accede a la base mediante `DATABASE_URL`.

## Preparación y autenticación

1. Inicia PostgreSQL y aplica las migraciones siguiendo [DATABASE_LOCAL.md](DATABASE_LOCAL.md).
2. Configura Clerk según [AUTH.md](AUTH.md).
3. Inicia Next.js con `npm.cmd run dev` e inicia sesión en la aplicación.

La URL local es `http://localhost:3000`. Las rutas requieren una sesión válida de Clerk y un perfil activo. La identidad se obtiene en el servidor: enviar un `userId` en la URL no permite consultar los datos de otro usuario. Un perfil pendiente de sincronización se crea siguiendo el comportamiento existente de `/api/me`.

Todas las respuestas de estas consultas, incluidos los errores, llevan `Cache-Control: private, no-store`.

## Endpoints disponibles

| Método y ruta | Datos devueltos |
| --- | --- |
| `GET /api/me` | Perfil del usuario autenticado; ruta existente. |
| `GET /api/me/preferences` | Preferencias propias, en `{ "preferences": ... }`; devuelve `null` si no existe una fila. |
| `GET /api/me/favorites/recordings` | Grabaciones favoritas propias. |
| `GET /api/me/favorites/artists` | Artistas favoritos propios. |
| `GET /api/me/playlists` | Playlists propias, con `_count.tracks`. |
| `GET /api/me/playlists/{playlistId}` | Detalle de una playlist propia en `{ "playlist": ... }`, con `_count.tracks`. |
| `GET /api/me/playlists/{playlistId}/tracks` | Canciones de una playlist propia, por posición ascendente. |
| `GET /api/recommendation-models` | Modelos activos: `id`, `name` y `version`. Requiere autenticación. |
| `GET /api/me/recommendations` | Historial propio, con modelo y `_count.seeds` y `_count.results`. |
| `GET /api/me/recommendations/{requestId}` | Detalle propio en `{ "recommendation": ... }`, con modelo y conteos de sus datos relacionados. |
| `GET /api/me/recommendations/{requestId}/seeds` | Semillas de la solicitud, por posición ascendente. |
| `GET /api/me/recommendations/{requestId}/results` | Resultados de la solicitud, por ranking ascendente. |
| `GET /api/me/recommendations/{requestId}/events` | Eventos propios asociados a la solicitud. |
| `GET /api/me/recommendations/{requestId}/feedback` | Valoraciones propias asociadas a la solicitud. |
| `GET /api/me/recommendations/{requestId}/evaluations` | Métricas asociadas a una solicitud propia. |

Sustituye `{playlistId}` y `{requestId}` por los UUID recibidos al consultar los listados. Los recursos que pertenecen a otro usuario devuelven el mismo `404` que un recurso inexistente. Las subrutas también verifican la propiedad del recurso padre antes de consultar sus datos.

Los listados de favoritos, playlists, solicitudes, eventos, feedback y evaluaciones se ordenan por fecha de creación descendente y, ante fechas iguales, por su identificador ascendente. Los modelos se ordenan por nombre, versión e identificador. Las canciones y los artistas se referencian mediante sus MBID; estas rutas no añaden metadatos musicales desde MusicBrainz.

## Paginación

Todos los listados aceptan:

- `limit`: cantidad por página; por defecto `20`, entre `1` y `100`.
- `offset`: filas que se omiten; por defecto `0`, entre `0` y `10000`. En los listados de playlists y sus pistas el máximo es `2147483647`.

Ambos parámetros deben ser enteros escritos con dígitos, sin signos ni decimales, y no se pueden repetir en la misma URL. Los detalles y las preferencias no usan paginación.

Ejemplo:

```text
GET /api/me/playlists?limit=10&offset=0
```

Ejemplo de respuesta de un listado vacío:

```json
{
  "items": [],
  "pagination": {
    "limit": 10,
    "offset": 0,
    "hasMore": false,
    "nextOffset": null
  }
}
```

`hasMore` indica si existe al menos otro elemento después de la página. `nextOffset` indica el siguiente desplazamiento permitido o es `null` si no hay más filas o se ha alcanzado el máximo de desplazamiento. Si `hasMore` es `true` y `nextOffset` es `null`, existen más datos fuera del rango de paginación permitido. Las páginas reflejan el estado de la base en cada consulta; no constituyen una instantánea estable si se insertan o eliminan registros entre peticiones. Las páginas de pistas incluyen `playlistVersion`, leída en la misma instantánea que sus filas; los clientes deben comprobar que todas las páginas y el detalle tienen la misma versión antes de editarlas.

El listado de playlists admite además `cursorMode=1` y, en las páginas siguientes, `cursor` con el valor opaco `pagination.nextCursor` de la página anterior. No combines este modo con `offset`. La navegación usa fecha de creación e identificador inmutables para que las inserciones o eliminaciones anteriores al cursor no desplacen las filas restantes; no es una instantánea de todas las playlists y no garantiza incluir las creadas durante la lectura. Las respuestas en este modo incluyen `nextCursor` y establecen `nextOffset` a `null`. Sin `cursorMode`, se conserva el contrato de paginación por desplazamiento.

## Llamadas desde el frontend

Desde el mismo sitio y con la sesión iniciada, el navegador envía las cookies de sesión en la petición:

```typescript
async function loadPlaylists() {
  const response = await fetch("/api/me/playlists?limit=20&offset=0", {
    cache: "no-store",
  });
  const data = await response.json();

  if (!response.ok) {
    throw new Error(data.error ?? "No se pudieron cargar las playlists.");
  }

  return data.items;
}
```

Para consultar las canciones, usa el `id` de una playlist obtenida del listado:

```typescript
const response = await fetch(`/api/me/playlists/${playlistId}/tracks?limit=50`, {
  cache: "no-store",
});
```

Un cliente externo al navegador también debe presentar una sesión o un token válido de Clerk para esta aplicación. Abrir la URL sin autenticación devuelve `401`.

## Respuestas de error

Los nuevos endpoints devuelven errores con el formato `{ "error": "mensaje" }`:

- `400`: identificador UUID o parámetros de paginación inválidos.
- `401`: falta una sesión válida o el perfil está eliminado.
- `404`: playlist o solicitud inexistente o perteneciente a otro usuario.
- `503`: no se pudo obtener el perfil o consultar los datos. La respuesta no expone mensajes internos de PostgreSQL ni credenciales.

## Escrituras de playlists

Las playlists son privadas y todas las operaciones comprueban su propiedad. `POST /api/me/playlists` recibe `name` y una `description` opcional; `PATCH /api/me/playlists/{playlistId}` modifica nombre o descripción y `DELETE` elimina la playlist y sus pistas. El nombre admite hasta 200 caracteres y la descripción hasta 1000.

`POST /api/me/playlists/{playlistId}/tracks` recibe `{ "recordingId": "MBID", "expectedVersion": 1 }`, valida la grabación en el catálogo y guarda una copia mínima de sus metadatos. Una grabación no puede repetirse en la misma playlist; intentar añadirla de nuevo devuelve `409` con código `DUPLICATE_TRACK`. `DELETE /api/me/playlists/{playlistId}/tracks/{trackId}` quita una pista. Las pistas se guardan con posiciones únicas y contiguas desde cero; al quitar o reordenar se compactan en una transacción.

Para atribuir la incorporación a una recomendación, el mismo POST acepta opcionalmente `requestId` y `resultId` juntos. Ambos deben ser UUID y el resultado debe pertenecer a esa solicitud del usuario autenticado y tener el `recordingId` enviado, antes de cualquier resolución a un MBID canónico. Un par incompleto o inválido devuelve `400 INVALID_INPUT`; un resultado ajeno o que no coincide devuelve `404 NOT_FOUND`. Una incorporación exitosa registra en la misma transacción un evento `SAVE` con `metadata: { "source": "playlist", "playlistId": "UUID" }`. Sin el par se conserva el contrato anterior y no se crea evento de recomendación; un duplicado tampoco crea evento.

`PUT /api/me/playlists/{playlistId}/tracks/reorder` recibe `{ "trackIds": ["UUID", "UUID"], "expectedVersion": 1 }`. Los identificadores son de las filas de la playlist, no MBID, y deben enumerar exactamente todas sus pistas una sola vez. Un arreglo vacío, UUID inválidos o identificadores repetidos devuelven `400 INVALID_INPUT`; un arreglo válido cuyo conjunto no coincide devuelve `409 TRACK_SET_MISMATCH` sin cambios parciales.

Cada playlist empieza con versión `1`. Las mutaciones de playlists existentes aceptan `expectedVersion` y las modificaciones exitosas incrementan la versión; una versión desactualizada devuelve `409 VERSION_CONFLICT`. Al borrar una playlist también se elimina su versión. La versión es opcional para compatibilidad, pero los clientes deben enviarla para detectar ediciones concurrentes; las eliminaciones también aceptan `expectedVersion` como parámetro de consulta. Ante un conflicto, vuelve a consultar la playlist y sus pistas antes de reintentar.

Las lecturas de playlists utilizan los datos guardados en la base de la aplicación y siguen disponibles si el catálogo está caído. Agregar pistas sí requiere que el catálogo esté disponible. La interfaz comunica un error si no puede recuperar la lista completa.

## Alcance de las consultas

Las rutas GET consultan los registros del usuario autenticado.

`POST /api/recommendations` genera recomendaciones mediante FastAPI. Con sesión, registra el modelo, la solicitud, las semillas, los resultados (incluyendo los datos de cada canción) y un evento `GENERATED`; la respuesta añade `requestId` y `resultId` por recomendación. Sin sesión, mantiene la generación pública sin escribir en PostgreSQL.

El campo opcional `strategy` acepta `hybrid` (predeterminado), `tfidf_cosine`, `graph_pagerank` o `weighted_hybrid` (ver [WEIGHTED_HYBRID.md](backend/WEIGHTED_HYBRID.md)). El modelo TF-IDF debe estar publicado y configurado en el motor. PageRank requiere el catálogo local y devuelve una conexión observada, su subgrafo acotado y el indicador de truncamiento; sus versiones y límites se describen en [GRAPH_MODEL.md](backend/GRAPH_MODEL.md). La huella de datos de esta estrategia identifica el subgrafo capturado, no una versión global del catálogo. Ambos motores rechazan preferencias que no pueden aplicar en vez de ignorarlas. La exploración manual recibe `seeds`; `source: "favorites"` requiere sesión y no admite `seeds`, y devuelve `resolvedSeeds` con las canciones y su procedencia y `diagnostics` con las limitaciones del catálogo. Se combinan hasta diez grabaciones de favoritos, artistas y votos vigentes, excluyendo rechazos.

Para verificar redirecciones de MBID en exclusiones y rechazos, los motores usan el catálogo local en una consulta por lote. Con solo el respaldo público, verifican hasta cuatro rechazos persistentes por solicitud; si hay más, devuelven `503 TFIDF_LOCAL_CATALOG_REQUIRED` o `503 RECOMMENDATION_LOCAL_CATALOG_REQUIRED`, según la estrategia, sin omitir descartes. En el motor híbrido, cuando existen rechazos, se verifica la identidad de hasta cuatro pistas sugeridas por Last.fm; las sugerencias adicionales sin verificar se omiten y la búsqueda se señala como limitada. Las pistas procedentes del catálogo y los candidatos TF-IDF reutilizan la identidad ya consultada. El historial de canciones vistas se filtra por sus UUID directamente y no consume ese presupuesto, pero en respaldo público no se resuelven sus posibles redirecciones. Los estados de semilla distinguen `not_found` (inexistente), `unavailable` (fallo temporal), `no_vector` (sin vector) y `search_limit` (búsqueda limitada).

Con sesión, `idempotencyKey` opcional (1 a 128 caracteres) identifica por cuenta una operación y su contenido. Un reintento completado devuelve el mismo resultado; reutilizar la clave con otro contenido devuelve `409 IDEMPOTENCY_CONFLICT`, y una ejecución en curso devuelve `409 REQUEST_PENDING`. Una ejecución fallida se puede reintentar con la misma clave; una reserva interrumpida se puede recuperar después de diez minutos. Las llamadas sin clave siguen siendo independientes.

## Guardar y evaluar recomendaciones

Estas operaciones requieren sesión y verifican que el resultado pertenezca a la solicitud y al usuario:

- `PUT /api/me/recommendations/{requestId}/feedback`: JSON `{ "resultId": "UUID", "value": "LIKE" }`. Acepta `LIKE`, `DISLIKE` o `null` para quitar la evaluación. Mantiene una respuesta por resultado y registra un evento `FEEDBACK` en la misma transacción.
- `POST /api/me/recommendations/{requestId}/impressions`: JSON `{ "resultId": "UUID" }`. Registra una única impresión por resultado propio cuando se presenta; los reintentos son idempotentes.
- `PUT /api/me/recommendations/{requestId}/saved`: JSON `{ "resultId": "UUID", "saved": true }`. Guarda sin duplicados; `false` quita el favorito. Registra `SAVE` o `UNSAVE` en la misma transacción.
- `GET /api/me/saved-recommendations`: devuelve `{ "songs": [...] }` con las canciones favoritas cuyo detalle se conserva en el historial de recomendaciones del usuario.
- `DELETE /api/me/favorites/recordings`: JSON `{ "recordingId": "UUID" }`. Quita una canción de los favoritos propios, incluso si su tanda ya no está visible.

La demo sin sesión conserva canciones guardadas y evaluaciones en `graphu.recommendations.v1` del navegador. Las canciones semilla siguen en `graphu.demo.songs.v1`: guardar una recomendación no cambia la tanda ni sincroniza automáticamente las semillas con PostgreSQL. Las evaluaciones se registran como feedback; no modifican los pesos del algoritmo ni generan métricas comparativas automáticamente.

La configuración compartida está en `lib/app-api.ts`, las consultas en `lib/app-queries.ts` y las acciones de recomendaciones en `lib/recommendation-actions.ts`.
