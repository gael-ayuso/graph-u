import "server-only";

import type {
  CatalogAlbumDetail,
  CatalogAlbumSummary,
  CatalogArtistDetail,
  CatalogArtistSummary,
  CatalogRecordingDetail,
  CatalogRecordingSummary,
  CatalogSearchEntityType,
  CatalogSearchItem,
  CatalogSearchResponse,
} from "@/lib/catalog-types";
import {
  backendFetch,
  getBackendBaseUrl,
  MusicBrainzError,
} from "@/lib/musicbrainz";
import { buildCoverProxyUrl } from "@/lib/music-library/cover-url";

const UUID_REGEX = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DEFAULT_LIMIT = 20;
const MAX_LIMIT = 50;
const MAX_OFFSET = 200;
const CATALOG_TIMEOUT_MS = 12_000;

export type CatalogErrorCode =
  | "INVALID_MBID"
  | "INVALID_QUERY"
  | "NOT_FOUND"
  | "CATALOG_UNAVAILABLE"
  | "CATALOG_TIMEOUT";

export class CatalogError extends Error {
  constructor(
    message: string,
    public readonly status: 400 | 404 | 503,
    public readonly code: CatalogErrorCode
  ) {
    super(message);
    this.name = "CatalogError";
  }
}

export interface CatalogRecording {
  recordingMbid: string;
  title: string;
  artistName: string;
  artistMbid: string | null;
  durationMs: number | null;
  comment: string | null;
  coverReleaseMbid: string | null;
  coverReleaseGroupMbid: string | null;
  coverUrl: string | null;
}

export interface CatalogArtist {
  artistMbid: string;
  name: string;
  sortName: string | null;
  comment: string | null;
  coverReleaseMbid: string | null;
  coverReleaseGroupMbid: string | null;
  coverUrl: string | null;
}

export interface CoverTarget {
  releaseMbid: string | null;
  releaseGroupMbid: string | null;
}

export function isValidMbid(value: string): boolean {
  return typeof value === "string" && UUID_REGEX.test(value.trim());
}

export function normalizeMbid(value: string): string {
  if (typeof value !== "string") {
    throw new CatalogError("El identificador MBID no es válido.", 400, "INVALID_MBID");
  }
  const trimmed = value.trim();
  if (!UUID_REGEX.test(trimmed)) {
    throw new CatalogError("El identificador MBID no es válido.", 400, "INVALID_MBID");
  }
  return trimmed.toLowerCase();
}

export function isCatalogConfigured(): boolean {
  return Boolean(getBackendBaseUrl());
}

function clampLimit(limit?: number): number {
  if (typeof limit !== "number" || !Number.isFinite(limit)) {
    return DEFAULT_LIMIT;
  }
  return Math.max(1, Math.min(MAX_LIMIT, Math.trunc(limit)));
}

function clampOffset(offset?: number): number {
  if (typeof offset !== "number" || !Number.isFinite(offset)) {
    return 0;
  }
  return Math.max(0, Math.min(MAX_OFFSET, Math.trunc(offset)));
}

function mapBackendCatalogError(error: unknown): CatalogError {
  if (error instanceof CatalogError) {
    return error;
  }
  if (error instanceof MusicBrainzError) {
    if (error.status === 400) {
      const code: CatalogErrorCode =
        error.code === "INVALID_MBID" ? "INVALID_MBID" : "INVALID_QUERY";
      return new CatalogError(error.message, 400, code);
    }
    if (error.status === 404 || error.code === "NOT_FOUND") {
      return new CatalogError(error.message, 404, "NOT_FOUND");
    }
    if (error.code === "CATALOG_TIMEOUT") {
      return new CatalogError(
        "La consulta al catálogo musical tardó demasiado. Intenta de nuevo.",
        503,
        "CATALOG_TIMEOUT"
      );
    }
    return new CatalogError(
      "El catálogo musical no está disponible temporalmente.",
      503,
      "CATALOG_UNAVAILABLE"
    );
  }
  return new CatalogError(
    "El catálogo musical no está disponible temporalmente.",
    503,
    "CATALOG_UNAVAILABLE"
  );
}

async function fetchCatalogBackend<T>(path: string): Promise<T> {
  if (!isCatalogConfigured()) {
    throw new CatalogError(
      "El catálogo musical no está configurado.",
      503,
      "CATALOG_UNAVAILABLE"
    );
  }
  try {
    return await backendFetch<T>(path, undefined, CATALOG_TIMEOUT_MS);
  } catch (error) {
    throw mapBackendCatalogError(error);
  }
}

