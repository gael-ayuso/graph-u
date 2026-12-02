import "server-only";

import { getDb } from "@/lib/db";
import { lockActiveUser } from "@/lib/users/active-user-lock";
import {
  CatalogError,
  normalizeMbid,
  resolveArtistByMbid,
  resolveRecordingByMbid,
} from "@/lib/music-library/catalog";
import { buildCoverProxyUrl, isCoverUuid } from "@/lib/music-library/cover-url";

export interface FavoriteTrackDto {
  id: string;
  recordingMbid: string;
  title: string;
  artistName: string;
  coverReleaseMbid: string | null;
  coverUrl: string | null;
  createdAt: string;
}

export interface FavoriteArtistDto {
  id: string;
  artistMbid: string;
  name: string;
  coverReleaseMbid: string | null;
  coverUrl: string | null;
  createdAt: string;
}

export interface FavoritesListDto {
  tracks: FavoriteTrackDto[];
  artists: FavoriteArtistDto[];
}

const COVER_NOT_FOUND_TTL_MS = 7 * 24 * 60 * 60 * 1000;

interface ParsedExplanationSong {
  title?: string;
  artist?: string;
  releaseMbid?: string | null;
  releaseGroupMbid?: string | null;
  coverUrl?: string | null;
}

function extractSongFromExplanation(explanation: unknown): ParsedExplanationSong | null {
  if (!explanation || typeof explanation !== "object" || Array.isArray(explanation)) {
    return null;
  }
  const song = (explanation as { song?: unknown }).song;
  if (!song || typeof song !== "object" || Array.isArray(song)) {
    return null;
  }
  const s = song as Record<string, unknown>;
  const title = typeof s.title === "string" ? s.title.trim() : undefined;
  const artist = typeof s.artist === "string" ? s.artist.trim() : undefined;
  const releaseMbid = isCoverUuid(s.releaseMbid) ? s.releaseMbid.trim().toLowerCase() : null;
  const releaseGroupMbid = isCoverUuid(s.releaseGroupMbid)
    ? s.releaseGroupMbid.trim().toLowerCase()
    : null;
  const coverUrl =
    typeof s.coverUrl === "string" && s.coverUrl.trim() ? s.coverUrl.trim() : null;

  if (!title && !artist && !releaseMbid && !releaseGroupMbid && !coverUrl) {
    return null;
  }
  return { title, artist, releaseMbid, releaseGroupMbid, coverUrl };
}

interface CoverCacheHint {
  status: string;
  releaseMbid: string | null;
  releaseGroupMbid: string | null;
  checkedAt: Date;
}

function resolveCachedOrProxyCover(options: {
  entityType: "recording" | "artist";
  mbid: string;
  storedCoverUrl?: string | null;
  storedReleaseMbid?: string | null;
  explanation?: ParsedExplanationSong | null;
  cacheHint?: CoverCacheHint;
}): { coverReleaseMbid: string | null; coverUrl: string | null } {
  const {
    entityType,
    mbid,
    storedCoverUrl,
    storedReleaseMbid,
    explanation,
    cacheHint,
  } = options;

  const releaseMbid =
    storedReleaseMbid ??
    explanation?.releaseMbid ??
    cacheHint?.releaseMbid ??
    null;

  if (typeof storedCoverUrl === "string" && storedCoverUrl.trim()) {
    return { coverReleaseMbid: releaseMbid, coverUrl: storedCoverUrl };
  }
  if (explanation?.coverUrl) {
    return { coverReleaseMbid: releaseMbid, coverUrl: explanation.coverUrl };
  }

  if (cacheHint) {
    if (cacheHint.status === "FOUND") {
      return {
        coverReleaseMbid: releaseMbid,
        coverUrl: buildCoverProxyUrl({
          type: entityType,
          mbid,
          releaseMbid: cacheHint.releaseMbid ?? releaseMbid,
          releaseGroupMbid: cacheHint.releaseGroupMbid,
        }),
      };
    }
    if (
      cacheHint.status === "NOT_FOUND" &&
      Date.now() - cacheHint.checkedAt.getTime() < COVER_NOT_FOUND_TTL_MS
    ) {
      return { coverReleaseMbid: releaseMbid, coverUrl: null };
    }
  }

  return {
    coverReleaseMbid: releaseMbid,
    coverUrl: buildCoverProxyUrl({
      type: entityType,
      mbid,
      releaseMbid,
      releaseGroupMbid: explanation?.releaseGroupMbid ?? null,
    }),
  };
}

