import { afterEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { RecommendationCoverage } from "@/components/recommendation-coverage";
import { ExplorationCoordinator } from "@/lib/recommendation-exploration";
import { buildExplorationResponse, makeSong, makeUuid } from "./fixtures/recommendation-exploration";

afterEach(() => vi.unstubAllGlobals());

describe("seed status and TF-IDF catalogue failures", () => {
  it("accepts and distinguishes a missing recording from a transient failure", async () => {
    const missing = makeSong(1), transient = makeSong(2), useful = makeSong(3), recommendation = makeSong(4);
    const response = buildExplorationResponse({
      seeds: [missing, transient, useful],
      seedStatuses: { [missing.id]: { status: "not_found", message: "No existe en el catálogo." }, [transient.id]: { status: "unavailable", message: "Inténtalo de nuevo." } },
      recommendations: [{ song: recommendation, artistId: makeUuid(4, 1), reasons: [{ seedId: useful.id, score: 0.9, sharedTags: ["rock"], signals: [] }] }],
    });
    const coordinator = new ExplorationCoordinator("guest", async () => response);
    expect(await coordinator.start([missing, transient, useful])).toBe(true);
    const batch = coordinator.getSnapshot().batches[0];
    expect(batch.response.seedResults.map((result) => result.status)).toEqual(["not_found", "unavailable", "recommended"]);
    const html = renderToStaticMarkup(<RecommendationCoverage results={batch.response.seedResults} seeds={batch.inputs} />);
    expect(html).toContain("Canción no encontrada");
    expect(html).toContain("Datos temporalmente no disponibles");
    expect(html).toContain("No existe en el catálogo.");
  });

  it.each([
    { code: "TFIDF_LOCAL_CATALOG_REQUIRED", strategy: "tfidf_cosine" as const },
    { code: "RECOMMENDATION_LOCAL_CATALOG_REQUIRED", strategy: "hybrid" as const },
  ])("explains $code while keeping the previous exploration", async ({ code, strategy }) => {
    const seed = makeSong(1), recommendation = makeSong(2);
    const response = buildExplorationResponse({ seeds: [seed], recommendations: [{ song: recommendation, artistId: makeUuid(4, 1), reasons: [{ seedId: seed.id, score: 0.9, sharedTags: ["rock"], signals: [] }] }] });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({ ...response, strategy })).mockResolvedValueOnce(Response.json({ code, error: "Error" }, { status: 503 })));
    const coordinator = new ExplorationCoordinator("guest");
    expect(await coordinator.start([seed], strategy)).toBe(true);
    expect(await coordinator.alternatives()).toBe(false);
    const state = coordinator.getSnapshot();
    expect(state.batches).toHaveLength(1);
    expect(state.lastAttempt?.error).toContain("necesita el catálogo local");
    expect(state.lastAttempt?.error).toContain("Inténtalo cuando vuelva a estar disponible");
    expect(state.lastAttempt?.error).not.toContain("híbrida");
  });
});