function normalizeOptionalMbid(value: string | null | undefined): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed ? trimmed.toLowerCase() : null;
}

function enrichRecordingSummary(
  item: Omit<CatalogRecordingSummary, "coverUrl">
): CatalogRecordingSummary {
  const recordingMbid = item.recordingMbid.toLowerCase();
  const coverReleaseMbid = normalizeOptionalMbid(item.coverReleaseMbid);
  const coverReleaseGroupMbid = normalizeOptionalMbid(item.coverReleaseGroupMbid);
  return {
    ...item,
    entityType: "recording",
    recordingMbid,
    artistMbid: normalizeOptionalMbid(item.artistMbid),
    releaseMbid: normalizeOptionalMbid(item.releaseMbid),
    releaseGroupMbid: normalizeOptionalMbid(item.releaseGroupMbid),
    coverReleaseMbid,
    coverReleaseGroupMbid,
    coverUrl:
      coverReleaseMbid || coverReleaseGroupMbid
        ? buildCoverProxyUrl({
            type: "recording",
            mbid: recordingMbid,
            releaseMbid: coverReleaseMbid,
            releaseGroupMbid: coverReleaseGroupMbid,
          })
        : null,
  };
}

function enrichArtistSummary(
  item: Omit<CatalogArtistSummary, "coverUrl">
): CatalogArtistSummary {
  const artistMbid = item.artistMbid.toLowerCase();
  const coverReleaseMbid = normalizeOptionalMbid(item.coverReleaseMbid);
  const coverReleaseGroupMbid = normalizeOptionalMbid(item.coverReleaseGroupMbid);
  return {
    ...item,
    entityType: "artist",
    artistMbid,
    coverReleaseMbid,
    coverReleaseGroupMbid,
    coverUrl:
      coverReleaseMbid || coverReleaseGroupMbid
        ? buildCoverProxyUrl({
            type: "artist",
            mbid: artistMbid,
            releaseMbid: coverReleaseMbid,
            releaseGroupMbid: coverReleaseGroupMbid,
          })
        : null,
  };
}

function enrichAlbumSummary(
  item: Omit<CatalogAlbumSummary, "coverUrl">
): CatalogAlbumSummary {
  const releaseGroupMbid = item.releaseGroupMbid.toLowerCase();
  const coverReleaseMbid = normalizeOptionalMbid(item.coverReleaseMbid);
  const coverReleaseGroupMbid =
    normalizeOptionalMbid(item.coverReleaseGroupMbid) ?? releaseGroupMbid;
  return {
    ...item,
    entityType: "release-group",
    releaseGroupMbid,
    artistMbid: normalizeOptionalMbid(item.artistMbid),
    representativeReleaseMbid: normalizeOptionalMbid(item.representativeReleaseMbid),
    coverReleaseMbid,
    coverReleaseGroupMbid,
    coverUrl: buildCoverProxyUrl({
      type: "release-group",
      mbid: releaseGroupMbid,
      releaseMbid: coverReleaseMbid,
      releaseGroupMbid: coverReleaseGroupMbid,
    }),
  };
}

function toLegacyCatalogRecording(
  item: Pick<
    CatalogRecordingSummary,
    | "recordingMbid"
    | "title"
    | "artistName"
    | "artistMbid"
    | "durationMs"
    | "comment"
    | "coverReleaseMbid"
    | "coverReleaseGroupMbid"
    | "coverUrl"
  >
): CatalogRecording {
  return {
    recordingMbid: item.recordingMbid,
    title: item.title,
    artistName: item.artistName,
    artistMbid: item.artistMbid,
    durationMs: typeof item.durationMs === "number" ? item.durationMs : null,
    comment: item.comment || null,
    coverReleaseMbid: item.coverReleaseMbid,
    coverReleaseGroupMbid: item.coverReleaseGroupMbid,
    coverUrl: item.coverUrl,
  };
}

function toLegacyCatalogArtist(
  item: Pick<
    CatalogArtistSummary,
    | "artistMbid"
    | "name"
    | "sortName"
    | "comment"
    | "coverReleaseMbid"
    | "coverReleaseGroupMbid"
    | "coverUrl"
  >
): CatalogArtist {
  return {
    artistMbid: item.artistMbid,
    name: item.name,
    sortName: item.sortName || null,
    comment: item.comment || null,
    coverReleaseMbid: item.coverReleaseMbid,
    coverReleaseGroupMbid: item.coverReleaseGroupMbid,
    coverUrl: item.coverUrl,
  };
}

