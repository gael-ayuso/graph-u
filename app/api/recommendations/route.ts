import { MusicBrainzError, recommendSongs } from "@/lib/musicbrainz";
import { unstable_rethrow } from "next/navigation";
import { getCurrentUserProfile } from "@/lib/users/current-user";
import { getDb } from "@/lib/db";
import { extractUserPreferences } from "@/lib/users/profile-settings";
import { completeRecommendation, failRecommendation, RecommendationRequestError, reserveRecommendation } from "@/lib/recommendation-requests";
import { resolveFavoriteSeeds } from "@/lib/recommendation-favorite-seeds";
import { validateExplorationResponse } from "@/lib/recommendation-exploration-validation";
import type { ExcludedVersion, RecommendationOptions } from "@/lib/musicbrainz-types";

const MBID = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i;
const ids = (value: unknown, max: number): value is string[] =>
  Array.isArray(value) && value.length <= max && value.every((id) => typeof id === "string" && MBID.test(id));

export async function POST(request: Request) {
  const body = await request.json().catch(() => null);
  const seeds: unknown = body?.seeds;
  const excludeArtists: unknown = body?.excludeArtists === undefined ? [] : body.excludeArtists;
  const excludeRecordings: unknown = body?.excludeRecordings === undefined ? [] : body.excludeRecordings;
  const excludeVersions: unknown = body?.excludeVersions === undefined ? [] : body.excludeVersions;
  const limit: unknown = body?.limit === undefined ? 10 : body.limit;
  const maxResults: unknown = body?.maxResults === undefined ? 30 : body.maxResults;
  const source = body?.source ?? "manual";
  const key = body?.idempotencyKey ?? null;
  const strategy = body?.strategy ?? "hybrid";
  if (source !== "manual" && source !== "favorites") return Response.json({ error: "Origen no válido." }, { status: 400 });
  if (key !== null && (typeof key !== "string" || !key.trim() || key.length > 128)) return Response.json({ error: "Clave de idempotencia no válida." }, { status: 400 });
  if (strategy !== "hybrid" && strategy !== "tfidf_cosine" && strategy !== "graph_pagerank" && strategy !== "weighted_hybrid") return Response.json({ error: "Estrategia no válida." }, { status: 400 });
  if (source === "favorites" && seeds !== undefined) return Response.json({ error: "Elige favoritos o semillas manuales." }, { status: 400 });
  if (source === "manual" && (!ids(seeds, 10) || !seeds.length)) {
    return Response.json({ error: "Elige entre 1 y 10 canciones." }, { status: 400 });
  }
  if (!ids(excludeArtists, 200)) {
    return Response.json({ error: "La lista de artistas ya vistos no es válida." }, { status: 400 });
  }
  if (!ids(excludeRecordings, 200)) {
    return Response.json({ error: "La lista de canciones ya vistas no es válida." }, { status: 400 });
  }
  if (!Array.isArray(excludeVersions) || excludeVersions.length > 200 || !excludeVersions.every((version: unknown) => {
    if (!version || typeof version !== "object" || Array.isArray(version)) return false;
    const { artistId, title } = version as Record<string, unknown>;
    return typeof artistId === "string" && MBID.test(artistId) && typeof title === "string" && title.trim().length > 0;
  })) {
    return Response.json({ error: "La lista de versiones ya vistas no es válida." }, { status: 400 });
  }
  if (typeof limit !== "number" || !Number.isInteger(limit) || limit < 1 || limit > 30) {
    return Response.json({ error: "El límite debe ser un entero entre 1 y 30." }, { status: 400 });
  }
  if (typeof maxResults !== "number" || !Number.isInteger(maxResults) || maxResults < 1 || maxResults > 30) {
    return Response.json({ error: "La capacidad debe ser un entero entre 1 y 30." }, { status: 400 });
  }

  let canonicalSeeds = source === "manual" ? (seeds as string[]).map((id) => id.toLowerCase()) : [];
  const canonicalArtists = excludeArtists.map((id) => id.toLowerCase());
  const options: RecommendationOptions = {
    limit,
    excludeRecordings: excludeRecordings.map((id) => id.toLowerCase()),
    excludeVersions: (excludeVersions as ExcludedVersion[]).map(({ artistId, title }) => ({ artistId: artistId.toLowerCase(), title })),
  };
  const forwardedOptions: RecommendationOptions = {
    ...(body.limit !== undefined ? { limit: options.limit } : {}),
    ...(body.excludeRecordings !== undefined ? { excludeRecordings: options.excludeRecordings } : {}),
    ...(body.excludeVersions !== undefined ? { excludeVersions: options.excludeVersions } : {}),
  };
  if (strategy !== "hybrid") forwardedOptions.strategy = strategy;
  let reservation: { id: string; attempt: string } | null = null;
  let reservedUserId: string | null = null;
  try {
    const user = await getCurrentUserProfile();
    if (!user && (source === "favorites" || key !== null)) return Response.json({ error: "Inicia sesión para usar esta función." }, { status: 401 });
    if (user) {
      const pending = await reserveRecommendation(user.id, key, { source, seeds: canonicalSeeds, excludeArtists: canonicalArtists, excludeRecordings: options.excludeRecordings, excludeVersions: options.excludeVersions, limit, limitSpecified: body.limit !== undefined, maxResults, strategy });
      if (pending.replay) return Response.json(pending.replay, { headers: { "Cache-Control": "private, no-store" } });
      reservation = pending;
      reservedUserId = user.id;
    }
    let favoriteContext: Awaited<ReturnType<typeof resolveFavoriteSeeds>> | undefined;
    if (source === "favorites" && user) {
      favoriteContext = await resolveFavoriteSeeds(user.id);
      canonicalSeeds = favoriteContext.seeds.map((seed) => seed.recordingId);
      if (!canonicalSeeds.length && favoriteContext.diagnostics.catalogFailures.length) {
        throw new RecommendationRequestError("No se pudieron consultar tus favoritos en el catálogo. Inténtalo de nuevo.", 503, "FAVORITES_CATALOG_UNAVAILABLE");
      }
    }
    if (user) {
      const db = getDb();
      const [preferences, rejected] = await Promise.all([
        db.userPreferences.findUnique({ where: { userId: user.id } }),
        db.userRecordingFeedback.findMany({
          where: { userId: user.id, value: "DISLIKE" },
          select: { recordingId: true },
        }),
      ]);
      if (rejected.length) {
        options.rejectedRecordingIds = rejected.map(({ recordingId }) => recordingId);
        forwardedOptions.rejectedRecordingIds = options.rejectedRecordingIds;
      }
      if (favoriteContext) {
        const rejectedSeeds = new Set(rejected.map(({ recordingId }) => recordingId.toLowerCase()));
        favoriteContext.seeds = favoriteContext.seeds.filter((seed) => !rejectedSeeds.has(seed.recordingId.toLowerCase()));
        canonicalSeeds = favoriteContext.seeds.map((seed) => seed.recordingId);
      }
      const saved = extractUserPreferences(preferences?.settings);
      options.discoveryMode = saved.discoveryMode;
      options.allowExplicit = saved.allowExplicit;
      options.preferredTags = saved.preferredTags;
      options.limit = Math.min(body.limit === undefined ? saved.defaultLimit : limit, maxResults);
      forwardedOptions.discoveryMode = options.discoveryMode;
      forwardedOptions.allowExplicit = options.allowExplicit;
      forwardedOptions.preferredTags = options.preferredTags;
      forwardedOptions.limit = options.limit;
    } else if (body.maxResults !== undefined) {
      options.limit = Math.min(limit, maxResults);
      forwardedOptions.limit = options.limit;
    }
    const data = canonicalSeeds.length ? await recommendSongs(canonicalSeeds, canonicalArtists, forwardedOptions) : {
      seedTags: [], recommendations: [], seedResults: [], graph: { nodes: [], edges: [] },
    };
    const rejectedIds = new Set(forwardedOptions.rejectedRecordingIds);
    if (rejectedIds.size && data.recommendations.some(({ song }) => rejectedIds.has(song.id.toLowerCase()))) {
      throw new MusicBrainzError("No se pudo aplicar el filtro de tus votos. Int?ntalo de nuevo.", 503);
    }
    const enriched = favoriteContext ? { ...data, resolvedSeeds: favoriteContext.seeds, diagnostics: favoriteContext.diagnostics } : data;
    if (strategy !== "weighted_hybrid" && canonicalSeeds.length && !data.recommendations.length && data.seedResults?.some((seed) => seed.status === "unavailable")) {
      throw new MusicBrainzError("No se pudo consultar el catálogo para algunas semillas. Inténtalo de nuevo.", 503, "SEEDS_UNAVAILABLE");
    }
    try {
      const actualStrategy = (data as { strategy?: unknown }).strategy;
      if (canonicalSeeds.length && ((strategy !== "hybrid" && actualStrategy !== strategy) ||
        (strategy === "hybrid" && actualStrategy !== undefined && actualStrategy !== "hybrid"))) throw new Error("strategy mismatch");
      validateExplorationResponse(enriched, {
        kind: "start", strategy, ...(source === "favorites" ? { source } : {}),
        seeds: [...new Set(canonicalSeeds)].map((id) => ({ id, title: "", artist: "", release: null, duration: null, comment: null })),
        excludeArtists: canonicalArtists, excludeRecordings: [...(options.excludeRecordings ?? []), ...rejectedIds],
        excludeVersions: options.excludeVersions ?? [], limit: options.limit ?? limit,
      });
    } catch {
      throw new MusicBrainzError("La respuesta del motor musical no es válida. Inténtalo de nuevo.", 503, "INVALID_RECOMMENDATION_RESPONSE");
    }
    return Response.json(user && reservation ? await completeRecommendation(user.id, reservation.id, reservation.attempt, canonicalSeeds,
      { excludeArtists: canonicalArtists, ...options, strategy, source, ...(favoriteContext ? { resolvedSeeds: favoriteContext.seeds } : {}) }, enriched) : enriched,
      { headers: { "Cache-Control": "private, no-store" } });
  } catch (error) {
    unstable_rethrow(error);
    if (reservation && reservedUserId) await failRecommendation(reservedUserId, reservation.id, reservation.attempt).catch(() => {});
    if (error instanceof RecommendationRequestError) return Response.json({ error: error.message, code: error.code }, { status: error.status, headers: { "Cache-Control": "private, no-store" } });
    if (error instanceof MusicBrainzError) {
      return Response.json({ error: error.message, ...(error.code ? { code: error.code } : {}) }, { status: error.status, headers: { "Cache-Control": "private, no-store" } });
    }
    return Response.json({ error: "No se pudieron generar recomendaciones. Inténtalo de nuevo." }, { status: 502 });
  }
}
