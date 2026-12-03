import { randomUUID } from "node:crypto";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MusicBrainzError, recommendSongs, searchSongs } from "@/lib/musicbrainz";
import { POST } from "@/app/api/recommendations/route";
import { buildExplorationResponse, makeSong } from "@/tests/fixtures/recommendation-exploration";
import { buildPageRankResponse } from "@/tests/fixtures/graph-pagerank";

const { getCurrentUserProfile, reserveRecommendation, completeRecommendation, failRecommendation, findPreferences, findRejected } = vi.hoisted(() => ({
  getCurrentUserProfile: vi.fn().mockResolvedValue(null),
  reserveRecommendation: vi.fn().mockResolvedValue({ id: "reserved", attempt: "attempt", replay: null }),
  completeRecommendation: vi.fn(),
  failRecommendation: vi.fn().mockResolvedValue(undefined),
  findPreferences: vi.fn().mockResolvedValue(null),
  findRejected: vi.fn().mockResolvedValue([]),
}));

vi.mock("@/lib/users/current-user", () => ({ getCurrentUserProfile }));
vi.mock("@/lib/recommendation-requests", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/recommendation-requests")>(),
  reserveRecommendation, completeRecommendation, failRecommendation,
}));
vi.mock("@/lib/db", () => ({ getDb: () => ({ userPreferences: { findUnique: findPreferences }, userRecordingFeedback: { findMany: findRejected } }) }));

const fetchMock = vi.fn();
vi.stubGlobal("fetch", fetchMock);
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const seed = "7f575ec7-2b2a-4065-b6b9-97d1c587066a";
const artistId = "11111111-2222-3333-4444-555555555555";
const recordingId = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
const emptyResponse = () => buildExplorationResponse({
  seeds: [makeSong(1, { id: seed })], recommendations: [],
});

describe("GraphU backend client", () => {
  afterEach(() => {
    fetchMock.mockReset();
  });

  it("forwards searches to FastAPI preserving accents", async () => {
    fetchMock.mockResolvedValueOnce(json({ songs: [] }));
    expect(await searchSongs("", "Björk")).toEqual([]);
    expect(fetchMock.mock.calls[0][0]).toBe("http://127.0.0.1:8000/api/music/search?q=&artist=Bj%C3%B6rk");
  });

  it("reports an unreachable backend as retryable without leaking details", async () => {
    fetchMock.mockRejectedValueOnce(new Error("ECONNREFUSED 127.0.0.1"));
    const error = await searchSongs("Reckoner", "").catch((e) => e);
    expect(error).toBeInstanceOf(MusicBrainzError);
    expect(error.status).toBe(503);
    expect(error.message).not.toContain("ECONNREFUSED");
  });

  it("passes backend messages through and maps server errors to 503", async () => {
    fetchMock.mockResolvedValueOnce(json({ detail: "Sin etiquetas." }, 422));
    await expect(recommendSongs([seed])).rejects.toMatchObject({ status: 422, message: "Sin etiquetas." });
    fetchMock.mockResolvedValueOnce(json({ detail: [{ msg: "x" }] }, 500));
    await expect(recommendSongs([seed])).rejects.toMatchObject({ status: 503 });
  });

  it("handles non-JSON backend errors with a safe fallback", async () => {
    fetchMock.mockResolvedValueOnce(new Response("<html>502 Bad Gateway</html>", { status: 502 }));
    await expect(recommendSongs([seed])).rejects.toMatchObject({
      status: 503, message: "El backend de GraphU no pudo completar la solicitud.",
    });
    fetchMock.mockResolvedValueOnce(new Response("Not Found", { status: 404 }));
    await expect(searchSongs("Reckoner", "")).rejects.toMatchObject({
      status: 404, message: "El backend de GraphU no pudo completar la solicitud.",
    });
  });

  it("allows recommendations to finish the backend budget without extending search timeouts", async () => {
    const timeout = vi.spyOn(AbortSignal, "timeout");
    fetchMock.mockResolvedValueOnce(json(emptyResponse()));
    await recommendSongs([seed]);
    expect(timeout).toHaveBeenLastCalledWith(180_000);
    fetchMock.mockResolvedValueOnce(json({ songs: [] }));
    await searchSongs("Reckoner", "");
    expect(timeout).toHaveBeenLastCalledWith(60_000);
  });

  it("forwards recommendation options to FastAPI alongside seeds and excludeArtists", async () => {
    fetchMock.mockResolvedValueOnce(json(emptyResponse()));
    await recommendSongs([seed], [artistId], {
      limit: 15,
      discoveryMode: "adventurous",
      excludeRecordings: [recordingId],
      excludeVersions: [{ artistId, title: "Echoes" }],
    });
    expect(fetchMock.mock.calls[0][0]).toBe("http://127.0.0.1:8000/api/recommendations");
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      seeds: [seed],
      excludeArtists: [artistId],
      limit: 15,
      discoveryMode: "adventurous",
      excludeRecordings: [recordingId],
      excludeVersions: [{ artistId, title: "Echoes" }],
    });
  });
});

