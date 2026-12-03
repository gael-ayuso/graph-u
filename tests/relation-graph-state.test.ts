import { describe, expect, it } from "vitest";
import type { RelationGraph } from "@/lib/musicbrainz-types";
import {
  MAX_EXPLORER_EDGES,
  MAX_EXPLORER_NODES,
  isGraphExpansion,
  mergeExpansion,
  type GraphExpansion,
} from "@/lib/relation-graph-state";

const node = (id: string): RelationGraph["nodes"][number] => ({
  id, type: "artist", mbid: id, label: id,
});

describe("isGraphExpansion", () => {
  const source = "recording:00000000-0000-0000-0000-000000000001";
  const target = "artist:00000000-0000-0000-0000-000000000002";
  const valid = () => ({ version: "v1", node: source, limit: 50, truncated: false,
    nodes: [
      { id: source, type: "recording", mbid: source.slice(10), label: "Recording" },
      { id: target, type: "artist", mbid: target.slice(7), label: "Artist" },
    ], edges: [{ id: `credited_artist:${source}:${target}`, source, target,
      type: "credited_artist", weight: 1, provenance: "observed" }] });

  it("accepts a valid edge and rejects coercible non-string relation types without throwing", () => {
    expect(isGraphExpansion(valid(), "v1", source)).toBe(true);
    const bad = valid();
    const edgeType = { toString: () => "credited_artist" };
    const edge = { ...bad.edges[0], type: edgeType };
    expect(() => isGraphExpansion({ ...bad, edges: [edge] }, "v1", source)).not.toThrow();
    expect(isGraphExpansion({ ...bad, edges: [edge] }, "v1", source)).toBe(false);
  });

  it("rejects inherited object property names as relation types", () => {
    const bad = valid();
    const edge = { ...bad.edges[0], type: "toString", id: `toString:${source}:${target}`,
      weight: Object.prototype.toString };
    expect(isGraphExpansion({ ...bad, edges: [edge] }, "v1", source)).toBe(false);
  });
});
const edge = (id: string, source: string, target: string): RelationGraph["edges"][number] => ({
  id, source, target, type: id, weight: 0.7, provenance: "observed",
});
const graph = (overrides: Partial<RelationGraph> = {}): RelationGraph => ({
  version: "v1", nodes: [node("a")], edges: [], seedNodes: { seed: "a" }, truncated: false,
  limits: { max_depth: 3, max_nodes: 300, max_edges: 800, neighbor_limit: 100,
    weights: {}, alpha: 0.85, max_iter: 100, tol: 1e-6, deadline_seconds: 35 },
  ...overrides,
});
const expansion = (overrides: Partial<GraphExpansion> = {}): GraphExpansion => ({
  version: "v1", node: "a", nodes: [node("a"), node("b")],
  edges: [edge("collaboration:a:b", "a", "b")], truncated: false, limit: 50,
  ...overrides,
});

describe("mergeExpansion", () => {
  it("deduplicates repeated observations but preserves different relations between the same nodes", () => {
    const initial = graph();
    const observed = expansion({ edges: [
      edge("collaboration:a:b", "a", "b"), edge("member:a:b", "a", "b"),
    ] });
    const once = mergeExpansion(initial, observed);
    const twice = mergeExpansion(once, observed);
    expect(twice.nodes.map((item) => item.id)).toEqual(["a", "b"]);
    expect(twice.edges.map((item) => item.id)).toEqual(["collaboration:a:b", "member:a:b"]);
    expect(initial.nodes.map((item) => item.id)).toEqual(["a"]);
    expect(initial.edges).toEqual([]);
    expect(twice.seedNodes).toEqual({ seed: "a" });
    expect(twice.truncated).toBe(false);
  });

  it.each([[true, false], [false, true]])(
    "preserves truncation reported by either input (%s, %s)", (existing, incoming) => {
      expect(mergeExpansion(graph({ truncated: existing }), expansion({ truncated: incoming })).truncated).toBe(true);
    },
  );

  it("enforces the node cap and omits edges whose endpoints were not admitted", () => {
    const existing = Array.from({ length: MAX_EXPLORER_NODES - 1 }, (_, i) => node(`n${i}`));
    const result = mergeExpansion(graph({ nodes: existing }), expansion({
      node: "n0", nodes: [node("admitted"), node("omitted")],
      edges: [edge("kept", "n0", "admitted"), edge("dropped", "n0", "omitted")],
    }));
    expect(result.nodes).toHaveLength(MAX_EXPLORER_NODES);
    expect(result.nodes.some((item) => item.id === "omitted")).toBe(false);
    expect(result.edges.map((item) => item.id)).toEqual(["kept"]);
    expect(result.truncated).toBe(true);
  });

  it("enforces the edge cap without discarding already observed edges", () => {
    const existing = Array.from({ length: MAX_EXPLORER_EDGES - 1 }, (_, i) => edge(`e${i}`, "a", "b"));
    const result = mergeExpansion(graph({ nodes: [node("a"), node("b")], edges: existing }), expansion({
      edges: [edge("admitted", "a", "b"), edge("omitted", "a", "b")],
    }));
    expect(result.edges).toHaveLength(MAX_EXPLORER_EDGES);
    expect(result.edges.map((item) => item.id)).toContain("admitted");
    expect(result.edges.map((item) => item.id)).not.toContain("omitted");
    expect(result.truncated).toBe(true);
  });

  it("does not add a neighbor when its only edge cannot fit", () => {
    const existing = Array.from({ length: MAX_EXPLORER_EDGES }, (_, i) => edge(`e${i}`, "a", "a"));
    const result = mergeExpansion(graph({ edges: existing }), expansion());
    expect(result.nodes.map((item) => item.id)).toEqual(["a"]);
    expect(result.edges).toHaveLength(MAX_EXPLORER_EDGES);
    expect(result.truncated).toBe(true);
  });

  it("rejects expansion from another model version", () => {
    expect(() => mergeExpansion(graph(), expansion({ version: "v2" }))).toThrow("GRAPH_VERSION_MISMATCH");
  });
});
