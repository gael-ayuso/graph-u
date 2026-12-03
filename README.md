# GraphU

Aplicación web de exploración y recomendación musical que conecta canciones, artistas, álbumes y géneros mediante grafos interactivos y recomendaciones explicables con datos de MusicBrainz.

Este README resume el estado actual del proyecto e integra el alcance de [docs/REQUIEREMENTS.md](docs/REQUIEREMENTS.md) y [docs/PLAN_TECNICO.md](docs/PLAN_TECNICO.md). El nombre del proyecto es **GraphU**; su identificador de paquete es `graph-u`.

## Contenido

- [Descripción](#descripción)
- [Funcionalidades](#funcionalidades)
- [Tecnologías y arquitectura](#tecnologías-y-arquitectura)
- [Requisitos](#requisitos)
- [Instalación y uso](#instalación-y-uso)
- [Comandos](#comandos)
- [Modelo de datos](#modelo-de-datos)
- [Hoja de ruta](#hoja-de-ruta)
- [Pruebas](#pruebas)
- [Despliegue](#despliegue)
- [Documentación](#documentación)
- [Contribuciones](#contribuciones)

## Descripción

Los grandes catálogos musicales facilitan encontrar canciones conocidas, pero descubrir nuevos artistas y comprender las relaciones musicales puede resultar complicado. Además, muchas recomendaciones no explican cómo se obtuvieron sus resultados.

GraphU combina el catálogo y las relaciones de MusicBrainz con canciones semilla y preferencias del usuario para descubrir música y comprender las conexiones que justifican cada recomendación.

## Funcionalidades

Implementadas actualmente en el repositorio:

- **Búsqueda y catálogo musical (`/catalogo`):** consultar canciones, artistas y álbumes de MusicBrainz con paginación estable, búsqueda tolerante a errores (`pg_trgm` en local o Lucene en API pública) y fichas detalladas (`/catalogo/canciones/[mbid]`, `/catalogo/artistas/[mbid]`, `/catalogo/albumes/[mbid]`).
- **Recomendaciones explicables (`/explorar`):** seleccionar entre 1 y 10 canciones semilla (o generar desde favoritos) usando cuatro estrategias:
  - `hybrid` (predeterminada): etiquetas de MusicBrainz, similitud de Last.fm y colaboraciones.
  - `tfidf_cosine`: modelo TF-IDF publicado sobre etiquetas de grabaciones con respaldo contextual por álbum/artista.
  - `graph_pagerank`: Personalized PageRank con NetworkX sobre relaciones locales de MusicBrainz (`credited_artist`, `collaboration`, `member_of_band`).
  - `weighted_hybrid`: combinación ponderada de etiquetas, relaciones del grafo y similitud colaborativa de ListenBrainz con redistribución de pesos y diversificación por rondas de artista.
- **Grafos interactivos (`/explorar` y `/explorar/grafo`):** visualización de tandas y subgrafos de relaciones con `react-vis-graph-wrapper`, expansión acotada de vecinos (`/api/graph/neighbors`) y alternativa textual navegable.
- **Usuarios y preferencias (`/perfil`):** registro e inicio de sesión con Clerk, sincronización por webhooks y configuración de preferencias individuales.
- **Favoritos (`/favoritos`):** guardar, consultar y eliminar canciones y artistas favoritos, reutilizables como semillas de recomendación.
- **Playlists (`/playlists`):** crear, consultar, editar y eliminar listas privadas, añadir o quitar canciones con control de versión optimista y reordenarlas transaccionalmente.
- **Persistencia y evaluación:** registro de solicitudes, semillas, resultados, impresiones, guardados y feedback (`LIKE` / `DISLIKE`, con exclusión de rechazos persistentes), junto con herramientas reproducibles de análisis histórico y benchmark (`backend/app/recommendation_evaluation.py`).

Aún fuera de implementación o pendientes de validación final:

- **Similitud acústica:** análisis de audio (Essentia / AcousticBrainz / pgvector), fuera del alcance actual.
- **Validación completa de rendimiento (RNF-01 / RNF-02):** pendientes las mediciones formales de latencia bajo carga y concurrencia controlada (ver [docs/VALIDACION_ETAPAS_1_2.md](docs/VALIDACION_ETAPAS_1_2.md)).

## Tecnologías y arquitectura

### Stack implementado

| Área | Tecnologías |
| --- | --- |
| Aplicación web | Next.js 16, React 19 y TypeScript |
| Interfaz y grafos | Tailwind CSS 4, shadcn/ui, Radix UI y `react-vis-graph-wrapper` |
| Estado y consultas | Zustand y TanStack Query |
| Cuentas y sesiones | Clerk |
| Base de datos de aplicación | PostgreSQL y Prisma 7 (esquema `app`, 13 tablas) |
| Servicio musical y motores | Python 3.11+, FastAPI, scikit-learn, NetworkX y `psycopg` |
| Pruebas y lint | Vitest, ESLint, Pytest y Ruff |

Clerk administra las cuentas OAuth y las sesiones; PostgreSQL y Prisma almacenan perfiles, biblioteca, recomendaciones y feedback. Consulta [la guía de autenticación](docs/AUTH.md) para conocer este flujo.

### Arquitectura cliente-servidor

```text
Usuario
   |
   v
Next.js + React + TypeScript
Zustand · TanStack Query · Tailwind CSS · shadcn/ui · react-vis-graph-wrapper
   | (CRUD aplicación via Prisma · BFF /api/*)
   +--> PostgreSQL (esquema app: usuarios, biblioteca, historial y evaluación)
   |
   | HTTP / JSON (canal servidor-a-servidor con X-GraphU-Internal-Token)
   v
FastAPI + Python (backend/)
Catálogo · Expansión de grafos · Motores (hybrid, tfidf_cosine, graph_pagerank, weighted_hybrid)
scikit-learn · NetworkX · httpx · ListenBrainz / Last.fm
   |
   v
PostgreSQL local (musicbrainz, solo lectura) o API pública de MusicBrainz
```

El navegador nunca accede directamente a FastAPI ni a PostgreSQL: Next.js actúa como BFF para autenticación, autorización por propietario, CRUD sobre la base de aplicación y llamadas servidor-a-servidor al servicio FastAPI. El backend FastAPI se documenta en detalle en [docs/backend/README.md](docs/backend/README.md).

## Requisitos

Para ejecutar la aplicación:

- Node.js **20.19+, 22.12+ o 24+** y npm.
- Una base de datos PostgreSQL de GraphU instalada, configurada y accesible. Para el desarrollo local, sigue [la instalación con Docker](docs/DATABASE_LOCAL.md) antes de ejecutar las migraciones o iniciar la aplicación.
- Una aplicación de Clerk con sus claves pública y privada.
- Un endpoint de webhook y su secreto de firma para sincronizar cambios y eliminaciones de usuarios desde Clerk.
- Python 3.11+ para el backend FastAPI de catálogo y recomendaciones.

### Bases de datos para desarrollo

Cada integrante debe preparar su base de GraphU y configurar `DATABASE_URL` en `.env.local`. Clonar el repositorio o instalar las dependencias no crea la base ni sus tablas; después de levantar PostgreSQL hay que aplicar las migraciones.

| Base | Cuándo se necesita | Preparación |
| --- | --- | --- |
| GraphU (`graphu`, puerto local `5431`) | Para guardar usuarios, preferencias, favoritos, playlists, recomendaciones y feedback | [Instalar PostgreSQL con Docker y aplicar las migraciones](docs/DATABASE_LOCAL.md) |
| MusicBrainz (`musicbrainz_db`, puerto local `5434` en el equipo migrado) | Requerida para `graph_pagerank`, `weighted_hybrid`, expansión de grafos y consultas locales rápidas | Instalar MusicBrainz e importar el catálogo antes de seguir [la guía de actualización](docs/MUSICBRAINZ_UPDATE.md#antes-de-desarrollar-con-musicbrainz-local) |

El backend verifica primero si `MUSICBRAINZ_DATABASE_URL` está configurada y activa; si no lo está (y el respaldo público está habilitado), utiliza automáticamente la API pública de MusicBrainz para búsqueda y estrategia `hybrid`. La persistencia propia de GraphU sigue necesitando su base de datos.

## Instalación y uso

1. Clona el repositorio y abre su directorio.
2. Instala las dependencias de Node.js:

   ```bash
   npm install
   ```

3. Crea `.env.local` a partir de [.env.example](.env.example). Si ya existe, incorpora los campos necesarios conservando sus valores actuales. Variables principales:

   | Variable | Uso |
   | --- | --- |
   | `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY` | Clave pública de Clerk |
   | `CLERK_SECRET_KEY` | Clave privada de Clerk, exclusiva del servidor |
   | `CLERK_WEBHOOK_SIGNING_SECRET` | Verificación de firmas de los webhooks |
   | `DATABASE_URL` | Conexión a PostgreSQL para la base de aplicación (`app`) |
   | `POSTGRES_PASSWORD` | Contraseña de PostgreSQL si utilizas la configuración local de Compose |
   | `TEST_DATABASE_URL` | Conexión opcional a una base exclusiva para pruebas de integración |
   | `BACKEND_URL` | URL del backend FastAPI (por defecto `http://127.0.0.1:8000`) |
   | `GRAPHU_INTERNAL_API_TOKEN` | Secreto compartido opcional en local y obligatorio en despliegue para autenticar Next.js -> FastAPI |
   | `GRAPHU_REQUIRE_INTERNAL_AUTH` | Activa (`true`) la exigencia del token interno en FastAPI |
   | `MUSICBRAINZ_DATABASE_URL` | Conexión opcional de solo lectura al catálogo local de MusicBrainz en PostgreSQL |
   | `LASTFM_API_KEY` | Clave opcional de Last.fm para señales de canciones y artistas similares en `hybrid` |
   | `GRAPHU_TAG_MODEL_DIR` | Directorio opcional de publicación del modelo TF-IDF (`tfidf_cosine` y `weighted_hybrid`) |
   | `GRAPHU_WEIGHTED_WEIGHTS` | JSON opcional con pesos `tags`, `graph` y `listens` (suma 1) para `weighted_hybrid` |

   Ajusta las credenciales de ejemplo a tu entorno. No publiques `.env.local` ni uses el prefijo `NEXT_PUBLIC_` para secretos o conexiones de base de datos. Consulta todas las variables del backend en [docs/backend/README.md](docs/backend/README.md#variables-de-entorno-y-fuente-de-musicbrainz).

4. Con PostgreSQL disponible, genera el cliente y aplica las migraciones:

   ```bash
   npm run db:generate
   npm run db:deploy
   ```

5. Prepara (solo la primera vez) e inicia el backend FastAPI en una terminal.

   **Windows (PowerShell o CMD):**

   ```powershell
   # Primera vez: crear entorno virtual e instalar dependencias de desarrollo
   cd backend
   python -m venv .venv
   .venv\Scripts\python -m pip install -r requirements-dev.txt

   # Iniciar el servidor FastAPI en el puerto 8000
   .venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```

   También puedes iniciarlo directamente desde la raíz del repositorio sin cambiar de directorio:

   ```powershell
   backend\.venv\Scripts\python -m uvicorn --app-dir backend app.main:app --host 127.0.0.1 --port 8000
   ```

   **Linux / macOS:**

   ```bash
   cd backend
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements-dev.txt
   .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```

   Si solo necesitas ejecutar el servidor sin herramientas de desarrollo (`pytest` y `ruff`), instala [backend/requirements.txt](backend/requirements.txt) en lugar de [backend/requirements-dev.txt](backend/requirements-dev.txt).

   Comprueba que responda entrando a [http://127.0.0.1:8000/health](http://127.0.0.1:8000/health) (`{"status":"ok","musicbrainz":"local_db"|"public_api","internalAuth":"..."}`) o revisando Swagger UI en [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs). Para más detalles sobre variables y solución de problemas, consulta [docs/backend/README.md](docs/backend/README.md).

6. En **otra terminal**, inicia el servidor de Next.js en la raíz del repositorio:

   ```bash
   npm run dev
   ```

7. Abre [http://localhost:3000](http://localhost:3000).

En PowerShell, utiliza `npm.cmd` o `npx.cmd` si la política de ejecución bloquea los archivos `.ps1`. Consulta [docs/AUTH.md](docs/AUTH.md) para configurar proveedores OAuth y el webhook de Clerk.

## Comandos

| Comando | Descripción |
| --- | --- |
| `npm run dev` | Inicia el servidor de desarrollo de Next.js |
| `npm run build` | Genera el cliente Prisma y compila la aplicación |
| `npm start` | Inicia la aplicación compilada |
| `npm run lint` | Ejecuta ESLint |
| `npm test` | Ejecuta las pruebas con Vitest |
| `npm run db:generate` | Genera el cliente Prisma |
| `npm run db:migrate -- --name NOMBRE` | Crea y aplica una migración en desarrollo |
| `npm run db:deploy` | Aplica las migraciones existentes |
| `npm run db:studio` | Abre Prisma Studio |
| `backend\.venv\Scripts\python -m uvicorn --app-dir backend app.main:app --host 127.0.0.1 --port 8000` | Inicia el backend FastAPI en Windows desde la raíz |
| `backend\.venv\Scripts\python -m pytest backend\tests` | Ejecuta las pruebas del backend Python |
| `backend\.venv\Scripts\python -m ruff check backend\app backend\tests` | Ejecuta el linter Ruff en el backend Python |

## Modelo de datos

PostgreSQL almacena los datos propios en el esquema `app`. Las referencias musicales usan MBID de tipo UUID sin duplicar el catálogo ni exigir que MusicBrainz esté importado. El catálogo local de MusicBrainz opera en una instancia/base separada de solo lectura.

El esquema `app`, definido en `prisma/schema.prisma`, agrupa **13 tablas** en cuatro módulos:

| Módulo | Tablas | Propósito |
| --- | --- | --- |
| Usuarios | `users`, `user_preferences` | Cuentas y preferencias |
| Biblioteca personal | `user_favorite_recording`, `user_favorite_artist`, `playlist`, `playlist_track` | Favoritos, listas y sus canciones |
| Recomendaciones | `recommendation_model`, `recommendation_request`, `recommendation_seed`, `recommendation_result` | Algoritmos, versiones, solicitudes, semillas y resultados |
| Evaluación | `recommendation_event`, `user_feedback`, `recommendation_evaluation` | Interacciones, valoraciones y métricas de desempeño |

Las rutas de Next.js (`/api/me/*`, `/api/favorites/*`, `/api/recommendations` y `/api/recommendation-models`) ya operan sobre este esquema con autorización por usuario, control optimista de versión en playlists e idempotencia en solicitudes de recomendación. Consulta [docs/APP_API.md](docs/APP_API.md) y [docs/AUTH.md](docs/AUTH.md) para el detalle de contratos y sincronización.

Las posiciones de canciones y semillas empiezan en 0; el ranking de resultados empieza en 1. No se permiten canciones repetidas ni posiciones repetidas dentro de una playlist o solicitud. Los eventos y el feedback deben pertenecer al usuario de la solicitud y sus resultados deben corresponder a esa misma solicitud. El feedback usa `LIKE` o `DISLIKE`; las métricas y los parámetros se guardan como objetos JSON. Las restricciones `CHECK` viven en la migración SQL porque Prisma no las representa en su esquema.

## Hoja de ruta

| Etapa | Alcance | Estado |
| --- | --- | --- |
| 1. Núcleo y etiquetas | Usuarios, preferencias, catálogo, favoritos, playlists, CRUD y recomendaciones TF-IDF por etiquetas | Implementado (validación de latencia bajo carga pendiente) |
| 2. Grafos y relaciones | Subgrafos de MusicBrainz, Personalized PageRank con NetworkX y explorador interactivo con `react-vis-graph-wrapper` | Implementado (ver [docs/VALIDACION_ETAPAS_1_2.md](docs/VALIDACION_ETAPAS_1_2.md)) |
| 3. Combinación ponderada | Proveedor ListenBrainz, combinación ponderada `weighted_hybrid`, redistribución de pesos y diversificación por artista | Implementado (pesos definitivos pendientes de evaluación) |
| 4. Evaluación | Análisis de historial, benchmark reproducible y comparación de estrategias/pesos | Protocolo y herramientas implementados; juicios de relevancia y validación de rendimiento en curso |
| Futuro: Similitud acústica | Características acústicas, Essentia / AcousticBrainz y embeddings con `pgvector` | Fuera del alcance actual |

## Pruebas

```bash
npm test
npm run lint
npx tsc --noEmit
npm run build
backend\.venv\Scripts\python -m pytest backend\tests
backend\.venv\Scripts\python -m ruff check backend\app backend\tests
```

Las pruebas de integración con PostgreSQL requieren `TEST_DATABASE_URL` en el entorno del proceso y una base exclusiva para pruebas con las migraciones aplicadas. Sin esa variable, esas pruebas se omiten. Consulta [las instrucciones detalladas](docs/AUTH.md#pruebas-y-despliegue).

## Despliegue

Configura las variables de aplicación en producción (incluyendo `GRAPHU_REQUIRE_INTERNAL_AUTH=true` y `GRAPHU_INTERNAL_API_TOKEN` compartido entre Next.js y FastAPI), utiliza una conexión PostgreSQL adecuada para tu proveedor y configura el webhook de la instancia de producción de Clerk.

Aplica las migraciones con `npm run db:deploy` como paso de publicación y compila con `npm run build`. Si utilizas un servidor Node.js, inicia la aplicación compilada con `npm start` junto con el servicio FastAPI en ejecución y accesible mediante `BACKEND_URL`.

La generación de Prisma durante el build no necesita una conexión activa a PostgreSQL. Consulta [docs/AUTH.md](docs/AUTH.md) y [docs/backend/README.md](docs/backend/README.md#checklist-de-autenticación-interna-para-despliegues) para los detalles de conexiones, webhooks, autenticación interna y migraciones.

## Documentación

### Arquitectura, producto y diseño

- [Requisitos del proyecto](docs/REQUIEREMENTS.md): alcance funcional, arquitectura propuesta y etapas de desarrollo.
- [Plan técnico y tickets](docs/PLAN_TECNICO.md): decisiones arquitectónicas, etapas y desglose en `docs/plan-tecnico/tickets/`.
- [Definición de producto](docs/PRODUCT.md): propósito, usuarios y compromisos de marca.
- [Sistema de diseño](docs/DESIGN.md): paleta Gruvbox Dark, tipografía Geist Mono y componentes visuales.
- [Propuesta ASCII de la landing](docs/landing-ascii-recorrido.md): recorrido guiado y recursos ASCII.
- [Fuentes de portadas](docs/MUSIC_SOURCES.md): procedencia de las portadas originales usadas en la landing.

### Backend y motores de recomendación

- [Backend FastAPI y recomendador](docs/backend/README.md): puesta en marcha, variables de entorno, endpoints y estrategias.
- [Modelo de etiquetas TF-IDF](docs/backend/TAG_MODEL.md): cobertura, construcción offline por shards y contrato `tfidf_cosine`.
- [Modelo de grafo y PageRank](docs/backend/GRAPH_MODEL.md): vocabulario de relaciones, Personalized PageRank y expansión de vecinos.
- [Combinación ponderada (Etapa 3)](docs/backend/WEIGHTED_HYBRID.md): fusión de etiquetas, grafo y escuchas con `weighted_hybrid`.
- [Proveedor ListenBrainz Labs](docs/backend/LISTENBRAINZ_PROVIDER.md): contrato de similitud colaborativa, límites y caché.

### Aplicación, base de datos y operación

- [API de consultas y escritura de la app](docs/APP_API.md): endpoints autenticados de preferencias, favoritos, playlists, recomendaciones e historial.
- [Autenticación y PostgreSQL](docs/AUTH.md): configuración de Clerk, perfiles, webhooks, pruebas y despliegue.
- [Base de datos local con Docker](docs/DATABASE_LOCAL.md): puesta en marcha para el equipo, migraciones, consulta de tablas y solución de problemas.
- [Actualizar el catálogo de MusicBrainz](docs/MUSICBRAINZ_UPDATE.md): respaldo, replicación incremental, verificación y programación opcional en Docker Desktop.
- [Caché persistente de portadas](docs/COVER_CACHE.md): almacenamiento de imágenes en PostgreSQL, despliegue, verificación y mantenimiento.
- [Demo de canciones](docs/DEMO.md): flujo de exploración sin sesión, tandas y requisitos de arranque.

### Validación y evaluación

- [Validación integrada de etapas 1 y 2 (T09)](docs/VALIDACION_ETAPAS_1_2.md): evidencia de pruebas, recorridos reales y pendientes.
- [Evaluación de recomendaciones (Etapa 4)](docs/EVALUACION_RECOMENDACIONES.md): análisis de historial y comparativa controlada de estrategias y pesos.

## Contribuciones

Antes de proponer cambios, revisa los requisitos en [docs/REQUIEREMENTS.md](docs/REQUIEREMENTS.md) y las instrucciones de [AGENTS.md](AGENTS.md). Describe el problema o la funcionalidad, mantén la documentación alineada con el comportamiento implementado y ejecuta las verificaciones correspondientes al cambio.
