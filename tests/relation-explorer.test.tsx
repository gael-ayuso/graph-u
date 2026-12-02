import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ExplorationBatch } from "@/lib/recommendation-exploration";
import { buildPageRankResponse } from "./fixtures/graph-pagerank";
import { makeSong, makeUuid } from "./fixtures/recommendation-exploration";
import { clickButton, createMemoryStorage, deferred, findButtons, findHostNodes, getTextContent, jsonResponse,
  reactTestRuntime, type VElement } from "./helpers/recommendation-library-harness";

vi.mock("react", async () => {
  const { reactTestRuntime: runtime } = await import("./helpers/recommendation-library-harness");
  return { ...runtime.reactMock, useMemo: (fn: () => unknown) => fn() };
});
vi.mock("react/jsx-runtime", async () => (await import("./helpers/recommendation-library-harness")).reactTestRuntime.jsxRuntimeMock);
vi.mock("react/jsx-dev-runtime", async () => (await import("./helpers/recommendation-library-harness")).reactTestRuntime.jsxRuntimeMock);
vi.mock("next/link", async () => {
  const { jsxElement } = await import("./helpers/recommendation-library-harness");
  return { default: (props: Record<string, unknown>) => jsxElement("a", props) };
});
vi.mock("next/dynamic", async () => {
  const { jsxElement } = await import("./helpers/recommendation-library-harness");
  return { default: () => (props: Record<string, unknown>) => jsxElement("mock-graph", props) };
});
vi.mock("@/components/recommendation-library", () => ({ RecommendationActions: () => null }));
vi.mock("@/components/recommendation-exploration-provider", () => ({
  useRecommendationExploration: () => ({ state: { selectedIds: [], pending: null }, select: vi.fn() }),
}));

import { RelationExplorer } from "@/components/relation-explorer";

const seed = makeSong(1);
const candidate = makeSong(2);
const makeBatch = (): ExplorationBatch => ({ id: "batch", inputs: [seed], originBatchIds: [],
  newSongIds: [candidate.id], response: buildPageRankResponse([seed], candidate) });
const tree = () => reactTestRuntime.getTree();
const text = () => getTextContent(tree());
const button = (name: string) => {
  const matches = findButtons(tree(), name);
  expect(matches).toHaveLength(1);
  return matches[0];
};
const connectionButton = (name: string) => {
  const matches = findButtons(tree(), name);
  expect(matches.length).toBeGreaterThan(0);
  return matches[0];
};
async function mount(batch = makeBatch()) {
  await reactTestRuntime.mount(<RelationExplorer batch={batch} /> as unknown as VElement);
}