export async function listUserFavorites(userId: string): Promise<FavoritesListDto> {
  const db = getDb();

  const [recordingRows, artistRows] = await Promise.all([
    db.userFavoriteRecording.findMany({
      where: { userId },
      orderBy: [{ createdAt: "desc" }, { recordingId: "asc" }],
    }),
    db.userFavoriteArtist.findMany({
      where: { userId },
      orderBy: [{ createdAt: "desc" }, { artistId: "asc" }],
    }),
  ]);

  const missingRecIds = recordingRows
    .filter((row) => !row.title?.trim() || !row.artistName?.trim())
    .map((row) => row.recordingId);

  const explanationByRecId = new Map<string, ParsedExplanationSong>();
  if (missingRecIds.length > 0) {
    const recResults = await db.recommendationResult.findMany({
      where: {
        recordingId: { in: missingRecIds },
        request: { userId },
      },
      orderBy: { createdAt: "desc" },
      distinct: ["recordingId"],
      select: { recordingId: true, explanation: true },
    });

    for (const res of recResults) {
      const parsed = extractSongFromExplanation(res.explanation);
      if (parsed) {
        explanationByRecId.set(res.recordingId.toLowerCase(), parsed);
      }
    }
  }

  // Legacy rows may lack metadata. Resolve them from local data or fall back
  // to their identifiers so catalog outages never delay the library.

  const uncachedRecIds = recordingRows
    .filter((row) => !row.coverUrl)
    .map((row) => row.recordingId.toLowerCase());
  const uncachedArtistIds = artistRows
    .filter((row) => !row.coverUrl)
    .map((row) => row.artistId.toLowerCase());

  const coverCacheMap = new Map<string, CoverCacheHint>();
  if ((uncachedRecIds.length > 0 || uncachedArtistIds.length > 0) && db.coverCache?.findMany) {
    try {
      const orClauses = [];
      if (uncachedRecIds.length > 0) {
        orClauses.push({ entityType: "recording", mbid: { in: uncachedRecIds } });
      }
      if (uncachedArtistIds.length > 0) {
        orClauses.push({ entityType: "artist", mbid: { in: uncachedArtistIds } });
      }
      const cacheRows = await db.coverCache.findMany({
        where: { OR: orClauses },
        select: {
          entityType: true,
          mbid: true,
          status: true,
          releaseMbid: true,
          releaseGroupMbid: true,
          checkedAt: true,
        },
      });
      for (const entry of cacheRows) {
        coverCacheMap.set(`${entry.entityType}:${entry.mbid.toLowerCase()}`, entry);
      }
    } catch {
      // Cache lookup is best-effort.
    }
  }

  const tracks: FavoriteTrackDto[] = recordingRows.map((row) => {
    const key = row.recordingId.toLowerCase();
    const exp = explanationByRecId.get(key);
    const cover = resolveCachedOrProxyCover({
      entityType: "recording",
      mbid: key,
      storedCoverUrl: row.coverUrl,
      storedReleaseMbid: row.coverReleaseMbid,
      explanation: exp,
      cacheHint: coverCacheMap.get(`recording:${key}`),
    });

    return {
      id: row.id,
      recordingMbid: key,
      title:
        row.title?.trim() ||
        exp?.title ||
        `Canción ${key.slice(0, 8)}`,
      artistName:
        row.artistName?.trim() ||
        exp?.artist ||
        "Artista no disponible",
      coverReleaseMbid: cover.coverReleaseMbid,
      coverUrl: cover.coverUrl,
      createdAt: row.createdAt.toISOString(),
    };
  });

  const artists: FavoriteArtistDto[] = artistRows.map((row) => {
    const key = row.artistId.toLowerCase();
    const cover = resolveCachedOrProxyCover({
      entityType: "artist",
      mbid: key,
      storedCoverUrl: row.coverUrl,
      storedReleaseMbid: row.coverReleaseMbid,
      cacheHint: coverCacheMap.get(`artist:${key}`),
    });

    return {
      id: row.id,
      artistMbid: key,
      name: row.name?.trim() || `Artista ${key.slice(0, 8)}`,
      coverReleaseMbid: cover.coverReleaseMbid,
      coverUrl: cover.coverUrl,
      createdAt: row.createdAt.toISOString(),
    };
  });

  return { tracks, artists };
}

