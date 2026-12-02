import { afterEach, describe, expect, it, vi } from "vitest";
import { ExplorationCoordinator, type ExplorationRequest } from "@/lib/recommendation-exploration";
import { validateExplorationResponse } from "@/lib/recommendation-exploration-validation";
import { buildPageRankResponse } from "./fixtures/graph-pagerank";
import { buildExplorationResponse, makeSong, makeUuid } from "./fixtures/recommendation-exploration";
import { createMemoryStorage } from "./helpers/recommendation-library-harness";

const seed = makeSong(1);
const candidate = makeSong(2);
const request: ExplorationRequest = {
  kind: "start", strategy: "graph_pagerank", seeds: [seed], limit: 10,
  excludeArtists: [], excludeRecordings: [seed.id], excludeVersions: [],
};
const graphResponse = () => buildPageRankResponse([seed], candidate);
const legacyResponse = () => buildExplorationResponse({
  seeds: [seed], recommendations: [{ song: candidate, artistId: makeUuid(40, 1),
    reasons: [{ seedId: seed.id, score: 0.8, sharedTags: ["rock"], signals: [] }] }],
});

describe("T07 relationship response validation", () => {
  it("preserves graph versions, provenance and directed connections without a per-seed score", () => {
    const input = graphResponse();
    const result = validateExplorationResponse(input, request);
    expect(result).toEqual(input);
    const [credit, recording] = result.relationGraph!.edges;
    const [reason] = result.recommendations[0].reasons;
    expect(credit).toMatchObject({ source: `recording:${seed.id}`, target: recording.source, provenance: "observed" });
    expect(recording).toMatchObject({ target: `recording:${candidate.id}`, provenance: "derived_reverse" });
    expect(reason.connectionIds).toEqual([credit.id, recording.id]);
    expect(reason).not.toHaveProperty("score");
  });

  it.each([
    ["unknown edge", (ids: string[]) => [ids[0], "missing-edge"]],
    ["reversed path", (ids: string[]) => [...ids].reverse()],
    ["wrong endpoint", (ids: string[]) => [ids[0]]],
  ] as const)("rejects a connection with %s", (_label, path) => {
    const input = graphResponse();
    const reason = input.recommendations[0].reasons[0];
    reason.connectionIds = path(reason.connectionIds);
    expect(() => validateExplorationResponse(input, request)).toThrow();
  });

  const invalidGraph: [string, (input: ReturnType<typeof graphResponse>) => void][] = [
    ["a node ID that disagrees with its MBID", ({ relationGraph: g }) => { g.nodes[0].id = g.nodes[1].id; }],
    ["a duplicate node", ({ relationGraph: g }) => { g.nodes.push(g.nodes[0]); }],
    ["a missing edge endpoint", ({ relationGraph: g }) => { g.nodes.splice(1, 1); }],
    ["a weight that differs from its relation type", ({ relationGraph: g }) => { g.edges[0].weight = 0.7; }],
    ["a forward credit marked as derived", ({ relationGraph: g }) => { g.edges[0].provenance = "derived_reverse"; }],
    ["a credit oriented from artist to recording", ({ relationGraph: g }) => {
      const credit = g.edges[0];
      g.edges.push({ ...credit, source: credit.target, target: credit.source,
        id: `${credit.type}:${credit.target}:${credit.source}` });
    }],
    ["an artist mapped as a seed", ({ relationGraph: g }) => { g.seedNodes[seed.id] = g.edges[0].target; }],
    ["inconsistent model versions", ({ relationGraph: g }) => { g.version = "unknown-v99"; }],
  ];
  it.each(invalidGraph)("rejects %s", (_label, mutate) => {
    const input = graphResponse();
    mutate(input);
    expect(() => validateExplorationResponse(input, request)).toThrow();
  });

  it("rejects a recommendation that is the canonical recording of another requested seed", () => {
    const alias = makeSong(3);
    const canonical = makeSong(4);
    const canonicalNode = `recording:${canonical.id}`;
    const multiSeedRequest = { ...request, seeds: [seed, alias], excludeRecordings: [seed.id, alias.id] };
    const input = graphResponse();
    input.relationGraph.nodes.push({ id: canonicalNode, type: "recording", mbid: canonical.id, label: canonical.title });
    input.relationGraph.seedNodes[alias.id] = canonicalNode;
    const response = { ...input, seedResults: [...input.seedResults, {
      seedId: alias.id, title: alias.title, artist: alias.artist,
      status: "no_candidates", message: "No candidates", searchLimited: false, recommendationIds: [],
    }] };
    expect(validateExplorationResponse(response, multiSeedRequest)).toEqual(response);

    input.relationGraph.seedNodes[alias.id] = `recording:${candidate.id}`;
    expect(() => validateExplorationResponse(response, multiSeedRequest)).toThrow();
  });

  it("rejects excluded versions by matching both artist and normalized title", () => {
    const input = graphResponse();
    const artistId = input.recommendations[0].artistId;
    const title = `  ${candidate.title.toUpperCase()}  `;
    expect(validateExplorationResponse(input, { ...request, excludeVersions: [
      { artistId: makeUuid(40, 99), title },
      { artistId, title: "Another song" },
    ] })).toEqual(input);
    expect(() => validateExplorationResponse(input, { ...request, excludeVersions: [{ artistId, title }] })).toThrow();
  });

  it("requires a canonical mapping for a found seed and forbids one for a missing seed", () => {
    const other = makeSong(3);
    const multiSeedRequest = { ...request, seeds: [seed, other], excludeRecordings: [seed.id, other.id] };
    const input = graphResponse();
    const missing = {
      seedId: other.id, title: other.title, artist: other.artist,
      status: "not_found", message: "Missing recording", searchLimited: false, recommendationIds: [],
    };
    const missingResponse = { ...input, seedResults: [...input.seedResults, missing] };
    const foundResponse = { ...input, seedResults: [...input.seedResults, {
      ...missing, status: "no_candidates", message: "No candidates",
    }] };
    expect(validateExplorationResponse(missingResponse, multiSeedRequest)).toEqual(missingResponse);
    expect(() => validateExplorationResponse(foundResponse, multiSeedRequest)).toThrow();

    const otherNode = `recording:${other.id}`;
    input.relationGraph.nodes.push({ id: otherNode, type: "recording", mbid: other.id, label: other.title });
    input.relationGraph.seedNodes[other.id] = otherNode;
    expect(validateExplorationResponse(foundResponse, multiSeedRequest)).toEqual(foundResponse);
    expect(() => validateExplorationResponse(missingResponse, multiSeedRequest)).toThrow();
  });

  it("rejects a graph request answered by the hybrid strategy", () => {
    expect(() => validateExplorationResponse({ ...legacyResponse(), strategy: "hybrid" }, request)).toThrow();
  });

  it.each(["hybrid", "tfidf_cosine"] as const)("rejects graph metadata on an otherwise valid %s response", (strategy) => {
    const otherRequest = { ...request, strategy };
    const legacy = { ...legacyResponse(), strategy };
    expect(validateExplorationResponse(legacy, otherRequest)).toMatchObject(legacyResponse());
    expect(() => validateExplorationResponse({ ...legacy, strategy: "graph_pagerank" }, otherRequest)).toThrow();
    expect(() => validateExplorationResponse({ ...legacy, relationGraph: graphResponse().relationGraph }, otherRequest)).toThrow();
  });
});

