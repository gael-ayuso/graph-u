import { afterEach, expect, it, vi } from "vitest";
import { buildPageRankResponse } from "./fixtures/graph-pagerank";
import { makeSong } from "./fixtures/recommendation-exploration";
import { createMemoryStorage, findHostNodes, getTextContent, reactTestRuntime,
  type VElement } from "./helpers/recommendation-library-harness";

vi.mock("react", async () => {
  const { reactTestRuntime: runtime } = await import("./helpers/recommendation-library-harness");
  return { ...runtime.reactMock, useMemo: (fn: () => unknown) => fn(),
    useSyncExternalStore: (subscribe: (cb: () => void) => () => void, snapshot: () => unknown) => {
      const [, update] = runtime.reactMock.useState(0);
      runtime.reactMock.useEffect(() => subscribe(() => update((value) => value + 1)), [subscribe]);
      return snapshot();
    } };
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
vi.mock("@clerk/nextjs", () => ({ useAuth: () => ({ isLoaded: true, userId: null }) }));

import { GraphExplorer } from "@/components/graph-explorer";
import { RecommendationExplorationProvider } from "@/components/recommendation-exploration-provider";
import { RecommendationLibraryProvider } from "@/components/recommendation-library";

afterEach(() => { reactTestRuntime.unmount(); vi.unstubAllGlobals(); });

it("restores a PageRank batch and opens its relation graph through its batch link", async () => {
  const seed = makeSong(1);
  const candidate = makeSong(2);
  const response = buildPageRankResponse([seed], candidate);
  const batch = { id: "batch-1", inputs: [seed], originBatchIds: [], newSongIds: [candidate.id], response };
  const local = createMemoryStorage();
  const session = createMemoryStorage();
  session.storage.setItem("graphu.exploration.v1:guest", JSON.stringify({
    id: "exploration-1", strategy: "graph_pagerank", originals: [seed],
    songsById: { [seed.id]: { song: seed, artistId: null, batchId: null },
      [candidate.id]: { song: candidate, artistId: response.recommendations[0].artistId, batchId: batch.id } },
    batches: [batch], selectedIds: [], focusedBatchId: null,
  }));
  vi.stubGlobal("localStorage", local.storage);
  vi.stubGlobal("window", { localStorage: local.storage, sessionStorage: session.storage,
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
    matchMedia: () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }) });
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  await reactTestRuntime.mount(<RecommendationLibraryProvider><RecommendationExplorationProvider>
    <GraphExplorer />
  </RecommendationExplorationProvider></RecommendationLibraryProvider> as unknown as VElement);
  const tree = () => reactTestRuntime.getTree();
  expect(getTextContent(tree())).toContain("Tanda 1");
  const links = findHostNodes(tree(), (item) => item.tag === "a" && getTextContent(item) === "Ver grafo de esta tanda");
  expect(links).toHaveLength(1);
  expect(links[0].props.href).toBe("/explorar/grafo");
  (links[0].props.onClick as (event: object) => void)({});
  await reactTestRuntime.flush();
  expect(getTextContent(tree())).toContain("Relaciones de la tanda");
  expect(getTextContent(tree())).toContain(`Conexiones de ${candidate.title}`);
  expect(getTextContent(tree())).toContain("inversa derivada");
  expect(fetchMock).not.toHaveBeenCalled();
});