export async function addFavoriteTrack(userId: string, rawRecordingMbid: string) {
  const normalized = normalizeMbid(rawRecordingMbid);
  const resolved = await resolveRecordingByMbid(normalized);
  const db = getDb();

  const coverReleaseMbid = resolved.coverReleaseMbid ?? null;
  const coverUrl =
    resolved.coverUrl ??
    buildCoverProxyUrl({
      type: "recording",
      mbid: resolved.recordingMbid,
      releaseMbid: coverReleaseMbid,
      releaseGroupMbid: resolved.coverReleaseGroupMbid ?? null,
    });

  return db.$transaction(async (tx) => {
    if (!(await lockActiveUser(tx, userId))) return null;

    const existing = await tx.userFavoriteRecording.findUnique({
      where: {
        userId_recordingId: { userId, recordingId: resolved.recordingMbid },
      },
    });

    const row = await tx.userFavoriteRecording.upsert({
      where: {
        userId_recordingId: { userId, recordingId: resolved.recordingMbid },
      },
      create: {
        userId,
        recordingId: resolved.recordingMbid,
        title: resolved.title,
        artistName: resolved.artistName,
        coverReleaseMbid,
        coverUrl,
      },
      update: {
        title: resolved.title,
        artistName: resolved.artistName,
        coverReleaseMbid,
        coverUrl,
      },
    });

    const track: FavoriteTrackDto = {
      id: row.id,
      recordingMbid: row.recordingId.toLowerCase(),
      title: row.title ?? resolved.title,
      artistName: row.artistName ?? resolved.artistName,
      coverReleaseMbid: row.coverReleaseMbid ?? coverReleaseMbid,
      coverUrl: row.coverUrl ?? coverUrl,
      createdAt: row.createdAt.toISOString(),
    };

    return {
      track,
      created: !existing,
      alreadyExists: Boolean(existing),
    };
  });
}

export async function removeFavoriteTrack(userId: string, rawRecordingMbid: string) {
  const mbid = normalizeMbid(rawRecordingMbid);
  const db = getDb();

  const deleted = await db.userFavoriteRecording.deleteMany({
    where: { userId, recordingId: mbid },
  });

  if (deleted.count === 0) {
    throw new CatalogError(
      "La canción no está guardada en tus favoritos.",
      404,
      "NOT_FOUND"
    );
  }

  return { deleted: true, recordingMbid: mbid };
}

export async function addFavoriteArtist(userId: string, rawArtistMbid: string) {
  const normalized = normalizeMbid(rawArtistMbid);
  const resolved = await resolveArtistByMbid(normalized);
  const db = getDb();

  const coverReleaseMbid = resolved.coverReleaseMbid ?? null;
  const coverUrl =
    resolved.coverUrl ??
    buildCoverProxyUrl({
      type: "artist",
      mbid: resolved.artistMbid,
      releaseMbid: coverReleaseMbid,
      releaseGroupMbid: resolved.coverReleaseGroupMbid ?? null,
    });

  return db.$transaction(async (tx) => {
    if (!(await lockActiveUser(tx, userId))) return null;

    const existing = await tx.userFavoriteArtist.findUnique({
      where: {
        userId_artistId: { userId, artistId: resolved.artistMbid },
      },
    });

    const row = await tx.userFavoriteArtist.upsert({
      where: {
        userId_artistId: { userId, artistId: resolved.artistMbid },
      },
      create: {
        userId,
        artistId: resolved.artistMbid,
        name: resolved.name,
        coverReleaseMbid,
        coverUrl,
      },
      update: {
        name: resolved.name,
        coverReleaseMbid,
        coverUrl,
      },
    });

    const artist: FavoriteArtistDto = {
      id: row.id,
      artistMbid: row.artistId.toLowerCase(),
      name: row.name ?? resolved.name,
      coverReleaseMbid: row.coverReleaseMbid ?? coverReleaseMbid,
      coverUrl: row.coverUrl ?? coverUrl,
      createdAt: row.createdAt.toISOString(),
    };

    return {
      artist,
      created: !existing,
      alreadyExists: Boolean(existing),
    };
  });
}

export async function removeFavoriteArtist(userId: string, rawArtistMbid: string) {
  const mbid = normalizeMbid(rawArtistMbid);
  const db = getDb();

  const deleted = await db.userFavoriteArtist.deleteMany({
    where: { userId, artistId: mbid },
  });

  if (deleted.count === 0) {
    throw new CatalogError(
      "El artista no está guardado en tus favoritos.",
      404,
      "NOT_FOUND"
    );
  }

  return { deleted: true, artistMbid: mbid };
}