describe("T07 exploration strategy lifecycle", () => {
  afterEach(() => { vi.unstubAllGlobals(); });

  it("restores PageRank and uses it for expansions and alternatives without rewriting existing batches", async () => {
    vi.stubGlobal("window", { sessionStorage: createMemoryStorage().storage });
    const expansion = makeSong(3);
    const alternative = makeSong(4);
    const initial = graphResponse();
    const transport = vi.fn<(request: ExplorationRequest) => Promise<unknown>>()
      .mockResolvedValueOnce(initial)
      .mockResolvedValueOnce(buildPageRankResponse([candidate], expansion, makeUuid(40, 2)))
      .mockResolvedValueOnce(buildPageRankResponse([seed], alternative, makeUuid(40, 3)));
    const first = new ExplorationCoordinator("guest", transport);
    expect(await first.start([seed], "graph_pagerank")).toBe(true);
    first.select(candidate.id, true);
    const saved = structuredClone(first.getSnapshot().batches[0]);
    first.dispose();

    const restored = new ExplorationCoordinator("guest", transport);
    restored.activate();
    expect(restored.getSnapshot()).toMatchObject({ strategy: "graph_pagerank", selectedIds: [candidate.id] });
    expect(restored.getSnapshot().batches).toEqual([saved]);
    expect(await restored.expand()).toBe(true);
    expect(await restored.alternatives()).toBe(true);

    const requests = transport.mock.calls.map(([entry]) => entry);
    expect(requests.map(({ kind, strategy }) => [kind, strategy])).toEqual([
      ["start", "graph_pagerank"], ["expand", "graph_pagerank"], ["alternatives", "graph_pagerank"],
    ]);
    expect(requests[1].seeds).toEqual([candidate]);
    expect(requests[2]).toMatchObject({ seeds: [seed], excludeRecordings: [seed.id, candidate.id, expansion.id] });
    expect(restored.getSnapshot().batches.map((batch) => batch.newSongIds)).toEqual([[candidate.id], [expansion.id], [alternative.id]]);
    expect(restored.getSnapshot().batches[0]).toEqual(saved);
  });

  it("restores a legacy hybrid batch with its original reasons and graph", async () => {
    const { storage } = createMemoryStorage();
    vi.stubGlobal("window", { sessionStorage: storage });
    const legacy = legacyResponse();
    const transport = vi.fn<(request: ExplorationRequest) => Promise<unknown>>()
      .mockResolvedValueOnce(legacy)
      .mockResolvedValueOnce(buildExplorationResponse({ seeds: [seed], recommendations: [] }));
    const first = new ExplorationCoordinator("guest", transport);
    expect(await first.start([seed])).toBe(true);
    const key = storage.key(0)!;
    const persisted = JSON.parse(storage.getItem(key)!);
    delete persisted.strategy;
    storage.setItem(key, JSON.stringify(persisted));
    first.dispose();

    const restored = new ExplorationCoordinator("guest", transport);
    restored.activate();
    expect(restored.getSnapshot().strategy).toBe("hybrid");
    expect(await restored.alternatives()).toBe(true);
    expect(transport.mock.calls[1][0].strategy).toBeUndefined();
    expect(restored.getSnapshot().batches.map((batch) => batch.response)).toEqual([legacy]);
  });
});
