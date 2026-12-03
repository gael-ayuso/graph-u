# Backend de GraphU (FastAPI)

API en Python (`backend/`) que concentra el acceso de solo lectura a MusicBrainz, el catálogo unificado, la expansión de grafos y los motores de recomendación. Next.js la llama desde el servidor (`lib/musicbrainz.ts` y `lib/music-library/catalog.ts`), así el navegador nunca habla con ella ni con MusicBrainz PostgreSQL directamente.

## Puesta en marcha

Requiere **Python 3.11+**. Mantén esta terminal abierta mientras uses la aplicación web en otra terminal (`npm run dev` o `npm start`).

### 1. Crear el entorno virtual e instalar dependencias (primera vez)

- [backend/requirements.txt](../../backend/requirements.txt): dependencias de ejecución del backend (`fastapi`, `uvicorn[standard]`, `httpx`, `scikit-learn`, `psycopg[binary]`, `networkx`).
- [backend/requirements-dev.txt](../../backend/requirements-dev.txt): incluye `requirements.txt` más las herramientas de desarrollo (`pytest` y `ruff`).

**Windows (PowerShell o CMD):**

```powershell
cd backend
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
```

**Linux / macOS:**

```bash
cd backend
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
```

Si solo necesitas ejecutar el servidor sin herramientas de desarrollo, sustituye `requirements-dev.txt` por `requirements.txt`.

### 2. Iniciar el servidor FastAPI

Desde `backend/`:

```powershell
# Windows
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

```bash
# Linux / macOS
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

O sin cambiar de directorio, desde la raíz del repositorio:

```powershell
# Windows
backend\.venv\Scripts\python -m uvicorn --app-dir backend app.main:app --host 127.0.0.1 --port 8000
```

```bash
# Linux / macOS
backend/.venv/bin/python -m uvicorn --app-dir backend app.main:app --host 127.0.0.1 --port 8000
```

### 3. Verificar que está activo

