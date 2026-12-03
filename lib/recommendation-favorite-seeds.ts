import "server-only";

import { getDb } from "@/lib/db";
import { CatalogError, getCatalogArtistDetail, getCatalogRecordingDetail, getCatalogRecordingSummary } from "@/lib/music-library/catalog";
import type { CatalogRecordingSummary } from "@/lib/catalog-types";
import type { Song } from "@/lib/musicbrainz-types";

const PER_SOURCE = 10;
const MAX_SEEDS = 10;
const ARTIST_RECORDING_LIMIT = 5;
const CATALOG_CONCURRENCY = 5;

export type FavoriteSeedSource =
  | { type: "favoriteRecording" }
  | { type: "like" }
  | { type: "favoriteArtist"; artistId: string };

export type FavoriteSeed = { recordingId: string; song: Song; sources: FavoriteSeedSource[] };
export type FavoriteSeedDiagnostics = {
  catalogFailures: string[];
  artistsWithoutEligibleRecording: string[];
  artistsSearchLimited: string[];
};

const lower = (value: string) => value.toLowerCase();
const isMissing = (error: unknown) => error instanceof CatalogError && error.code === "NOT_FOUND";

type Candidate = { recordingId: string; source: FavoriteSeedSource };

async function mapLimited<T, R>(values: T[], fn: (value: T) => Promise<R>): Promise<R[]> {
  const results = new Array<R>(values.length);
  let next = 0;
  await Promise.all(Array.from({ length: Math.min(CATALOG_CONCURRENCY, values.length) }, async () => {
    while (next < values.length) {
      const index = next++;
      results[index] = await fn(values[index]);
    }
  }));
  return results;
}

function toSong(item: CatalogRecordingSummary): Song {
  return {
    id: lower(item.recordingMbid), title: item.title, artist: item.artistName,
    release: item.releaseTitle, duration: item.durationMs, comment: item.comment,
    releaseMbid: item.releaseMbid, releaseGroupMbid: item.releaseGroupMbid, coverUrl: item.coverUrl,
  };
}

/**
 * The caller must supply the authenticated application's user ID, never a client-provided ID.
 * Database failures propagate: a failed feedback read must not silently re-enable rejections.
 */
