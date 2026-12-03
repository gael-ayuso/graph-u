import "server-only";

import { AppQueryError, notFound, pageResult, pagination, playlistPageResult, playlistPagination, readApp, resourceId, type AppQuery } from "@/lib/app-api";
import { buildCoverProxyUrl } from "@/lib/music-library/cover-url";

type PlaylistContext = { params: Promise<{ playlistId: string }> };
type RecommendationContext = { params: Promise<{ requestId: string }> };
const modelSummary = { id: true, name: true, version: true } as const;

function parsePlaylistCursor(value: string): { createdAt: Date; id: string } {
  try {
    if (value.length > 512 || !/^[A-Za-z0-9_-]+$/.test(value)) throw new Error();
    const parsed: unknown = JSON.parse(Buffer.from(value, "base64url").toString("utf8"));
    if (!Array.isArray(parsed) || parsed.length !== 2 || typeof parsed[0] !== "string" || typeof parsed[1] !== "string") throw new Error();
    const createdAt = new Date(parsed[0]);
    if (!Number.isFinite(createdAt.getTime()) || createdAt.toISOString() !== parsed[0]) throw new Error();
    return { createdAt, id: resourceId(parsed[1]) };
  } catch {
    throw new AppQueryError("El cursor de playlists no es válido.", 400);
  }
}

export function preferences(request: Request) {
  return readApp(request, async ({ db, userId }) => ({
    preferences: await db.userPreferences.findUnique({ where: { userId } }),
  }));
}

export function favoriteRecordings(request: Request) {
  return readApp(request, async ({ db, userId, searchParams }) => {
    const page = pagination(searchParams);
    const rows = await db.userFavoriteRecording.findMany({
      where: { userId }, orderBy: [{ createdAt: "desc" }, { recordingId: "asc" }],
      take: page.take, skip: page.skip,
    });
    return pageResult(rows, page);
  });
}

export function favoriteArtists(request: Request) {
  return readApp(request, async ({ db, userId, searchParams }) => {
    const page = pagination(searchParams);
    const rows = await db.userFavoriteArtist.findMany({
      where: { userId }, orderBy: [{ createdAt: "desc" }, { artistId: "asc" }],
      take: page.take, skip: page.skip,
    });
    return pageResult(rows, page);
  });
}

export function playlists(request: Request) {
  return readApp(request, async ({ db, userId, searchParams }) => {
    const cursorModes = searchParams.getAll("cursorMode");
    const cursors = searchParams.getAll("cursor");
    const cursorMode = cursorModes.length === 1 && cursorModes[0] === "1";
    if (cursorModes.length > 1 || (cursorModes.length && !cursorMode) || cursors.length > 1 ||
        (cursors.length > 0 && !cursorMode) || (cursorMode && searchParams.has("offset"))) {
      throw new AppQueryError("La paginación de playlists no es válida.", 400);
    }
    const page = playlistPagination(searchParams);
    const cursor = cursors.length ? parsePlaylistCursor(cursors[0]) : null;
    const rows = await db.playlist.findMany({
      where: {
        userId,
        ...(cursor ? { OR: [
          { createdAt: { lt: cursor.createdAt } },
          { createdAt: cursor.createdAt, id: { gt: cursor.id } },
        ] } : {}),
      }, orderBy: [{ createdAt: "desc" }, { id: "asc" }],
      include: {
        _count: { select: { tracks: true } },
        tracks: {
          take: 4,
          orderBy: { position: "asc" },
          select: { recordingId: true, coverReleaseMbid: true, coverUrl: true },
        },
      },
      take: page.take, skip: cursorMode ? 0 : page.skip,
    });
    const paged = playlistPageResult(rows, page);
    return {
      ...paged,
      ...(cursorMode ? { pagination: {
        ...paged.pagination,
        nextOffset: null,
        nextCursor: paged.pagination.hasMore && paged.items.length
          ? Buffer.from(JSON.stringify([paged.items[paged.items.length - 1].createdAt.toISOString(), paged.items[paged.items.length - 1].id])).toString("base64url")
          : null,
      } } : {}),
      items: paged.items.map((row) => {
        const previewTracks = Array.isArray((row as { tracks?: unknown }).tracks)
          ? (row as { tracks: Array<{ recordingId: string; coverReleaseMbid?: string | null; coverUrl?: string | null }> }).tracks
          : null;
        if (!previewTracks) {
          return row;
        }
        const previewCovers = previewTracks
          .map(
            (track) =>
              track.coverUrl ??
              buildCoverProxyUrl({
                type: "recording",
                mbid: track.recordingId,
                releaseMbid: track.coverReleaseMbid ?? null,
              })
          )
          .filter((url): url is string => Boolean(url));
        const rest = { ...(row as Record<string, unknown>) };
        delete rest.tracks;
        return {
          ...rest,
          previewCovers,
        };
      }),
    };
  });
}