export async function searchCatalog<T extends CatalogSearchItem = CatalogSearchItem>(options: {
  type: CatalogSearchEntityType;
  q?: string;
  artist?: string;
  limit?: number;
  offset?: number;
  officialOnly?: boolean;
}): Promise<CatalogSearchResponse<T>> {
  const cleanQ = typeof options.q === "string" ? options.q.trim() : "";
  const cleanArtist = typeof options.artist === "string" ? options.artist.trim() : "";
  const safeLimit = clampLimit(options.limit);
  const safeOffset = clampOffset(options.offset);

  const params = new URLSearchParams({
    type: options.type,
    q: cleanQ,
    limit: String(safeLimit),
    offset: String(safeOffset),
  });
  if (cleanArtist) {
    params.set("artist", cleanArtist);
  }
  if (options.officialOnly) {
    params.set("officialOnly", "true");
  }

  const raw = await fetchCatalogBackend<CatalogSearchResponse<CatalogSearchItem>>(
    `/api/catalog/search?${params.toString()}`
  );

  const items = raw.items.map((item) => {
    if (options.type === "artist") {
      return enrichArtistSummary(item as CatalogArtistSummary);
    }
    if (options.type === "album") {
      return enrichAlbumSummary(item as CatalogAlbumSummary);
    }
    return enrichRecordingSummary(item as CatalogRecordingSummary);
  }) as T[];

  const rawNext = raw.pagination.nextOffset;
  const canAdvance =
    Boolean(raw.pagination.hasMore) &&
    items.length > 0 &&
    typeof rawNext === "number" &&
    Number.isSafeInteger(rawNext) &&
    rawNext > raw.pagination.offset &&
    rawNext <= MAX_OFFSET;

  return {
    ...raw,
    pagination: {
      ...raw.pagination,
      count: items.length,
      hasMore: canAdvance,
      nextOffset: canAdvance ? rawNext : null,
    },
    items,
  };
}

export async function getCatalogRecordingSummary(
  recordingMbid: string
): Promise<CatalogRecordingSummary> {
  const mbid = normalizeMbid(recordingMbid);
  const raw = await fetchCatalogBackend<Omit<CatalogRecordingSummary, "coverUrl">>(
    `/api/catalog/recordings/${mbid}/summary`
  );
  return enrichRecordingSummary(raw);
}

export async function getCatalogArtistSummary(
  artistMbid: string
): Promise<CatalogArtistSummary> {
  const mbid = normalizeMbid(artistMbid);
  const raw = await fetchCatalogBackend<Omit<CatalogArtistSummary, "coverUrl">>(
    `/api/catalog/artists/${mbid}/summary`
  );
  return enrichArtistSummary(raw);
}

export async function getCatalogRecordingDetail(
  recordingMbid: string
): Promise<CatalogRecordingDetail> {
  const mbid = normalizeMbid(recordingMbid);
  const raw = await fetchCatalogBackend<Omit<CatalogRecordingDetail, "coverUrl">>(
    `/api/catalog/recordings/${mbid}`
  );
  const canonicalMbid = raw.recordingMbid.toLowerCase();
  const coverReleaseMbid = normalizeOptionalMbid(raw.coverReleaseMbid);
  const coverReleaseGroupMbid = normalizeOptionalMbid(raw.coverReleaseGroupMbid);
  return {
    ...raw,
    entityType: "recording",
    recordingMbid: canonicalMbid,
    artistMbid: normalizeOptionalMbid(raw.artistMbid),
    coverReleaseMbid,
    coverReleaseGroupMbid,
    coverUrl:
      coverReleaseMbid || coverReleaseGroupMbid
        ? buildCoverProxyUrl({
            type: "recording",
            mbid: canonicalMbid,
            releaseMbid: coverReleaseMbid,
            releaseGroupMbid: coverReleaseGroupMbid,
          })
        : null,
  };
}

export async function getCatalogArtistDetail(
  artistMbid: string
): Promise<CatalogArtistDetail> {
  const mbid = normalizeMbid(artistMbid);
  const raw = await fetchCatalogBackend<Omit<CatalogArtistDetail, "coverUrl">>(
    `/api/catalog/artists/${mbid}`
  );
  const canonicalMbid = raw.artistMbid.toLowerCase();
  const coverReleaseMbid = normalizeOptionalMbid(raw.coverReleaseMbid);
  const coverReleaseGroupMbid = normalizeOptionalMbid(raw.coverReleaseGroupMbid);
  return {
    ...raw,
    entityType: "artist",
    artistMbid: canonicalMbid,
    albums: (raw.albums ?? []).map((album) => enrichAlbumSummary(album)),
    topRecordings: (raw.topRecordings ?? []).map((rec) =>
      enrichRecordingSummary(rec)
    ),
    coverReleaseMbid,
    coverReleaseGroupMbid,
    coverUrl:
      coverReleaseMbid || coverReleaseGroupMbid
        ? buildCoverProxyUrl({
            type: "artist",
            mbid: canonicalMbid,
            releaseMbid: coverReleaseMbid,
            releaseGroupMbid: coverReleaseGroupMbid,
          })
        : null,
  };
}

