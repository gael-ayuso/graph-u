import { beforeEach, describe, expect, it, vi } from "vitest";
import { resolveFavoriteSeeds } from "@/lib/recommendation-favorite-seeds";
import { CatalogError } from "@/lib/music-library/catalog";

const mocks = vi.hoisted(() => ({
  db: { userRecordingFeedback: { findMany: vi.fn() }, userFavoriteRecording: { findMany: vi.fn() },
    userFavoriteArtist: { findMany: vi.fn() }, $queryRaw: vi.fn() },
  artist: vi.fn(), detail: vi.fn(), summary: vi.fn(),
}));
vi.mock("@/lib/db", () => ({ getDb: () => mocks.db }));
vi.mock("@/lib/music-library/catalog", () => ({
  CatalogError: class extends Error {
    constructor(message: string, public status: number, public code: string) { super(message); }
  },
  getCatalogArtistDetail: mocks.artist, getCatalogRecordingDetail: mocks.detail, getCatalogRecordingSummary: mocks.summary,
}));
const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const summary = (n: number) => ({ recordingMbid: id(n), title: `Song ${n}`, artistName: "Artist", releaseTitle: null,
  durationMs: 1000, comment: null, releaseMbid: null, releaseGroupMbid: null, coverUrl: null });
const favorite = (n: number) => ({ recordingId: id(n), createdAt: new Date() });
const artist = (n: number) => ({ artistId: id(n), createdAt: new Date() });
const artistDetail = (n: number, recordings: number[]) => ({ artistMbid: id(n), topRecordings: recordings.map(summary) });
const recordingDetail = (n: number, credits: number[], official = true) => ({ recordingMbid: id(n),
  artists: credits.map((artistId) => ({ artistMbid: id(artistId) })),
  releases: [{ status: official ? "Official" : "Bootleg" }] });

beforeEach(() => {
  vi.resetAllMocks();
  mocks.db.userRecordingFeedback.findMany.mockResolvedValue([]);
  mocks.db.userFavoriteRecording.findMany.mockResolvedValue([]);
  mocks.db.userFavoriteArtist.findMany.mockResolvedValue([]);
  mocks.db.$queryRaw.mockResolvedValue([]);
  mocks.summary.mockImplementation(async (mbid: string) => summary(Number(mbid.slice(-12))));
});

describe("resolveFavoriteSeeds", () => {
  it("interleaves sources, deduplicates and retains all provenance, continuing after duplicates", async () => {
    mocks.db.userFavoriteRecording.findMany.mockResolvedValue([favorite(1), favorite(2)]);
    mocks.db.userFavoriteArtist.findMany.mockResolvedValue([artist(100)]);
    mocks.db.$queryRaw.mockResolvedValue([{ recordingId: id(1) }, { recordingId: id(3) }]);
    mocks.artist.mockResolvedValue(artistDetail(100, [1]));
    mocks.detail.mockResolvedValue(recordingDetail(1, [100]));
    const result = await resolveFavoriteSeeds("user-a");
    expect(result.seeds.map((seed) => seed.recordingId)).toEqual([id(1), id(2), id(3)]);
    expect(result.seeds[0]).toMatchObject({ song: { id: id(1), title: "Song 1", duration: 1000 },
      sources: [{ type: "favoriteRecording" }, { type: "favoriteArtist", artistId: id(100) }, { type: "like" }] });
    expect(mocks.db.userFavoriteRecording.findMany).toHaveBeenCalledWith(expect.objectContaining({
      where: { userId: "user-a", recordingId: { notIn: [] } }, take: 10,
      orderBy: [{ createdAt: "desc" }, { recordingId: "asc" }],
    }));
    expect(mocks.db.userFavoriteArtist.findMany).toHaveBeenCalledWith(expect.objectContaining({ where: { userId: "user-a" }, take: 10 }));
    expect(mocks.db.$queryRaw.mock.calls[0][1]).toBe("user-a");
  });

  it("rejects disliked recordings and checks real credits and official releases", async () => {
    mocks.db.userRecordingFeedback.findMany.mockResolvedValue([{ recordingId: id(1) }]);
    mocks.db.userFavoriteArtist.findMany.mockResolvedValue([artist(100)]);
    mocks.artist.mockResolvedValue(artistDetail(100, [1, 2, 3, 4]));
    mocks.detail.mockImplementation(async (mbid: string) => {
      const n = Number(mbid.slice(-12));
      return recordingDetail(n, [n === 2 ? 101 : 100], n !== 3);
    });
    expect((await resolveFavoriteSeeds("user-a")).seeds.map((seed) => seed.recordingId)).toEqual([id(4)]);
    expect(mocks.detail.mock.calls.map(([mbid]) => mbid)).toEqual([id(2), id(3), id(4)]);
    expect(mocks.db.userFavoriteRecording.findMany.mock.calls[0][0].where.recordingId.notIn).toEqual([id(1)]);
  });

  it("enforces ten unique seeds and preserves provenance from later duplicate candidates", async () => {
    mocks.db.userFavoriteRecording.findMany.mockResolvedValue(Array.from({ length: 10 }, (_, i) => favorite(i + 1)));
    mocks.db.$queryRaw.mockResolvedValue(Array.from({ length: 10 }, (_, i) => ({ recordingId: id(i + 11) })).concat([{ recordingId: id(1) }]));
    const result = await resolveFavoriteSeeds("user-a");
    expect(result.seeds).toHaveLength(10);
    expect(result.seeds.map((seed) => seed.recordingId)).toEqual([1, 11, 2, 12, 3, 13, 4, 14, 5, 15].map(id));
  });

  it("keeps useful seeds and reports catalog failures and a bounded artist search", async () => {
    mocks.db.userFavoriteRecording.findMany.mockResolvedValue([favorite(1), favorite(2)]);
    mocks.db.userFavoriteArtist.findMany.mockResolvedValue([artist(100), artist(101)]);
    mocks.artist.mockImplementation(async (mbid: string) => {
      if (mbid === id(100)) throw Error("unavailable");
      return artistDetail(101, [10, 11, 12, 13, 14, 15]);
    });
    mocks.detail.mockImplementation(async (mbid: string) => recordingDetail(Number(mbid.slice(-12)), [999]));
    mocks.summary.mockImplementation(async (mbid: string) => { if (mbid === id(2)) throw Error("unavailable"); return summary(1); });
    const result = await resolveFavoriteSeeds("user-a");
    expect(result.seeds.map((seed) => seed.recordingId)).toEqual([id(1)]);
    expect(result.diagnostics).toEqual({ catalogFailures: [`artist:${id(100)}`, `recording:${id(2)}`],
      artistsWithoutEligibleRecording: [], artistsSearchLimited: [id(101)] });
    expect(mocks.detail).toHaveBeenCalledTimes(5);
  });

  it("returns empty for an empty library and propagates feedback read failures", async () => {
    expect((await resolveFavoriteSeeds("user-a")).seeds).toEqual([]);
    mocks.db.userRecordingFeedback.findMany.mockRejectedValueOnce(Error("database unavailable"));
    await expect(resolveFavoriteSeeds("user-a")).rejects.toThrow("database unavailable");
  });
});