export function playlist(request: Request, { params }: PlaylistContext) {
  return readApp(request, async ({ db, userId }) => {
    const id = resourceId((await params).playlistId);
    const row = await db.playlist.findFirst({
      where: { id, userId }, include: { _count: { select: { tracks: true } } },
    });
    if (!row) notFound();
    return { playlist: row };
  });
}

export function playlistTracks(request: Request, { params }: PlaylistContext) {
  return readApp(request, async ({ db, userId, searchParams }) => {
    const playlistId = resourceId((await params).playlistId);
    const page = pagination(searchParams);
    const owner = await db.playlist.findFirst({ where: { id: playlistId, userId }, select: { id: true } });
    if (!owner) notFound();
    const rows = await db.playlistTrack.findMany({
      where: { playlistId, playlist: { userId } }, orderBy: { position: "asc" },
      take: page.take, skip: page.skip,
    });
    return pageResult(rows, page);
  });
}

export function recommendationModels(request: Request) {
  return readApp(request, async ({ db, searchParams }) => {
    const page = pagination(searchParams);
    const rows = await db.recommendationModel.findMany({
      where: { active: true }, select: modelSummary,
      orderBy: [{ name: "asc" }, { version: "asc" }, { id: "asc" }],
      take: page.take, skip: page.skip,
    });
    return pageResult(rows, page);
  });
}

export function recommendationRequests(request: Request) {
  return readApp(request, async ({ db, userId, searchParams }) => {
    const page = pagination(searchParams);
    const rows = await db.recommendationRequest.findMany({
      where: { userId }, orderBy: [{ createdAt: "desc" }, { id: "asc" }],
      include: { model: { select: modelSummary }, _count: { select: { seeds: true, results: true } } },
      take: page.take, skip: page.skip,
    });
    return pageResult(rows, page);
  });
}

export function recommendationRequest(request: Request, { params }: RecommendationContext) {
  return readApp(request, async ({ db, userId }) => {
    const id = resourceId((await params).requestId);
    const row = await db.recommendationRequest.findFirst({
      where: { id, userId },
      include: {
        model: { select: modelSummary },
        _count: { select: { seeds: true, results: true, events: true, feedback: true, evaluations: true } },
      },
    });
    if (!row) notFound();
    return { recommendation: row };
  });
}

async function ownedRequest({ db, userId }: AppQuery, params: RecommendationContext["params"]) {
  const requestId = resourceId((await params).requestId);
  const owner = await db.recommendationRequest.findFirst({ where: { id: requestId, userId }, select: { id: true } });
  if (!owner) notFound();
  return requestId;
}

export function recommendationSeeds(request: Request, { params }: RecommendationContext) {
  return readApp(request, async (context) => {
    const page = pagination(context.searchParams);
    const requestId = await ownedRequest(context, params);
    const rows = await context.db.recommendationSeed.findMany({
      where: { requestId, request: { userId: context.userId } }, orderBy: { position: "asc" },
      take: page.take, skip: page.skip,
    });
    return pageResult(rows, page);
  });
}

export function recommendationResults(request: Request, { params }: RecommendationContext) {
  return readApp(request, async (context) => {
    const page = pagination(context.searchParams);
    const requestId = await ownedRequest(context, params);
    const rows = await context.db.recommendationResult.findMany({
      where: { requestId, request: { userId: context.userId } }, orderBy: { rank: "asc" },
      take: page.take, skip: page.skip,
    });
    return pageResult(rows, page);
  });
}

export function recommendationEvents(request: Request, { params }: RecommendationContext) {
  return readApp(request, async (context) => {
    const page = pagination(context.searchParams);
    const requestId = await ownedRequest(context, params);
    const rows = await context.db.recommendationEvent.findMany({
      where: { requestId, userId: context.userId }, orderBy: [{ createdAt: "desc" }, { id: "asc" }],
      take: page.take, skip: page.skip,
    });
    return pageResult(rows, page);
  });
}

export function recommendationFeedback(request: Request, { params }: RecommendationContext) {
  return readApp(request, async (context) => {
    const page = pagination(context.searchParams);
    const requestId = await ownedRequest(context, params);
    const rows = await context.db.userFeedback.findMany({
      where: { requestId, userId: context.userId }, orderBy: [{ createdAt: "desc" }, { id: "asc" }],
      take: page.take, skip: page.skip,
    });
    return pageResult(rows, page);
  });
}

export function recommendationEvaluations(request: Request, { params }: RecommendationContext) {
  return readApp(request, async (context) => {
    const page = pagination(context.searchParams);
    const requestId = await ownedRequest(context, params);
    const rows = await context.db.recommendationEvaluation.findMany({
      where: { requestId, request: { userId: context.userId } }, orderBy: [{ createdAt: "desc" }, { id: "asc" }],
      take: page.take, skip: page.skip,
    });
    return pageResult(rows, page);
  });
}