describe("relation explorer interactions", () => {
  beforeEach(() => vi.stubGlobal("fetch", vi.fn()));
  afterEach(() => {
    reactTestRuntime.unmount();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it("offers textual connection navigation and a link to the selected catalog record", async () => {
    await mount();
    expect(text()).toContain("El grafo original alcanzó sus límites");
    expect(text()).toContain("no descompone la puntuación PageRank");
    clickButton(connectionButton(`Seleccionar ${candidate.artist}`));
    await reactTestRuntime.flush();
    const link = findHostNodes(tree(), (item) => item.tag === "a" && getTextContent(item) === "Abrir ficha");
    expect(link).toHaveLength(1);
    expect(link[0].props.href).toContain("/catalogo/artistas/");
    expect(text()).toContain(`Conexiones de ${candidate.artist}`);
    expect(text()).toContain("inversa derivada");
  });

  it("ignores a late response after selecting another node even when fetch ignores abort", async () => {
    const batch = makeBatch();
    const pending = deferred<Response>();
    vi.mocked(fetch).mockReturnValueOnce(pending.promise);
    await mount(batch);
    clickButton(button("Cargar relaciones"));
    await reactTestRuntime.flush();
    expect(text()).toContain("Consultando relaciones");
    const init = vi.mocked(fetch).mock.calls[0][1] as RequestInit;
    clickButton(connectionButton(`Seleccionar ${candidate.artist}`));
    await reactTestRuntime.flush();
    expect(init.signal?.aborted).toBe(true);
    const lateId = makeUuid(41, 1);
    const late = { id: `artist:${lateId}`, type: "artist", mbid: lateId, label: "Respuesta obsoleta" };
    const source = `recording:${candidate.id}`;
    const lateEdge = { id: `credited_artist:${source}:${late.id}`, source, target: late.id,
      type: "credited_artist", weight: 1, provenance: "observed" };
    pending.resolve(jsonResponse({ version: batch.response.relationGraph!.version,
      node: source, nodes: [batch.response.relationGraph!.nodes.find((node) => node.id === source), late],
      edges: [lateEdge], truncated: false, limit: 50 }));
    await reactTestRuntime.flush();
    expect(text()).toContain(`Conexiones de ${candidate.artist}`);
    expect(text()).not.toContain("Respuesta obsoleta");
    expect(text()).not.toContain("No se encontraron relaciones adicionales");
  });

  it("shows an empty expansion and a recoverable error", async () => {
    const batch = makeBatch();
    vi.mocked(fetch).mockResolvedValueOnce(jsonResponse({ version: batch.response.relationGraph!.version,
      node: `recording:${candidate.id}`, nodes: [batch.response.relationGraph!.nodes.find((node) => node.id === `recording:${candidate.id}`)], edges: [], truncated: true, limit: 50 }));
    await mount(batch);
    clickButton(button("Cargar relaciones"));
    await reactTestRuntime.flush();
    expect(text()).toContain("No se encontraron relaciones adicionales para este nodo");
    expect(text()).toContain("La ampliación alcanzó sus límites");
    vi.mocked(fetch).mockResolvedValueOnce(jsonResponse({ error: "Catálogo no disponible" }, 503));
    clickButton(button("Cargar relaciones"));
    await reactTestRuntime.flush();
    expect(text()).toContain("Catálogo no disponible");
    expect(button("Cargar relaciones").props.disabled).toBe(false);
  });

  it("rejects a malformed expansion and leaves existing connections available", async () => {
    const batch = makeBatch();
    vi.mocked(fetch).mockResolvedValueOnce(jsonResponse({ version: batch.response.relationGraph!.version,
      node: `recording:${candidate.id}`, nodes: [], edges: [], truncated: false, limit: 50 }));
    await mount(batch);
    clickButton(button("Cargar relaciones"));
    await reactTestRuntime.flush();
    expect(text()).toContain("Las relaciones recibidas son incompatibles");
    expect(connectionButton(`Seleccionar ${candidate.artist}`)).toBeDefined();
    expect(button("Cargar relaciones").props.disabled).toBe(false);
  });

  it("aborts an in-flight expansion when unmounted", async () => {
    const pending = deferred<Response>();
    vi.mocked(fetch).mockReturnValueOnce(pending.promise);
    await mount();
    clickButton(button("Cargar relaciones"));
    const init = vi.mocked(fetch).mock.calls[0][1] as RequestInit;
    reactTestRuntime.unmount();
    expect(init.signal?.aborted).toBe(true);
  });

  it("renders the empty graph state", async () => {
    const batch = makeBatch();
    batch.response.relationGraph!.nodes = [];
    batch.response.relationGraph!.edges = [];
    await mount(batch);
    expect(text()).toContain("No hay relaciones para mostrar");
    expect(findButtons(tree(), "Cargar relaciones")).toHaveLength(0);
  });

  it("keeps the original recommendation explanation when a path step is another recommendation", async () => {
    const batch = makeBatch();
    const graph = batch.response.relationGraph!;
    const intermediate = makeSong(3, { title: "Paso intermedio" });
    const artistId = makeUuid(42, 1);
    const artistNode = `artist:${artistId}`;
    const intermediateNode = `recording:${intermediate.id}`;
    const existingArtist = graph.edges[0].target;
    const makeEdge = (type: string, source: string, target: string, provenance: "observed" | "derived_reverse") =>
      ({ id: `${type}:${source}:${target}`, source, target, type, weight: 1, provenance });
    const path = [graph.edges[0], makeEdge("artist_recording", existingArtist, intermediateNode, "derived_reverse"),
      makeEdge("credited_artist", intermediateNode, artistNode, "observed"),
      makeEdge("artist_recording", artistNode, `recording:${candidate.id}`, "derived_reverse")];
    graph.nodes.push({ id: intermediateNode, type: "recording", mbid: intermediate.id, label: intermediate.title },
      { id: artistNode, type: "artist", mbid: artistId, label: "Otro artista" });
    graph.edges = path;
    batch.response.recommendations[0].reasons[0].connectionIds = path.map((edge) => edge.id);
    batch.response.recommendations.push({ ...batch.response.recommendations[0], song: intermediate,
      reasons: [{ ...batch.response.recommendations[0].reasons[0], connectionIds: path.slice(0, 2).map((edge) => edge.id) }] });
    await mount(batch);
    clickButton(connectionButton(`Seleccionar ${intermediate.title}`));
    await reactTestRuntime.flush();
    expect(text()).toContain(`Camino ilustrativo hacia ${candidate.title}`);
    expect(text()).toContain(`Conexiones de ${intermediate.title}`);
    const visual = findHostNodes(tree(), (item) => item.tag === "mock-graph")[0];
    const displayed = visual.props.graph as { edges: { id: string; width: number }[] };
    expect(displayed.edges.filter((edge) => edge.width === 3).map((edge) => edge.id)).toEqual(path.map((edge) => edge.id));
  });

  it("promotes an existing recording without replacing its saved metadata", async () => {
    const storage = createMemoryStorage();
    const saved = { ...candidate, title: "Título guardado", release: "Álbum guardado", duration: 1234,
      comment: "Comentario guardado", customMetadata: "conservar" };
    storage.storage.setItem("graphu.demo.songs.v1", JSON.stringify([seed, saved]));
    vi.stubGlobal("window", { localStorage: storage.storage, dispatchEvent: vi.fn() });
    vi.mocked(fetch).mockResolvedValueOnce(jsonResponse({ recordingMbid: candidate.id, title: "Otro título",
      artistName: "Otro artista", durationMs: 999, comment: null }));
    await mount();
    clickButton(button("Usar desde Mi lista"));
    await reactTestRuntime.flush();
    expect(JSON.parse(storage.storage.getItem("graphu.demo.songs.v1")!)).toEqual([saved, seed]);
    expect(text()).toContain("Grabación disponible en Mi lista");
  });
});