it("adds provenance even when a duplicate occurs after the ten-seed cap", async () => {
  mocks.db.userFavoriteRecording.findMany.mockResolvedValue(Array.from({ length: 10 }, (_, i) => favorite(i + 1)));
  mocks.db.$queryRaw.mockResolvedValue([...Array.from({ length: 9 }, (_, i) => ({ recordingId: id(i + 11) })), { recordingId: id(1) }]);
  const { seeds } = await resolveFavoriteSeeds("user-a");
  expect(seeds).toHaveLength(10);
  expect(seeds[0].sources).toEqual([{ type: "favoriteRecording" }, { type: "like" }]);
});

it("does not emit a rejected canonical redirect or claim an incomplete artist sample is exhaustive", async () => {
  mocks.db.userRecordingFeedback.findMany.mockResolvedValue([{ recordingId: id(9) }]);
  mocks.db.userFavoriteRecording.findMany.mockResolvedValue([favorite(1)]);
  mocks.db.userFavoriteArtist.findMany.mockResolvedValue([artist(100)]);
  mocks.artist.mockResolvedValue(artistDetail(100, [2]));
  mocks.detail.mockResolvedValue(recordingDetail(2, [101]));
  mocks.summary.mockResolvedValue(summary(9));
  const result = await resolveFavoriteSeeds("user-a");
  expect(result.seeds).toEqual([]);
  expect(result.diagnostics.artistsWithoutEligibleRecording).toEqual([]);
  expect(result.diagnostics.artistsSearchLimited).toEqual([id(100)]);
});

it("treats a missing recording as absent, but reports temporary catalog errors", async () => {
  mocks.db.userFavoriteRecording.findMany.mockResolvedValue([favorite(1), favorite(2)]);
  mocks.summary.mockImplementation(async (mbid: string) => {
    if (mbid === id(1)) throw new CatalogError("missing", 404, "NOT_FOUND");
    throw new CatalogError("unavailable", 503, "CATALOG_UNAVAILABLE");
  });
  const { seeds, diagnostics } = await resolveFavoriteSeeds("user-a");
  expect(seeds).toEqual([]);
  expect(diagnostics.catalogFailures).toEqual([`recording:${id(2)}`]);
});

it("does not report a single missing favorite as a catalog outage", async () => {
  mocks.db.userFavoriteRecording.findMany.mockResolvedValue([favorite(1)]);
  mocks.summary.mockRejectedValue(new CatalogError("missing", 404, "NOT_FOUND"));
  const result = await resolveFavoriteSeeds("user-a");
  expect(result.seeds).toEqual([]);
  expect(result.diagnostics.catalogFailures).toEqual([]);
});

it("marks a fully rejected twenty-recording artist sample as limited", async () => {
  mocks.db.userRecordingFeedback.findMany.mockResolvedValue(Array.from({ length: 20 }, (_, i) => ({ recordingId: id(i + 1) })));
  mocks.db.userFavoriteArtist.findMany.mockResolvedValue([artist(100)]);
  mocks.artist.mockResolvedValue(artistDetail(100, Array.from({ length: 20 }, (_, i) => i + 1)));
  const { seeds, diagnostics } = await resolveFavoriteSeeds("user-a");
  expect(seeds).toEqual([]);
  expect(diagnostics.artistsSearchLimited).toEqual([id(100)]);
  expect(diagnostics.artistsWithoutEligibleRecording).toEqual([]);
  expect(mocks.detail).not.toHaveBeenCalled();
});

it("does not call missing artists or recordings an outage", async () => {
  mocks.db.userFavoriteArtist.findMany.mockResolvedValue([artist(100), artist(101)]);
  mocks.artist.mockImplementation(async (mbid: string) => {
    if (mbid === id(100)) throw new CatalogError("missing", 404, "NOT_FOUND");
    return artistDetail(101, [1]);
  });
  mocks.detail.mockRejectedValue(new CatalogError("missing", 404, "NOT_FOUND"));
  const { diagnostics } = await resolveFavoriteSeeds("user-a");
  expect(diagnostics.catalogFailures).toEqual([]);
  expect(diagnostics.artistsSearchLimited).toEqual([id(101)]);
});
