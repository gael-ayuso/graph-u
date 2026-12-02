import "server-only";
import type { RecommendationOptions, RecommendationResponse, Song } from "./musicbrainz-types";

export const INTERNAL_AUTH_HEADER = "X-GraphU-Internal-Token";

export class MusicBrainzError extends Error {
  constructor(
    message: string,
    public readonly status: number,
    public readonly code?: string
  ) {
    super(message);
    this.name = "MusicBrainzError";
  }
}

export function getBackendBaseUrl(): string {
  const configured = process.env.BACKEND_URL;
  if (configured === undefined) {
    return "http://127.0.0.1:8000";
  }
  return configured.trim().replace(/\/+$/, "");
}

export function buildInternalBackendHeaders(
  extra?: HeadersInit
): Record<string, string> {
  const headers: Record<string, string> = {};
  if (extra) {
    new Headers(extra).forEach((value, key) => {
      headers[key] = value;
    });
  }
  const internalToken = process.env.GRAPHU_INTERNAL_API_TOKEN?.trim();
  if (internalToken) {
    headers[INTERNAL_AUTH_HEADER] = internalToken;
  }
  return headers;
}

function isTimeoutError(error: unknown): boolean {
  if (!(error instanceof Error)) return false;
  return (
    error.name === "TimeoutError" ||
    error.name === "AbortError" ||
    error.message.toLowerCase().includes("timed out")
  );
}

// FastAPI (backend/) concentra el acceso a MusicBrainz y las recomendaciones.
export async function backendFetch<T>(
  path: string,
  init?: RequestInit,
  timeoutMs = 60_000
): Promise<T> {
  const baseUrl = getBackendBaseUrl();
  if (!baseUrl) {
    throw new MusicBrainzError(
      "El backend musical de GraphU no está configurado.",
      503,
      "CATALOG_UNAVAILABLE"
    );
  }

  const headers = buildInternalBackendHeaders(init?.headers);
  const requestInit: RequestInit = {
    ...init,
    cache: "no-store",
    signal: AbortSignal.timeout(timeoutMs),
  };
  if (Object.keys(headers).length > 0) {
    requestInit.headers = headers;
  }

  let response: Response;
  try {
    response = await fetch(`${baseUrl}${path}`, requestInit);
  } catch (error) {
    if (isTimeoutError(error)) {
      throw new MusicBrainzError(
        "La consulta al catálogo musical tardó demasiado. Inténtalo de nuevo.",
        503,
        "CATALOG_TIMEOUT"
      );
    }
    throw new MusicBrainzError(
      "No se pudo conectar con el backend de GraphU. Comprueba que esté en ejecución.",
      503,
      "CATALOG_UNAVAILABLE"
    );
  }

  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const code =
      data && typeof data.code === "string" ? data.code : undefined;
    if (response.status === 401 || response.status === 403) {
      throw new MusicBrainzError(
        "No se pudo autenticar la comunicación interna con el servicio musical.",
        503,
        "CATALOG_UNAVAILABLE"
      );
    }
    if (response.status >= 500) {
      if (code === "TFIDF_LOCAL_CATALOG_REQUIRED") {
        throw new MusicBrainzError(
          "Esta búsqueda requiere el catálogo local para comprobar todas las exclusiones. Inténtalo cuando esté disponible.",
          503,
          code,
        );
      }
      if (code === "RECOMMENDATION_LOCAL_CATALOG_REQUIRED") {
        throw new MusicBrainzError(
          "Esta búsqueda requiere el catálogo local para comprobar todas las exclusiones. Inténtalo cuando esté disponible.",
          503,
          code,
        );
      }
      if (code === "CATALOG_TIMEOUT") {
        throw new MusicBrainzError(
          "La consulta al catálogo musical tardó demasiado. Inténtalo de nuevo.",
          503,
          "CATALOG_TIMEOUT"
        );
      }
      if (code === "INTERNAL_AUTH_MISCONFIGURED") {
        throw new MusicBrainzError(
          "El servicio musical no está disponible temporalmente.",
          503,
          "CATALOG_UNAVAILABLE"
        );
      }
      const safeDetail =
        code === "CATALOG_UNAVAILABLE" && data && typeof data.detail === "string"
          ? data.detail
          : "El backend de GraphU no pudo completar la solicitud.";
      throw new MusicBrainzError(safeDetail, 503, code ?? "CATALOG_UNAVAILABLE");
    }
    const detail =
      data && typeof data.detail === "string"
        ? data.detail
        : "El backend de GraphU no pudo completar la solicitud.";
    throw new MusicBrainzError(detail, response.status, code);
  }
  return data as T;
}

export async function searchSongs(title: string, artist: string): Promise<Song[]> {
  const params = new URLSearchParams({ q: title, artist });
  return (await backendFetch<{ songs: Song[] }>(`/api/music/search?${params}`)).songs;
}

export async function recommendSongs(
  seeds: string[],
  excludeArtists: string[] = [],
  options: RecommendationOptions = {}
): Promise<RecommendationResponse> {
  return backendFetch<RecommendationResponse>(
    "/api/recommendations",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ seeds, excludeArtists, ...options }),
    },
    180_000 // Presupuesto backend de 45 s + finalizar una consulta/reintento ya en curso.
  );
}
