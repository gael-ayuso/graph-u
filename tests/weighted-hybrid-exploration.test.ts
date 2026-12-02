import { afterEach, describe, expect, it, vi } from "vitest";
import { ExplorationCoordinator, type ExplorationRequest } from "@/lib/recommendation-exploration";
import { validateExplorationResponse } from "@/lib/recommendation-exploration-validation";
import { buildExplorationResponse, makeSong, makeUuid } from "./fixtures/recommendation-exploration";
import { createMemoryStorage } from "./helpers/recommendation-library-harness";
import type { RecommendationBlend } from "@/lib/musicbrainz-types";

const seed = makeSong(1), second = makeSong(3), candidate = makeSong(2);
const request: ExplorationRequest = { kind: "start", strategy: "weighted_hybrid", seeds: [seed, second], excludeArtists: [], excludeRecordings: [seed.id, second.id], excludeVersions: [], limit: 10 };
const blend = (): RecommendationBlend => ({ policy: "request_available_max_v1" as const, diversification: "artist_rounds_v1" as const,
  weights: { tags: 0.5, graph: 0.3, listens: 0.2 }, effectiveWeights: { tags: 0.625, graph: 0.375, listens: 0 },
  signals: { tags: { status: "available" as const, modelVersion: "tags-v1", datasetVersion: "tags-data" }, graph: { status: "available" as const, modelVersion: "graph-v1", datasetVersion: "graph-data" }, listens: { status: "unavailable" as const, modelVersion: null, datasetVersion: null } } });
function response() {
  const base = buildExplorationResponse({ seeds: [seed, second], recommendations: [{ song: candidate, artistId: makeUuid(40, 1), reasons: [
    { seedId: seed.id, score: 0.5, sharedTags: ["rock"], signals: [] },
    { seedId: second.id, score: 0.3, sharedTags: [], signals: ["graph"] },
  ] }] });
  base.recommendations[0].score = 0.8;
  base.recommendations[0].signalScores = { tags: { rawScore: 4, normalizedScore: 0.8, contribution: 0.5 }, graph: { rawScore: 2, normalizedScore: 0.8, contribution: 0.3 }, listens: { rawScore: null, normalizedScore: null, contribution: 0 } };
  return { ...base, strategy: "weighted_hybrid" as const, modelVersion: "weighted-hybrid-v1", datasetVersion: `weighted-sha256:${"a".repeat(64)}`, blend: blend() };
}

describe("weighted hybrid response", () => {
  afterEach(() => vi.unstubAllGlobals());
  it("preserves evidence and accepts contributions from different seeds", () => {
    expect(validateExplorationResponse(response(), request)).toEqual(response());
  });
  it.each([
    (r: ReturnType<typeof response>) => { r.recommendations[0].signalScores!.tags.contribution = 0.4; },
    (r: ReturnType<typeof response>) => { r.blend.effectiveWeights.graph = 0.2; },
    (r: ReturnType<typeof response>) => { r.recommendations[0].signalScores!.listens.normalizedScore = 0; },
    (r: ReturnType<typeof response>) => { r.datasetVersion = "bad"; },
  ])("rejects inconsistent evidence", (mutate) => {
    const input = response(); mutate(input);
    expect(() => validateExplorationResponse(input, request)).toThrow();
  });
  it("accepts no available channels and no recommendations with valid seeds", () => {
    const empty = buildExplorationResponse({ seeds: [seed, second], recommendations: [] });
    const b = blend();
    b.signals = { tags: { status: "empty", modelVersion: null, datasetVersion: null }, graph: { status: "unavailable", modelVersion: null, datasetVersion: null }, listens: { status: "disabled", modelVersion: null, datasetVersion: null } };
    b.effectiveWeights = { tags: 0, graph: 0, listens: 0 };
    expect(validateExplorationResponse({ ...empty, strategy: "weighted_hybrid", modelVersion: "weighted-hybrid-v1", datasetVersion: `weighted-sha256:${"a".repeat(64)}`, blend: b }, request).recommendations).toEqual([]);
  });
  it("retries with the same identity and restores the strategy and evidence", async () => {
    vi.stubGlobal("window", { sessionStorage: createMemoryStorage().storage });
    const result = { ...response(), requestId: makeUuid(90, 1), recommendations: response().recommendations.map((rec) => ({ ...rec, resultId: makeUuid(90, 2) })) };
    const transport = vi.fn().mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(result);
    const first = new ExplorationCoordinator("user:weighted", transport);
    expect(await first.start([seed, second], "weighted_hybrid")).toBe(false);
    expect(await first.retry()).toBe(true);
    expect(transport.mock.calls[1][0]).toEqual(transport.mock.calls[0][0]);
    expect(transport.mock.calls[0][0].idempotencyKey).toBeTruthy();
    first.dispose();
    const restored = new ExplorationCoordinator("user:weighted", transport); restored.activate();
    expect(restored.getSnapshot().strategy).toBe("weighted_hybrid");
    expect(restored.getSnapshot().batches[0].response).toEqual(result);
  });
  it("retains the weighted strategy when starting from favorites", async () => {
    const data = response();
    const result = { ...data, requestId: makeUuid(90, 1), recommendations: data.recommendations.map((rec) => ({ ...rec, resultId: makeUuid(90, 2) })), resolvedSeeds: [seed, second].map((song) => ({ recordingId: song.id, song, sources: [{ type: "like" }] })) };
    const transport = vi.fn().mockResolvedValue(result);
    const coordinator = new ExplorationCoordinator("user:favorites", transport);
    expect(await coordinator.startFavorites("weighted_hybrid")).toBe(true);
    expect(transport.mock.calls[0][0]).toMatchObject({ source: "favorites", strategy: "weighted_hybrid" });
    expect(coordinator.getSnapshot().originals).toEqual([seed, second]);
  });
});
