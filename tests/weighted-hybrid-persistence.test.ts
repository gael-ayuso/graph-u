import { describe, expect, it, vi } from "vitest";
import type { RecommendationResponse } from "@/lib/musicbrainz-types";
import { buildExplorationResponse, makeSong, makeUuid } from "./fixtures/recommendation-exploration";

const { tx, db } = vi.hoisted(() => {
  const tx = { recommendationModel: { upsert: vi.fn().mockResolvedValue({ id: "model" }) },
    recommendationRequest: { findUnique: vi.fn(), findFirst: vi.fn(), create: vi.fn(), update: vi.fn() },
    recommendationSeed: { createMany: vi.fn() }, recommendationResult: { create: vi.fn() }, recommendationEvent: { create: vi.fn() } };
  return { tx, db: { $transaction: (fn: (value: typeof tx) => unknown) => fn(tx) } };
});
vi.mock("server-only", () => ({}));
vi.mock("@/lib/db", () => ({ getDb: () => db }));
vi.mock("@/lib/users/active-user-lock", () => ({ lockActiveUser: vi.fn().mockResolvedValue(true) }));
import { completeRecommendation, reserveRecommendation } from "@/lib/recommendation-requests";

describe("weighted hybrid persistence", () => {
  it("persists model version and evidence, then replays the same identifiers", async () => {
    const seed = makeSong(1), candidate = makeSong(2);
    const data: RecommendationResponse = { ...buildExplorationResponse({ seeds: [seed], recommendations: [{ song: candidate, artistId: makeUuid(40, 1), reasons: [{ seedId: seed.id, score: 0.5, sharedTags: ["rock"], signals: [] }] }] }), strategy: "weighted_hybrid", modelVersion: "weighted-hybrid-v1", datasetVersion: `weighted-sha256:${"a".repeat(64)}`,
      blend: { policy: "request_available_max_v1", diversification: "artist_rounds_v1", weights: { tags: 1, graph: 0, listens: 0 }, effectiveWeights: { tags: 1, graph: 0, listens: 0 }, signals: { tags: { status: "available", modelVersion: "tag-v1", datasetVersion: "tag-data" }, graph: { status: "disabled", modelVersion: null, datasetVersion: null }, listens: { status: "disabled", modelVersion: null, datasetVersion: null } } } };
    data.recommendations[0].signalScores = { tags: { rawScore: 0.5, normalizedScore: 0.5, contribution: 0.5 }, graph: { rawScore: null, normalizedScore: null, contribution: 0 }, listens: { rawScore: null, normalizedScore: null, contribution: 0 } };
    tx.recommendationRequest.findUnique.mockResolvedValueOnce(null);
    tx.recommendationRequest.create.mockImplementation(async ({ data }) => ({ id: "request", ...data }));
    const payload = { strategy: "weighted_hybrid", seeds: [seed.id] };
    const reserved = await reserveRecommendation("user", "key", payload);
    const created = tx.recommendationRequest.create.mock.calls[0][0].data;
    tx.recommendationRequest.findFirst.mockResolvedValue({ id: "request", modelId: "model", status: "PENDING", parameters: created.parameters });
    tx.recommendationResult.create.mockResolvedValue({ id: "result", recordingId: candidate.id });
    const completed = await completeRecommendation("user", "request", reserved.attempt, [seed.id], payload, data);
    expect(tx.recommendationModel.upsert).toHaveBeenLastCalledWith(expect.objectContaining({ where: { name_version: { name: "weighted_hybrid", version: "weighted-hybrid-v1" } } }));
    expect(tx.recommendationResult.create.mock.calls[0][0].data.explanation.signalScores).toEqual(data.recommendations[0].signalScores);
    const update = tx.recommendationRequest.update.mock.calls.at(-1)![0].data;
    expect(update.parameters.response.blend).toEqual(data.blend);
    tx.recommendationRequest.findUnique.mockResolvedValueOnce({ id: "request", status: "COMPLETED", parameters: update.parameters });
    const replay = await reserveRecommendation("user", "key", payload);
    expect(replay.replay).toEqual(completed);
    expect(replay.replay?.recommendations[0].resultId).toBe("result");
  });
});