export async function resolveFavoriteSeeds(userId: string): Promise<{
  seeds: FavoriteSeed[];
  diagnostics: FavoriteSeedDiagnostics;
}> {
  if (!userId) throw new Error("An authenticated user is required");
  const db = getDb();
  const rejectedRows = await db.userRecordingFeedback.findMany({
    where: { userId, value: "DISLIKE" }, select: { recordingId: true },
  });
  const rejected = new Set(rejectedRows.map((row) => lower(row.recordingId)));
  const [favorites, artists, likes] = await Promise.all([
    db.userFavoriteRecording.findMany({
      where: { userId, recordingId: { notIn: [...rejected] } },
      select: { recordingId: true, createdAt: true },
      orderBy: [{ createdAt: "desc" }, { recordingId: "asc" }], take: PER_SOURCE,
    }),
    db.userFavoriteArtist.findMany({
      where: { userId }, select: { artistId: true, createdAt: true },
      orderBy: [{ createdAt: "desc" }, { artistId: "asc" }], take: PER_SOURCE,
    }),
    // The current projection has no timestamp. Its latest feedback event supplies
    // recency; the projection remains authoritative for the current value.
    db.$queryRaw<Array<{ recordingId: string }>>`
      SELECT feedback."recordingId" FROM "app"."user_recording_feedback" feedback
      LEFT JOIN LATERAL (
        SELECT event."createdAt" FROM "app"."recommendation_event" event
        JOIN "app"."recommendation_result" result
          ON result."id" = event."resultId" AND result."requestId" = event."requestId"
        WHERE event."userId" = feedback."userId" AND event."type" = 'FEEDBACK'
          AND result."recordingId" = feedback."recordingId"
          AND event."metadata"->'value' IN ('"LIKE"'::jsonb, '"DISLIKE"'::jsonb, 'null'::jsonb)
        ORDER BY event."createdAt" DESC, event."id" DESC LIMIT 1
      ) latest ON true
      WHERE feedback."userId" = ${userId} AND feedback."value" = 'LIKE'
      ORDER BY latest."createdAt" DESC NULLS LAST, feedback."recordingId" ASC
      LIMIT 10
    `,
  ]);
  const diagnostics: FavoriteSeedDiagnostics = { catalogFailures: [], artistsWithoutEligibleRecording: [], artistsSearchLimited: [] };
  const artistCandidates = await mapLimited(artists, async ({ artistId }): Promise<Candidate | null> => {
    const savedArtistId = lower(artistId);
    let detail;
    try { detail = await getCatalogArtistDetail(savedArtistId); }
    catch (error) {
      if (!isMissing(error)) diagnostics.catalogFailures.push(`artist:${savedArtistId}`);
      return null;
    }
    const artistMbid = lower(detail.artistMbid);
    const eligible = detail.topRecordings.filter((item) => !rejected.has(lower(item.recordingMbid)));
    const checked = eligible.slice(0, ARTIST_RECORDING_LIMIT);
    for (const recording of checked) {
      try {
        const track = await getCatalogRecordingDetail(recording.recordingMbid);
        if (rejected.has(lower(track.recordingMbid))) continue;
        if (!track.artists.some((credit) => lower(credit.artistMbid) === artistMbid)) continue;
        if (!track.releases.some((release) => release.status?.toLowerCase() === "official")) continue;
        return { recordingId: lower(track.recordingMbid), source: { type: "favoriteArtist", artistId: savedArtistId } };
      } catch (error) {
        if (!isMissing(error)) diagnostics.catalogFailures.push(`recording:${lower(recording.recordingMbid)}`);
      }
    }
    // T02 exposes a bounded sample, without a completeness flag. Even a short
    // or entirely rejected sample cannot prove the artist has no other tracks.
    diagnostics.artistsSearchLimited.push(savedArtistId);
    return null;
  });
  const groups: Candidate[][] = [
    favorites.map(({ recordingId }) => ({ recordingId: lower(recordingId), source: { type: "favoriteRecording" } })),
    artistCandidates.filter((candidate): candidate is Candidate => candidate !== null),
    likes.map(({ recordingId }) => ({ recordingId: lower(recordingId), source: { type: "like" } })),
  ];
  const ordered: Candidate[] = [];
  for (let i = 0; i < PER_SOURCE; i++) for (const group of groups) if (group[i]) ordered.push(group[i]);
  const ids = [...new Set(ordered.map((candidate) => candidate.recordingId))];
  const summaries = await mapLimited(ids, async (id) => {
    try { return await getCatalogRecordingSummary(id); }
    catch (error) {
      if (!isMissing(error)) diagnostics.catalogFailures.push(`recording:${id}`);
      return null;
    }
  });
  const byId = new Map(ids.map((id, index) => [id, summaries[index]]));
  const selected = new Map<string, FavoriteSeed>();
  for (const candidate of ordered) {
    const summary = byId.get(candidate.recordingId);
    if (!summary || !summary.title.trim() || !summary.artistName.trim()) continue;
    const song = toSong(summary);
    if (rejected.has(song.id)) continue;
    let seed = selected.get(song.id);
    if (!seed) {
      if (selected.size >= MAX_SEEDS) continue;
      seed = { recordingId: song.id, song, sources: [] };
      selected.set(song.id, seed);
    }
    if (!seed.sources.some((source) => source.type === candidate.source.type &&
      (source.type !== "favoriteArtist" || (candidate.source.type === "favoriteArtist" && source.artistId === candidate.source.artistId)))) {
      seed.sources.push(candidate.source);
    }
  }
  diagnostics.catalogFailures.sort();
  diagnostics.artistsWithoutEligibleRecording.sort();
  diagnostics.artistsSearchLimited.sort();
  return { seeds: [...selected.values()], diagnostics };
}
