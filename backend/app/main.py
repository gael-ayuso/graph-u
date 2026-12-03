from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import graph_engine, hybrid_engine, tfidf_engine, weighted_engine
from . import musicbrainz as mb
from .auth import ServiceAPIError, internal_auth_status, verify_internal_auth
from .catalog_router import router as catalog_router
from .graph_expansion_router import router as graph_expansion_router
from .recommendation_common import RecommendationRequest
from .tag_recommendations import router as tag_router

app = FastAPI(title="GraphU API", version="0.1.0")


@app.exception_handler(ServiceAPIError)
def handle_service_api_error(_request: Request, error: ServiceAPIError):
    return JSONResponse(
        status_code=error.status,
        content={"detail": error.detail, "code": error.code},
    )


@app.exception_handler(mb.MusicBrainzError)
def handle_musicbrainz_error(_request: Request, error: mb.MusicBrainzError):
    status = error.status if error.status in (400, 404, 503) else 503
    return JSONResponse(
        status_code=status,
        content={"detail": "No se pudo consultar el catálogo musical.", "code": error.code},
    )


app.include_router(catalog_router)
app.include_router(graph_expansion_router)
app.include_router(tag_router)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "musicbrainz": mb.active_source(),
        "internalAuth": internal_auth_status(),
    }


@app.get("/api/music/search", dependencies=[Depends(verify_internal_auth)])
def search(q: str = "", artist: str = ""):
    title, artist = q.strip(), artist.strip()
    if (not title and not artist) or any(0 < len(v) < 2 or len(v) > 150 for v in (title, artist)):
        raise HTTPException(400, "Escribe entre 2 y 150 caracteres en canción o artista.")
    try:
        return {"songs": mb.search(title, artist)}
    except mb.MusicBrainzError as error:
        raise HTTPException(error.status, str(error))


@app.post("/api/recommendations", dependencies=[Depends(verify_internal_auth)])
def recommend(body: RecommendationRequest):
    if body.rejected_recording_ids or body.strategy in {"graph_pagerank", "weighted_hybrid"}:
        with mb.pin_catalog():
            return _recommend_impl(body)
    return _recommend_impl(body)


def _recommend_impl(body: RecommendationRequest):
    if body.strategy == "weighted_hybrid":
        return weighted_engine.recommend_weighted(
            body, tfidf_engine.recommend_tfidf, graph_engine.recommend_graph
        )
    if body.strategy == "graph_pagerank":
        return graph_engine.recommend_graph(body)
    if body.strategy == "tfidf_cosine":
        return tfidf_engine.recommend_tfidf(body)
    return hybrid_engine.recommend_hybrid(body)
