import { describe, expect, it } from "vitest";
import { ExplorationCoordinator, type ExplorationRequest } from "@/lib/recommendation-exploration";
import { buildExplorationResponse, makeSong, makeUuid } from "./fixtures/recommendation-exploration";

describe("exploración desde favoritos", () => {
  it("valida semillas resueltas y conserva estrategia y semillas en alternativas", async () => {
    const seed = makeSong(1), recommended = makeSong(2), next = makeSong(3);
    const requests: ExplorationRequest[] = [];
    const coordinator = new ExplorationCoordinator("user:test", async (request) => {
      requests.push(request);
      const song = requests.length === 1 ? recommended : next;
      return {
        ...buildExplorationResponse({ requestId: makeUuid(9, requests.length), seeds: [seed], recommendations: [{ resultId: makeUuid(8, requests.length), song, artistId: makeUuid(4, requests.length), reasons: [{ seedId: seed.id, score: 0.9, sharedTags: ["rock"], signals: [] }] }] }),
        strategy: "tfidf_cosine",
        ...(request.source ? { resolvedSeeds: [{ recordingId: seed.id, song: seed, sources: [{ type: "favoriteArtist", artistId: makeUuid(5, 1) }] }], diagnostics: { catalogFailures: [], artistsWithoutEligibleRecording: [] } } : {}),
      };
    });
    expect(await coordinator.startFavorites("tfidf_cosine")).toBe(true);
    expect(coordinator.getSnapshot().originals).toEqual([seed]);
    expect(await coordinator.alternatives()).toBe(true);
    expect(requests[1].seeds).toEqual([seed]);
    expect(requests[1].strategy).toBe("tfidf_cosine");
    expect(requests[0].idempotencyKey).not.toBe(requests[1].idempotencyKey);
  });

  it("mantiene la exploración previa si la biblioteca no aporta semillas", async () => {
    const seed = makeSong(1), recommended = makeSong(2);
    let calls = 0;
    const coordinator = new ExplorationCoordinator("user:test", async () => {
      if (calls++) return { requestId: makeUuid(9, 2), seedTags: [], seedResults: [], recommendations: [], graph: { nodes: [], edges: [] }, resolvedSeeds: [], diagnostics: { catalogFailures: [], artistsWithoutEligibleRecording: [] } };
      return buildExplorationResponse({ requestId: makeUuid(9, 1), seeds: [seed], recommendations: [{ resultId: makeUuid(8, 1), song: recommended, artistId: makeUuid(4, 1), reasons: [{ seedId: seed.id, score: 0.9, sharedTags: ["rock"], signals: [] }] }] });
    });
    await coordinator.start([seed]);
    expect(await coordinator.startFavorites()).toBe(true);
    expect(coordinator.getSnapshot().originals).toEqual([seed]);
    expect(coordinator.getSnapshot().batches).toHaveLength(1);
    expect(coordinator.getSnapshot().lastAttempt?.response?.resolvedSeeds).toEqual([]);
  });

  it("reutiliza la clave y el payload tras un fallo recuperable", async () => {
    const requests: ExplorationRequest[] = [];
    const coordinator = new ExplorationCoordinator("user:test", async (request) => { requests.push(request); throw new Error("Temporal"); });
    await coordinator.startFavorites();
    await coordinator.retry();
    expect(requests).toHaveLength(2);
    expect(requests[1]).toEqual(requests[0]);
    expect(requests[0].idempotencyKey).toBeTruthy();
  });

  it("acepta semillas sin vector y conserva el diagnóstico de búsqueda limitada", async () => {
    const seed = makeSong(1);
    const coordinator = new ExplorationCoordinator("user:test", async () => ({
      ...buildExplorationResponse({ requestId: makeUuid(9, 1), seeds: [seed], recommendations: [], seedStatuses: { [seed.id]: { status: "no_vector" } } }),
      strategy: "tfidf_cosine",
      resolvedSeeds: [{ recordingId: seed.id, song: seed, sources: [{ type: "like" }] }],
      diagnostics: { catalogFailures: [], artistsWithoutEligibleRecording: [], artistsSearchLimited: [makeUuid(5, 1)] },
    }));
    expect(await coordinator.startFavorites("tfidf_cosine")).toBe(true);
    expect(coordinator.getSnapshot().lastAttempt?.response?.seedResults[0].status).toBe("no_vector");
    expect(coordinator.getSnapshot().lastAttempt?.response?.diagnostics?.artistsSearchLimited).toEqual([makeUuid(5, 1)]);
  });
});
