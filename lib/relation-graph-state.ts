import type { RelationGraph } from "@/lib/musicbrainz-types";

export type GraphExpansion = {
  version: string;
  node: string;
  nodes: RelationGraph["nodes"];
  edges: RelationGraph["edges"];
  truncated: boolean;
  limit: number;
};

export const MAX_EXPLORER_NODES = 500;
export const MAX_EXPLORER_EDGES = 1200;

const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const weights: Record<string, number> = { credited_artist: 1, artist_recording: 1, collaboration: 0.7, collaboration_reverse: 0.7, member_of_band: 0.7, member_of_band_reverse: 0.7 };

export function isGraphExpansion(value: unknown, version: string, source: string): value is GraphExpansion {
  if (!value || typeof value !== "object") return false;
  const data = value as GraphExpansion;
  if (data.version !== version || data.node !== source || data.limit !== 50 || typeof data.truncated !== "boolean" || !Array.isArray(data.nodes) || !Array.isArray(data.edges) || data.nodes.length > 51 || data.edges.length > 50) return false;
  const ids = new Set<string>();
  for (const node of data.nodes) {
    if (!node || (node.type !== "artist" && node.type !== "recording") || typeof node.mbid !== "string" || !uuid.test(node.mbid) || node.id !== `${node.type}:${node.mbid}` || typeof node.label !== "string" || !node.label.trim() || node.label.length > 1000 || ids.has(node.id)) return false;
    ids.add(node.id);
  }
  if (!ids.has(source)) return false;
  const edgeIds = new Set<string>();
  for (const edge of data.edges) {
    if (!edge || edge.source !== source || !ids.has(edge.target) || typeof edge.type !== "string" || !Object.prototype.hasOwnProperty.call(weights, edge.type) || edge.weight !== weights[edge.type] || edge.id !== `${edge.type}:${source}:${edge.target}` || edgeIds.has(edge.id)) return false;
    const inverse = edge.type === "artist_recording" || edge.type.endsWith("_reverse");
    if (edge.provenance !== (inverse ? "derived_reverse" : "observed")) return false;
    if (edge.type === "credited_artist" ? !source.startsWith("recording:") || !edge.target.startsWith("artist:") : edge.type === "artist_recording" ? !source.startsWith("artist:") || !edge.target.startsWith("recording:") : !source.startsWith("artist:") || !edge.target.startsWith("artist:")) return false;
    edgeIds.add(edge.id);
  }
  return [...ids].every((id) => id === source || data.edges.some((edge) => edge.target === id));
}

/** Expansion is a separate observation, never a new PageRank input snapshot. */
export function mergeExpansion(graph: RelationGraph, expansion: GraphExpansion): RelationGraph {
  if (graph.version !== expansion.version) throw new Error("GRAPH_VERSION_MISMATCH");
  const nodes = new Map(graph.nodes.map((node) => [node.id, node]));
  const edges = new Map(graph.edges.map((edge) => [edge.id, edge]));
  let truncated = graph.truncated || expansion.truncated;
  const incoming = new Map(expansion.nodes.map((node) => [node.id, node]));
  for (const edge of expansion.edges) {
    if (edges.has(edge.id)) continue;
    const missing = [...new Set([edge.source, edge.target])].filter((id) => !nodes.has(id));
    if (edges.size >= MAX_EXPLORER_EDGES || nodes.size + missing.length > MAX_EXPLORER_NODES || missing.some((id) => !incoming.has(id))) { truncated = true; continue; }
    for (const id of missing) nodes.set(id, incoming.get(id)!);
    edges.set(edge.id, edge);
  }
  return { ...graph, nodes: [...nodes.values()], edges: [...edges.values()], truncated };
}