export async function getCatalogAlbumDetail(
  releaseGroupMbid: string
): Promise<CatalogAlbumDetail> {
  const mbid = normalizeMbid(releaseGroupMbid);
  const raw = await fetchCatalogBackend<Omit<CatalogAlbumDetail, "coverUrl">>(
    `/api/catalog/albums/${mbid}`
  );
  const canonicalMbid = raw.releaseGroupMbid.toLowerCase();
  const coverReleaseMbid = normalizeOptionalMbid(raw.coverReleaseMbid);
  const coverReleaseGroupMbid =
    normalizeOptionalMbid(raw.coverReleaseGroupMbid) ?? canonicalMbid;
  return {
    ...raw,
    entityType: "release-group",
    releaseGroupMbid: canonicalMbid,
    artistMbid: normalizeOptionalMbid(raw.artistMbid),
    coverReleaseMbid,
    coverReleaseGroupMbid,
    coverUrl: buildCoverProxyUrl({
      type: "release-group",
      mbid: canonicalMbid,
      releaseMbid: coverReleaseMbid,
      releaseGroupMbid: coverReleaseGroupMbid,
    }),
  };
}

// ---------------------------------------------------------------------------
// API compatible con favoritos, playlists y proxy de portadas (consolidada en FastAPI)
// ---------------------------------------------------------------------------

export async function resolveRecordingByMbid(
  recordingMbid: string
): Promise<CatalogRecording> {
  const summary = await getCatalogRecordingSummary(recordingMbid);
  return toLegacyCatalogRecording(summary);
}

export async function resolveArtistByMbid(
  artistMbid: string
): Promise<CatalogArtist> {
  const summary = await getCatalogArtistSummary(artistMbid);
  return toLegacyCatalogArtist(summary);
}

export async function searchCatalogRecordings(
  query: string,
  artist?: string,
  limit = DEFAULT_LIMIT
): Promise<CatalogRecording[]> {
  const cleanTitle = typeof query === "string" ? query.trim() : "";
  const cleanArtist = typeof artist === "string" ? artist.trim() : "";
  if (!cleanTitle && !cleanArtist) {
    return [];
  }
  const response = await searchCatalog<CatalogRecordingSummary>({
    type: "recording",
    q: cleanTitle,
    artist: cleanArtist,
    limit: clampLimit(limit),
    offset: 0,
  });
  return response.items.map(toLegacyCatalogRecording);
}

export async function searchCatalogArtists(
  query: string,
  limit = DEFAULT_LIMIT
): Promise<CatalogArtist[]> {
  const cleanQuery = typeof query === "string" ? query.trim() : "";
  if (!cleanQuery) {
    return [];
  }
  const response = await searchCatalog<CatalogArtistSummary>({
    type: "artist",
    q: cleanQuery,
    limit: clampLimit(limit),
    offset: 0,
  });
  return response.items.map(toLegacyCatalogArtist);
}

async function fetchCoverTarget(
  entityType: "recording" | "artist" | "release-group",
  mbid: string
): Promise<CoverTarget> {
  const canonical = normalizeMbid(mbid);
  const raw = await fetchCatalogBackend<CoverTarget>(
    `/api/catalog/covers/${entityType}/${canonical}`
  );
  return {
    releaseMbid: normalizeOptionalMbid(raw.releaseMbid),
    releaseGroupMbid:
      normalizeOptionalMbid(raw.releaseGroupMbid) ??
      (entityType === "release-group" ? canonical : null),
  };
}

export async function resolveRecordingCoverTarget(
  recordingMbid: string
): Promise<CoverTarget> {
  return fetchCoverTarget("recording", recordingMbid);
}

export async function resolveArtistCoverTarget(
  artistMbid: string
): Promise<CoverTarget> {
  return fetchCoverTarget("artist", artistMbid);
}

export async function resolveReleaseGroupCoverTarget(
  releaseGroupMbid: string
): Promise<CoverTarget> {
  return fetchCoverTarget("release-group", releaseGroupMbid);
}
