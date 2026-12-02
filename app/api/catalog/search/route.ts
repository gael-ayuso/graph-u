import { unstable_rethrow } from "next/navigation";
import type { CatalogSearchEntityType } from "@/lib/catalog-types";
import { CatalogError, searchCatalog } from "@/lib/music-library/catalog";

const NO_STORE_HEADERS = { "Cache-Control": "no-store" };

function parseEntityType(raw: string | null): CatalogSearchEntityType | null {
  const normalized = (raw ?? "recording").trim().toLowerCase();
  if (
    normalized === "recording" ||
    normalized === "artist" ||
    normalized === "album"
  ) {
    return normalized;
  }
  return null;
}

function parseIntInRange(
  raw: string | null,
  fallback: number,
  min: number,
  max: number
): number | null {
  if (raw === null || raw === "") return fallback;
  if (!/^\d+$/.test(raw)) return null;
  const parsed = Number(raw);
  if (!Number.isSafeInteger(parsed) || parsed < min || parsed > max) {
    return null;
  }
  return parsed;
}

export async function GET(request: Request) {
  try {
    const params = new URL(request.url).searchParams;
    const type = parseEntityType(params.get("type"));
    if (!type) {
      return Response.json(
        {
          error: "El parámetro type debe ser 'recording', 'artist' o 'album'.",
          code: "INVALID_ENTITY_TYPE",
        },
        { status: 400, headers: NO_STORE_HEADERS }
      );
    }

    const limit = parseIntInRange(params.get("limit"), 20, 1, 50);
    if (limit === null) {
      return Response.json(
        {
          error: "El parámetro limit debe ser un entero entre 1 y 50.",
          code: "INVALID_QUERY",
        },
        { status: 400, headers: NO_STORE_HEADERS }
      );
    }

    const offset = parseIntInRange(params.get("offset"), 0, 0, 200);
    if (offset === null) {
      return Response.json(
        {
          error: "El parámetro offset debe ser un entero entre 0 y 200.",
          code: "INVALID_QUERY",
        },
        { status: 400, headers: NO_STORE_HEADERS }
      );
    }

    const q = (params.get("q") ?? "").trim();
    const artist = (params.get("artist") ?? "").trim();
    const officialOnly = params.get("officialOnly") === "true";

    if (type === "artist") {
      if (q.length < 2 || q.length > 150) {
        return Response.json(
          {
            error: "Escribe entre 2 y 150 caracteres para buscar artistas.",
            code: "INVALID_QUERY",
          },
          { status: 400, headers: NO_STORE_HEADERS }
        );
      }
    } else if (
      (!q && !artist) ||
      (q && q.length < 2) ||
      (artist && artist.length < 2) ||
      q.length > 150 ||
      artist.length > 150
    ) {
      const label = type === "album" ? "álbum o artista" : "canción o artista";
      return Response.json(
        {
          error: `Escribe entre 2 y 150 caracteres en ${label}.`,
          code: "INVALID_QUERY",
        },
        { status: 400, headers: NO_STORE_HEADERS }
      );
    }

    const data = await searchCatalog({
      type,
      q,
      artist: type === "artist" ? "" : artist,
      limit,
      offset,
      officialOnly,
    });

    return Response.json(data, { headers: NO_STORE_HEADERS });
  } catch (error) {
    unstable_rethrow(error);
    if (error instanceof CatalogError) {
      return Response.json(
        { error: error.message, code: error.code },
        {
          status: error.status,
          headers:
            error.status === 503
              ? { ...NO_STORE_HEADERS, "Retry-After": "3" }
              : NO_STORE_HEADERS,
        }
      );
    }
    return Response.json(
      {
        error: "El catálogo musical no está disponible temporalmente.",
        code: "CATALOG_UNAVAILABLE",
      },
      { status: 503, headers: { ...NO_STORE_HEADERS, "Retry-After": "3" } }
    );
  }
}