describe("recommendations endpoint", () => {
  afterEach(() => {
    fetchMock.mockReset();
    getCurrentUserProfile.mockReset().mockResolvedValue(null);
    reserveRecommendation.mockReset().mockResolvedValue({ id: "reserved", attempt: "attempt", replay: null });
    completeRecommendation.mockReset();
    failRecommendation.mockReset().mockResolvedValue(undefined);
    findPreferences.mockReset().mockResolvedValue(null);
    findRejected.mockReset().mockResolvedValue([]);
  });

  const post = (body: unknown) =>
    POST(new Request("http://localhost/api/recommendations", { method: "POST", body: JSON.stringify(body) }));

  it("forwards weighted hybrid and accepts an empty result when all sources lack data", async () => {
    const signal = { status: "empty", modelVersion: null, datasetVersion: null };
    const data = { ...emptyResponse(), strategy: "weighted_hybrid", modelVersion: "weighted-hybrid-v1", datasetVersion: `weighted-sha256:${"a".repeat(64)}`,
      blend: { policy: "request_available_max_v1", diversification: "artist_rounds_v1", weights: { tags: 0.5, graph: 0.3, listens: 0.2 }, effectiveWeights: { tags: 0, graph: 0, listens: 0 }, signals: { tags: signal, graph: signal, listens: signal } } };
    fetchMock.mockResolvedValueOnce(json(data));
    const result = await post({ seeds: [seed], strategy: "weighted_hybrid" });
    expect(result.status).toBe(200);
    expect(await result.json()).toEqual(data);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body).strategy).toBe("weighted_hybrid");
  });

  it("does not silently switch weighted hybrid to the legacy strategy", async () => {
    fetchMock.mockResolvedValueOnce(json(emptyResponse()));
    const result = await post({ seeds: [seed], strategy: "weighted_hybrid" });
    expect(result.status).toBe(503);
    expect((await result.json()).code).toBe("INVALID_RECOMMENDATION_RESPONSE");
  });

  it("forwards PageRank to FastAPI and returns the directed relation graph intact", async () => {
    const data = buildPageRankResponse([makeSong(1, { id: seed })], makeSong(2, { id: recordingId }), artistId);
    fetchMock.mockResolvedValueOnce(json(data));

    const response = await post({ seeds: [seed], strategy: "graph_pagerank", limit: 3 });

    expect(response.status).toBe(200);
    expect(await response.json()).toEqual(data);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(new URL(url).pathname).toBe("/api/recommendations");
    expect(JSON.parse(init.body)).toMatchObject({ seeds: [seed], strategy: "graph_pagerank", limit: 3 });
    expect(reserveRecommendation).not.toHaveBeenCalled();
  });

  it("forwards the full rejection list for the signed-in account independently of history", async () => {
    const rejected = Array.from({ length: 201 }, () => ({ recordingId: randomUUID() }));
    const data = emptyResponse();
    getCurrentUserProfile.mockResolvedValueOnce({ id: "owner-a" }).mockResolvedValueOnce({ id: "owner-b" });
    findRejected.mockResolvedValueOnce(rejected).mockResolvedValueOnce([]);
    fetchMock.mockImplementation(async () => json(data));
    completeRecommendation.mockResolvedValue(data);
    const body = { seeds: [seed], excludeRecordings: Array(200).fill(seed), rejectedRecordingIds: [seed] };

    expect((await post(body)).status).toBe(200);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toMatchObject({
      excludeRecordings: body.excludeRecordings,
      rejectedRecordingIds: rejected.map((row) => row.recordingId),
    });
    expect(findRejected.mock.calls.map(([query]) => query.where)).toEqual([{ userId: "owner-a", value: "DISLIKE" }]);
    expect((await post(body)).status).toBe(200);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).not.toHaveProperty("rejectedRecordingIds");
    expect(findRejected.mock.calls[1][0].where).toEqual({ userId: "owner-b", value: "DISLIKE" });

    expect((await post(body)).status).toBe(200);
    expect(JSON.parse(fetchMock.mock.calls[2][1].body)).not.toHaveProperty("rejectedRecordingIds");
    expect(findRejected).toHaveBeenCalledTimes(2);
  });

  it("fails without returning or persisting a rejected recording", async () => {
    getCurrentUserProfile.mockResolvedValueOnce({ id: "owner-a" }).mockResolvedValueOnce({ id: "owner-a" });
    findRejected.mockRejectedValueOnce(new Error("read failed")).mockResolvedValueOnce([{ recordingId }]);
    expect((await post({ seeds: [seed] })).ok).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();

    fetchMock.mockResolvedValueOnce(json({ recommendations: [{ song: { id: recordingId.toUpperCase() } }] }));
    expect((await post({ seeds: [seed] })).status).toBe(503);
    expect(completeRecommendation).not.toHaveBeenCalled();
  });

  it("rejects invalid seeds before calling the backend", async () => {
    expect((await post({ seeds: [] })).status).toBe(400);
    expect((await post({ seeds: ["not-an-id"] })).status).toBe(400);
    expect((await post({ seeds: Array(11).fill(seed) })).status).toBe(400);
    expect((await post({ seeds: [seed], excludeArtists: ["x"] })).status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("validates seeds message, UUIDs, lengths, excludeRecordings, excludeVersions, and integer limit before calling backend or auth", async () => {
    const emptySeedsRes = await post({ seeds: [] });
    expect(emptySeedsRes.status).toBe(400);
    expect(await emptySeedsRes.json()).toEqual({ error: "Elige entre 1 y 10 canciones." });

    const badJsonRes = await POST(
      new Request("http://localhost/api/recommendations", { method: "POST", body: "{not-json" }),
    );
    expect(badJsonRes.status).toBe(400);

    const invalidBodies: unknown[] = [
      null,
      {},
      { seeds: "not-an-array" },
      { seeds: ["-".repeat(36)] },
      { seeds: [seed.replace(/-/g, "")] },
      { seeds: [seed], excludeArtists: "bad" },
      { seeds: [seed], excludeArtists: Array(201).fill(seed) },
      { seeds: [seed], excludeRecordings: "bad" },
      { seeds: [seed], excludeRecordings: ["bad-uuid"] },
      { seeds: [seed], excludeRecordings: [recordingId.replace(/-/g, "")] },
      { seeds: [seed], excludeRecordings: Array(201).fill(recordingId) },
      { seeds: [seed], excludeVersions: "bad" },
      { seeds: [seed], excludeVersions: [null] },
      { seeds: [seed], excludeVersions: [["bad"]] },
      { seeds: [seed], excludeVersions: [{ artistId: "bad-uuid", title: "Track" }] },
      { seeds: [seed], excludeVersions: [{ artistId: artistId.replace(/-/g, ""), title: "Track" }] },
      { seeds: [seed], excludeVersions: [{ artistId, title: "" }] },
      { seeds: [seed], excludeVersions: [{ artistId, title: "   " }] },
      { seeds: [seed], excludeVersions: [{ artistId, title: 123 }] },
      { seeds: [seed], excludeVersions: Array(201).fill({ artistId, title: "Track" }) },
      { seeds: [seed], limit: 0 },
      { seeds: [seed], limit: -1 },
      { seeds: [seed], limit: 31 },
      { seeds: [seed], limit: 1.5 },
      { seeds: [seed], limit: "10" },
      { seeds: [seed], limit: true },
      { seeds: [seed], limit: null },
    ];

    for (const invalidBody of invalidBodies) {
      const response = await post(invalidBody);
      expect(response.status).toBe(400);
    }

    expect(fetchMock).not.toHaveBeenCalled();
    expect(getCurrentUserProfile).not.toHaveBeenCalled();
    expect(completeRecommendation).not.toHaveBeenCalled();
  });

  it("accepts uppercase UUIDs at the 10-seed and 200-artist boundaries", async () => {
    fetchMock.mockResolvedValueOnce(json(emptyResponse()));
    const response = await post({ seeds: Array(10).fill(seed.toUpperCase()), excludeArtists: Array(200).fill(artistId.toUpperCase()) });
    expect(response.status).toBe(200);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ seeds: Array(10).fill(seed), excludeArtists: Array(200).fill(artistId) });
  });

  it("forwards already shown artists so the backend can exclude them", async () => {
    fetchMock.mockResolvedValueOnce(json(emptyResponse()));
    await post({ seeds: [seed], excludeArtists: [seed] });
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ seeds: [seed], excludeArtists: [seed] });
  });

  it("preserves legacy payload compatibility when optional fields are omitted and accepts empty/max boundary arrays", async () => {
    fetchMock.mockResolvedValueOnce(json(emptyResponse()));
    const minimalRes = await post({ seeds: [seed] });
    expect(minimalRes.status).toBe(200);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ seeds: [seed], excludeArtists: [] });

    fetchMock.mockResolvedValueOnce(json(emptyResponse()));
    const boundaryRes = await post({
      seeds: [seed],
      limit: 1,
      excludeArtists: Array(200).fill(artistId),
      excludeRecordings: [],
      excludeVersions: [],
    });
    expect(boundaryRes.status).toBe(200);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      seeds: [seed],
      excludeArtists: Array(200).fill(artistId),
      limit: 1,
      excludeRecordings: [],
      excludeVersions: [],
    });
  });

  it("canonicalizes UUIDs and forwards limit, excludeRecordings, and excludeVersions", async () => {
    fetchMock.mockResolvedValueOnce(json(emptyResponse()));
    const response = await post({
      seeds: [seed.toUpperCase()],
      limit: 30,
      excludeArtists: [artistId.toUpperCase()],
      excludeRecordings: [recordingId.toUpperCase()],
      excludeVersions: [{ artistId: artistId.toUpperCase(), title: "  Straße  " }],
    });

    expect(response.status).toBe(200);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      seeds: [seed],
      excludeArtists: [artistId],
      limit: 30,
      excludeRecordings: [recordingId],
      excludeVersions: [{ artistId, title: "  Straße  " }],
    });
  });

  it("returns the backend recommendations", async () => {
    const data = { ...emptyResponse(), seedTags: ["rock"] };
    fetchMock.mockResolvedValueOnce(json(data));
    const response = await post({ seeds: [seed] });
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual(data);
  });

  it("returns guest responses with private no-store cache control and SeedResult metadata without persisting", async () => {
    const data = buildExplorationResponse({
      seeds: [makeSong(1, { id: seed, title: "Seed", artist: "Artist" })],
      recommendations: [], seedTags: ["rock"], seedArtistIds: { [seed]: artistId },
      seedStatuses: { [seed]: { status: "no_candidates", message: "No candidates", searchLimited: true } },
    });
    fetchMock.mockResolvedValueOnce(json(data));

    const response = await post({ seeds: [seed] });
    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.json()).toEqual(data);
    expect(completeRecommendation).not.toHaveBeenCalled();
  });

  it("records effective default options for authenticated legacy requests and explicit options for extended requests", async () => {
    getCurrentUserProfile.mockResolvedValue({ id: "user-1" });
    const backendData = buildExplorationResponse({
      seeds: [makeSong(1, { id: seed, title: "Seed", artist: "Artist" })],
      recommendations: [], seedTags: ["rock"], seedArtistIds: { [seed]: artistId },
      seedStatuses: { [seed]: { status: "no_candidates", message: "ok", searchLimited: true } },
    });

    // Legacy payloads use the saved profile mode, falling back to balanced.
    fetchMock.mockResolvedValueOnce(json(backendData));
    completeRecommendation.mockResolvedValueOnce({ ...backendData, requestId: "req-1" });

    const legacyRes = await post({
      seeds: [seed.toUpperCase()],
      excludeArtists: [artistId.toUpperCase()],
    });
    expect(legacyRes.status).toBe(200);
    expect(legacyRes.headers.get("cache-control")).toBe("private, no-store");
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      seeds: [seed],
      excludeArtists: [artistId],
      discoveryMode: "balanced",
      limit: 10, preferredTags: [], allowExplicit: true,
    });
    expect(completeRecommendation).toHaveBeenNthCalledWith(
      1,
      "user-1",
      "reserved",
      "attempt",
      [seed],
      { excludeArtists: [artistId], limit: 10, excludeRecordings: [], excludeVersions: [], discoveryMode: "balanced", preferredTags: [], allowExplicit: true, source: "manual", strategy: "hybrid" },
      backendData,
    );
    expect(await legacyRes.json()).toEqual({ ...backendData, requestId: "req-1" });

    // 2) Extended payload: forwards and records canonicalized options
    fetchMock.mockResolvedValueOnce(json(backendData));
    completeRecommendation.mockResolvedValueOnce({ ...backendData, requestId: "req-2" });

    const extendedRes = await post({
      seeds: [seed.toUpperCase()],
      limit: 12,
      excludeRecordings: [recordingId.toUpperCase()],
      excludeVersions: [{ artistId: artistId.toUpperCase(), title: "Echoes" }],
    });
    expect(extendedRes.status).toBe(200);
    expect(completeRecommendation).toHaveBeenNthCalledWith(
      2,
      "user-1",
      "reserved",
      "attempt",
      [seed],
      {
        excludeArtists: [], source: "manual", strategy: "hybrid",
        limit: 12,
        discoveryMode: "balanced",
        preferredTags: [], allowExplicit: true,
        excludeRecordings: [recordingId],
        excludeVersions: [{ artistId, title: "Echoes" }],
      },
      backendData,
    );
    expect(await extendedRes.json()).toEqual({ ...backendData, requestId: "req-2" });
  });

  it.each(["conservative", "balanced", "adventurous"])("applies and records the saved %s mode over client input", async (discoveryMode) => {
    getCurrentUserProfile.mockResolvedValue({ id: "user-1" });
    findPreferences.mockResolvedValue({ settings: { discoveryMode } });
    const data = emptyResponse();
    fetchMock.mockResolvedValueOnce(json(data));
    completeRecommendation.mockResolvedValueOnce(data);

    expect((await post({ seeds: [seed], discoveryMode: "client-value" })).status).toBe(200);
    expect(findPreferences).toHaveBeenCalledWith({ where: { userId: "user-1" } });
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ seeds: [seed], excludeArtists: [], discoveryMode, limit: 10, preferredTags: [], allowExplicit: true });
    expect(completeRecommendation).toHaveBeenCalledWith("user-1", "reserved", "attempt", [seed],
      { excludeArtists: [], source: "manual", strategy: "hybrid", limit: 10, excludeRecordings: [], excludeVersions: [], discoveryMode, preferredTags: [], allowExplicit: true }, data);
  });

  it("falls back to balanced for invalid saved modes and never loads a guest profile", async () => {
    const data = emptyResponse();
    fetchMock.mockResolvedValueOnce(json(data));
    await post({ seeds: [seed], discoveryMode: "adventurous" });
    expect(findPreferences).not.toHaveBeenCalled();
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).not.toHaveProperty("discoveryMode");

    getCurrentUserProfile.mockResolvedValue({ id: "user-1" });
    findPreferences.mockResolvedValue({ settings: { discoveryMode: "invalid" } });
    fetchMock.mockResolvedValueOnce(json(data));
    completeRecommendation.mockResolvedValueOnce(data);
    expect((await post({ seeds: [seed] })).status).toBe(200);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body).discoveryMode).toBe("balanced");
  });

  it.each([
    [{}, 18],
    [{ limit: 24 }, 24],
    [{ maxResults: 7 }, 7],
    [{ limit: 24, maxResults: 12 }, 12],
    [{ limit: 3, maxResults: 12 }, 3],
  ])("resolves saved and explicit limits within exploration capacity: %j", async (options, expectedLimit) => {
    getCurrentUserProfile.mockResolvedValue({ id: "user-1" });
    findPreferences.mockResolvedValue({ settings: { defaultLimit: 18, preferredTags: ["jazz", "soul"], allowExplicit: false, discoveryMode: "adventurous" } });
    const data = emptyResponse();
    fetchMock.mockResolvedValueOnce(json(data));
    completeRecommendation.mockResolvedValueOnce(data);
    const response = await post({ seeds: [seed], ...options, preferredTags: ["spoof"], allowExplicit: true, discoveryMode: "conservative" });
    expect(response.status).toBe(200);
    const backendBody = JSON.parse(fetchMock.mock.calls[0][1].body);
    expect(backendBody).toMatchObject({ limit: expectedLimit, preferredTags: ["jazz", "soul"], allowExplicit: false, discoveryMode: "adventurous" });
    expect(backendBody).not.toHaveProperty("maxResults");
    expect(completeRecommendation).toHaveBeenCalledWith("user-1", "reserved", "attempt", [seed], expect.objectContaining({
      limit: expectedLimit, preferredTags: ["jazz", "soul"], allowExplicit: false, discoveryMode: "adventurous",
    }), data);
  });

  it("uses guest defaults and ignores spoofed profile preferences", async () => {
    fetchMock.mockResolvedValueOnce(json(emptyResponse()));
    expect((await post({ seeds: [seed], maxResults: 30, preferredTags: ["spoof"], allowExplicit: false })).status).toBe(200);
    const body = JSON.parse(fetchMock.mock.calls[0][1].body);
    expect(body.limit ?? 10).toBe(10);
    expect(body.allowExplicit ?? true).toBe(true);
    expect(body.preferredTags ?? []).toEqual([]);
    expect(findPreferences).not.toHaveBeenCalled();
    expect(completeRecommendation).not.toHaveBeenCalled();
  });

  it.each([0, -1, 31, 1.5, "10", true, null])("rejects invalid maxResults %j before auth or backend", async (maxResults) => {
    expect((await post({ seeds: [seed], maxResults })).status).toBe(400);
    expect(getCurrentUserProfile).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("propagates MusicBrainzError status, maps unknown failures to 502, and rethrows Next.js control-flow errors", async () => {
    fetchMock.mockResolvedValueOnce(json({ detail: "Sin etiquetas." }, 422));
    const mbErrorRes = await post({ seeds: [seed] });
    expect(mbErrorRes.status).toBe(422);
    expect(await mbErrorRes.json()).toEqual({ error: "Sin etiquetas." });

    getCurrentUserProfile.mockRejectedValueOnce(new Error("unexpected db crash"));
    const unknownRes = await post({ seeds: [seed] });
    expect(unknownRes.status).toBe(502);
    expect(await unknownRes.text()).not.toContain("unexpected db crash");

    const redirectError = Object.assign(new Error("NEXT_REDIRECT"), {
      digest: "NEXT_REDIRECT;replace;/sign-in;307;",
    });
    getCurrentUserProfile.mockRejectedValueOnce(redirectError);
    await expect(post({ seeds: [seed] })).rejects.toBe(redirectError);
  });

  it.each(["TFIDF_LOCAL_CATALOG_REQUIRED", "RECOMMENDATION_LOCAL_CATALOG_REQUIRED"])(
    "returns a safe actionable message for %s without leaking backend details", async (code) => {
      fetchMock.mockResolvedValueOnce(json({ code, detail: "private backend detail" }, 503));
      const response = await post({ seeds: [seed] });
      expect(response.status).toBe(503);
      expect(response.headers.get("cache-control")).toBe("private, no-store");
      const result = await response.json();
      expect(result.code).toBe(code);
      expect(result.error).toContain("catálogo local");
      expect(result.error).not.toContain("private backend detail");
    },
  );
});