- Estado del servicio: [http://127.0.0.1:8000/health](http://127.0.0.1:8000/health) (devuelve `{"status":"ok","musicbrainz":"local_db","internalAuth":"configured"|"disabled"|"required_unconfigured"}` cuando la base local de MusicBrainz está activa, o `"public_api"` cuando usa la API pública).
- Documentación interactiva (Swagger UI): [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs).

### Variables de entorno y fuente de MusicBrainz

El backend valida su configuración en `backend/app/config.py`, abre las conexiones al catálogo local en modo estrictamente solo lectura (`default_transaction_read_only=on`) con `statement_timeout`, y revisa primero si `MUSICBRAINZ_DATABASE_URL` está configurada y activa en PostgreSQL (`SELECT 1 FROM musicbrainz.recording LIMIT 1` con timeout de conexión de 2 s). Si está activa, consulta el catálogo local; si no está configurada, está apagada o falla en una consulta (y `MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK` no es `false`), cambia automáticamente a la API pública de MusicBrainz.

| Variable | Dónde se configura | Uso |
| --- | --- | --- |
| `BACKEND_URL` | `.env.local` o entorno de Next.js | URL desde donde Next.js consulta al backend (por defecto `http://127.0.0.1:8000`) |
| `GRAPHU_INTERNAL_API_TOKEN` | Entorno del proceso o `.env.local` (solo servidor) | Opcional en local, **obligatorio en despliegues**: secreto compartido que Next.js envía en `X-GraphU-Internal-Token` y FastAPI valida en tiempo constante (`hmac.compare_digest`). Nunca exponer con prefijo `NEXT_PUBLIC_` |
| `GRAPHU_REQUIRE_INTERNAL_AUTH` | Entorno del proceso o `.env.local` | Opcional (`true`/`false`, por defecto `false`): **activa `true` en despliegues** para que FastAPI exija `GRAPHU_INTERNAL_API_TOKEN` configurado y rechace peticiones con `503` si falta |
| `MUSICBRAINZ_DATABASE_URL` | Entorno del proceso o `.env.local` de la raíz | Opcional; cadena PostgreSQL de solo lectura del catálogo local de MusicBrainz (ej. `postgresql://musicbrainz:musicbrainz@127.0.0.1:5434/musicbrainz_db`) |
| `MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK` | Entorno del proceso o `.env.local` | Opcional (`true`/`false`, por defecto `true`): permite respaldar con `musicbrainz.org/ws/2` si el catálogo local no responde |
| `MUSICBRAINZ_DB_CONNECT_TIMEOUT` | Entorno del proceso o `.env.local` | Opcional (segundos, `1–30`, por defecto `2`) |
| `MUSICBRAINZ_DB_STATEMENT_TIMEOUT_MS` | Entorno del proceso o `.env.local` | Opcional (milisegundos, `500–60000`, por defecto `8000`) |
| `LASTFM_API_KEY` | Entorno del proceso o `.env.local` de la raíz | Opcional; activa las señales de Last.fm (`track.getSimilar` y `artist.getSimilar`) en la estrategia `hybrid`. Sin ella se recomienda solo con etiquetas y colaboraciones |
| `MUSICBRAINZ_USER_AGENT` | Entorno del proceso o `.env.local` de la raíz | Opcional; identifica la aplicación ante MusicBrainz y ListenBrainz (por defecto `"GraphU/0.1 (proyecto academico)"`) |
| `GRAPHU_TAG_MODEL_DIR` | Entorno del proceso o `.env.local` de la raíz | Requerida para `tfidf_cosine` y la señal de etiquetas de `weighted_hybrid`; apunta al directorio donde reside `active.json` del modelo TF-IDF publicado (ver [TAG_MODEL.md](TAG_MODEL.md)) |
| `GRAPHU_WEIGHTED_WEIGHTS` | Entorno del proceso o `.env.local` de la raíz | Opcional; objeto JSON con pesos no negativos `{"tags":...,"graph":...,"listens":...}` que sumen `1` para `weighted_hybrid` (ver [WEIGHTED_HYBRID.md](WEIGHTED_HYBRID.md)) |

#### Checklist de autenticación interna para despliegues

1. Define `GRAPHU_REQUIRE_INTERNAL_AUTH=true` en el entorno del backend FastAPI.
2. Configura exactamente el mismo `GRAPHU_INTERNAL_API_TOKEN` (secreto de alta entropía, solo servidor) tanto en Next.js como en FastAPI.
3. Verifica en `/health` (enviando el header `X-GraphU-Internal-Token`) que `"internalAuth": "configured"` y que las peticiones sin token reciben `401`.
4. Si `GRAPHU_REQUIRE_INTERNAL_AUTH=true` sin token, FastAPI devuelve `503` (`INTERNAL_AUTH_MISCONFIGURED`) y Next.js sanitiza los errores `5xx` hacia el navegador sin exponer detalles internos.

### Búsqueda tolerante a errores y paginación estable

Primero se ejecuta la búsqueda normal combinando coincidencias exactas acotadas y búsqueda de texto completo (`mb_simple`), con orden determinista y sin escaneos globales. Si la consulta normal no tiene ninguna coincidencia en el catálogo, se activa la búsqueda aproximada en la misma fuente y **se preserva ese modo al paginar** (`offset > 0`), sin duplicados entre páginas y respetando `officialOnly` y la separación entre edición elegida y portada verificada. Si la búsqueda normal sí encontró resultados reales (aunque menos que `offset`), no se cambia a búsqueda aproximada. Si escribes canción/álbum y artista, ambos deben coincidir: no se elimina el filtro de artista para obtener resultados. Por ejemplo, `Rekoner` / `Radiohed` puede encontrar `Reckoner` / `Radiohead`.

La comparación admite una edición por palabra de 4–7 caracteres y hasta dos en palabras de 8 o más (incluido intercambiar letras contiguas). Las palabras de 1–3 caracteres permanecen estrictas. Se conservan acentos y nombres originales; no es un buscador de alias o transliteraciones.

**API pública:** no necesita preparación. Tras una respuesta normal vacía en `/api/music/search` hace una consulta Lucene difusa por palabras (hasta 100 candidatos), valida ambos campos y ordena por cercanía.

**Catálogo PostgreSQL local:** ejecuta una vez [backend/sql/enable_fuzzy_search.sql](../../backend/sql/enable_fuzzy_search.sql) en la base del catálogo MusicBrainz, con un usuario que pueda instalar extensiones y crear índices. Es independiente de la base de la aplicación y de las migraciones Prisma.

```powershell
psql -X "$env:MUSICBRAINZ_DATABASE_URL" -f backend/sql/enable_fuzzy_search.sql
```

El script instala `pg_trgm` en `public` y crea cuatro índices GIN concurrentes sobre `lower(name::text)` en `recording`, `artist_credit`, `artist` y `release_group`. No lo ejecutes con `psql -1` ni dentro de una transacción. Sin extensión o sin el índice necesario para una entidad, se omite solo la búsqueda aproximada local de esa entidad y se registra un aviso; la búsqueda normal sigue activa.

### Pruebas y lint del backend

```powershell
# Desde backend/ (Windows)
.venv\Scripts\python -m pytest tests
.venv\Scripts\python -m ruff check app tests

# Desde la raíz del repositorio (Windows)
backend\.venv\Scripts\python -m pytest backend\tests
backend\.venv\Scripts\python -m ruff check backend\app backend\tests
```

En Linux/macOS sustituye `.venv/Scripts/python` por `.venv/bin/python`.

### Solución de problemas

> En Windows, `--reload` puede dejar un proceso colgado ocupando el puerto 8000. Si pasa, detén el proceso de Python que ocupa el puerto y reinicia sin `--reload`.

- **Next.js responde `503` (`"No se pudo conectar con el backend de GraphU"`):** confirma que Uvicorn sigue corriendo en `127.0.0.1:8000` (probando `/health`) y que `BACKEND_URL` en `.env.local` coincide con el host y puerto donde iniciaste FastAPI.
- **Error `401` / `503` de autenticación interna:** confirma que `GRAPHU_INTERNAL_API_TOKEN` coincide entre Next.js y FastAPI y revisa `GRAPHU_REQUIRE_INTERNAL_AUTH`.

## Endpoints

| Método | Ruta | Uso |
| --- | --- | --- |
| GET | `/health` | Comprobación de estado, fuente activa (`local_db` o `public_api`) y estado de `internalAuth` |
| GET | `/api/catalog/search?type=recording\|artist\|album&q=&artist=&limit=20&offset=0&officialOnly=false` | Búsqueda unificada paginada (`limit` 1–50, `offset` 0–200, orden determinista, `hasMore` y `nextOffset` acotados a `<= 200`). Los álbumes se representan como `release-group` canónico |
| GET | `/api/catalog/recordings/{mbid}/summary` | Resumen ligero de grabación (`recording`) con redirección `gid_redirect`, artista principal y edición/portada representativa (usado para resolver favoritos y playlists sin cargar tags, ISRCs ni lista completa de lanzamientos) |
| GET | `/api/catalog/recordings/{mbid}` | Ficha completa de grabación (`recording`) con redirección `gid_redirect`, artistas, ISRCs, etiquetas (`[{ name, count }]`) y lanzamientos únicos (`releases[]`) |
| GET | `/api/catalog/artists/{mbid}/summary` | Resumen ligero de artista con redirección y portada representativa (usado para resolver favoritos sin cargar discografía ni relaciones) |
| GET | `/api/catalog/artists/{mbid}` | Ficha completa de artista con redirección, etiquetas, discografía (`albums[]` como `release-group`), `topRecordings[]` y `relations[]` |
| GET | `/api/catalog/albums/{mbid}` | Ficha de álbum canónico (`release-group`) con `representativeRelease`, lista de ediciones concretas únicas (`releases[]`) y `tracks[]` |
| GET | `/api/catalog/covers/{recording\|artist\|release-group}/{mbid}` | Resuelve `{ releaseMbid, releaseGroupMbid }` para el proxy de portadas de Next.js |
| GET | `/api/graph/neighbors?type=recording\|artist&mbid=&version=` | Expansión acotada de solo lectura de un vecindario de relaciones en MusicBrainz local (hasta 50 aristas) |
| GET | `/api/music/search?q=&artist=` | Busca canciones oficiales (compatibilidad con `/explorar`). Devuelve `{ songs: Song[] }` |
| POST | `/api/recommendations` | Cuerpo `{ seeds: [mbid, ...] (1-10), strategy?: "hybrid"\|"tfidf_cosine"\|"graph_pagerank"\|"weighted_hybrid", discoveryMode?, allowExplicit?, preferredTags?, limit?: 1-30, excludeArtists?, excludeRecordings?, rejectedRecordingIds?, excludeVersions? }`. Despacha al motor seleccionado (`hybrid_engine`, `tfidf_engine`, `graph_engine` o `weighted_engine`) |
| POST | `/api/recommendations/tfidf` | Consulta directa al modelo TF-IDF publicado (`strategy: "tfidf_cosine"`, `seeds`, `limit`, `excludeRecordings`) |

Los errores del catálogo y de autenticación interna devuelven `{ detail: "mensaje en español", code: "CODIGO_ESTABLE" }` sin exponer secretos ni trazas internas.

## Estrategias de recomendación

MusicBrainz **no tiene un endpoint de recomendaciones** (`/ws/2/recommendation` devuelve 404); solo guarda metadatos. El backend implementa cuatro estrategias seleccionables mediante `strategy`:

1. **`hybrid` (predeterminada, `backend/app/hybrid_engine.py`):** combina cuatro señales normalizadas respecto al mejor candidato de cada señal, repartiendo pesos solo entre las señales con datos:

   | Señal | Fuente | Qué mide | Peso |
   | --- | --- | --- | --- |
   | Etiquetas | MusicBrainz (`artist_tag` local o `/artist?query=tag:...`) | Contenido: TF-IDF y coseno sobre las etiquetas de la comunidad | 0.4 |
   | Canciones similares | Last.fm `track.getSimilar` | Filtrado colaborativo a nivel de **canción** (scrobbles) | 0.25 |
   | Artistas similares | Last.fm `artist.getSimilar` | Filtrado colaborativo a nivel de artista | 0.2 |
   | Colaboraciones | MusicBrainz (créditos de grabaciones y relaciones `member of band` / `collaboration`) | Artistas que han hecho featurings o comparten banda con los tuyos | 0.15 |

   `puntuación = 0.4·etiquetas + 0.25·canciones + 0.2·artistas + 0.15·colaboración`.

2. **`tfidf_cosine` (`backend/app/tfidf_engine.py`):** similitud coseno sobre el modelo offline publicado por shards de `recording_tag`, con respaldo contextual de álbum/artista para semillas sin etiquetas propias. Ver [TAG_MODEL.md](TAG_MODEL.md).
3. **`graph_pagerank` (`backend/app/graph_engine.py`):** Personalized PageRank dirigido con NetworkX sobre subgrafos acotados de relaciones locales en MusicBrainz, con caminos ilustrativos y contrato `relationGraph`. Ver [GRAPH_MODEL.md](GRAPH_MODEL.md).
4. **`weighted_hybrid` (`backend/app/weighted_engine.py`):** combinación ponderada de etiquetas TF-IDF, grafo PageRank y similitud colaborativa de ListenBrainz Labs, con redistribución de pesos disponibles y diversificación por rondas de artista. Ver [WEIGHTED_HYBRID.md](WEIGHTED_HYBRID.md) y [LISTENBRAINZ_PROVIDER.md](LISTENBRAINZ_PROVIDER.md).
