import type { BlendSignal, RecommendationBlend, RecommendationReason, RelationGraph, Song } from "./musicbrainz-types";
import type { ExplorationRequest, ExplorationResponse, ResolvedSeed } from "./recommendation-exploration";

const uuid = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i;
export function canonicalId(value: unknown): string {
  if (typeof value !== "string" || !uuid.test(value)) throw new Error("Identificador de canción o artista inválido.");
  return value.toLowerCase();
}
// JSON fields remain dynamically typed until the checks below validate each field.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
const object = (v: unknown): v is Record<string, any> => !!v && typeof v === "object" && !Array.isArray(v); // Runtime boundary for untrusted JSON.
const strings = (v: unknown): v is string[] => Array.isArray(v) && v.every((x) => typeof x === "string" && x.trim().length > 0);
const unique = (a: string[]) => new Set(a).size === a.length;
const same = (a: string[], b: string[]) => a.length === b.length && new Set(a).size === a.length && a.every((x) => b.includes(x));
const validSignals = new Set(["songs", "versions", "listeners", "collab"]);
const graphId = (id: string) => {
  const parts = id.split(":");
  const count = parts[0] === "artist" ? 3 : 1;
  for (let i = 1; i <= count && i < parts.length; i++) if (uuid.test(parts[i])) parts[i] = parts[i].toLowerCase();
  return parts.join(":");
};
function song(value: unknown): Song {
  if (!object(value) || typeof value.title !== "string" || !value.title.trim() || typeof value.artist !== "string" || !value.artist.trim() || !(value.release === null || typeof value.release === "string") || !(value.comment === null || typeof value.comment === "string") || !(value.duration === null || (typeof value.duration === "number" && Number.isFinite(value.duration)))) throw new Error("Canción inválida.");
  return { id: canonicalId(value.id), title: value.title, artist: value.artist, release: value.release, comment: value.comment, duration: value.duration };
}
export function canonicalSong(value: unknown): Song { return song(value); }

/** Validates and canonicalizes an entire response before it can affect the exploration. */
export function validateExplorationResponse(input: unknown, request: ExplorationRequest): ExplorationResponse {
  const fail = (): never => { throw new Error("La respuesta de recomendaciones es incompleta o inconsistente."); };
  if (!object(input) || !strings(input.seedTags) || !Array.isArray(input.recommendations) || input.recommendations.length > request.limit || !Array.isArray(input.seedResults) || !object(input.graph) || !Array.isArray(input.graph.nodes) || !Array.isArray(input.graph.edges)) return fail();
  let resolvedSeeds: ResolvedSeed[] | undefined;
  if (request.source === "favorites") {
    if (!Array.isArray(input.resolvedSeeds) || input.resolvedSeeds.length > 10) return fail();
    resolvedSeeds = input.resolvedSeeds.map((entry: unknown) => {
      if (!object(entry) || !Array.isArray(entry.sources) || !entry.sources.length) return fail();
      const recordingId = canonicalId(entry.recordingId);
      const resolvedSong = song(entry.song);
      if (resolvedSong.id !== recordingId) return fail();
      const sources = entry.sources.map((source: unknown) => {
        if (!object(source)) return fail();
        if (source.type === "favoriteRecording" || source.type === "like") return { type: source.type };
        if (source.type === "favoriteArtist") return { type: source.type, artistId: canonicalId(source.artistId) };
        return fail();
      });
      return { recordingId, song: resolvedSong, sources } as ResolvedSeed;
    });
    if (!unique(resolvedSeeds!.map((entry) => entry.recordingId))) return fail();
  }
  const seeds = resolvedSeeds ? resolvedSeeds.map((entry) => entry.recordingId) : request.seeds.map((s) => s.id);
  const isWeighted = request.strategy === "weighted_hybrid" && seeds.length > 0;
  if (input.strategy === "weighted_hybrid" && !isWeighted) return fail();
  const channels: BlendSignal[] = ["tags", "graph", "listens"];
  const close = (a: number, b: number) => Math.abs(a - b) <= 1e-6;
  const finiteUnit = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v) && v >= 0 && v <= 1;
  let blend: RecommendationBlend | undefined;
  if (isWeighted) {
    const b = input.blend;
    if (input.strategy !== "weighted_hybrid" || input.modelVersion !== "weighted-hybrid-v1" || typeof input.datasetVersion !== "string" || !/^weighted-sha256:[a-f0-9]{64}$/.test(input.datasetVersion) || !object(b) || b.policy !== "request_available_max_v1" || b.diversification !== "artist_rounds_v1" || !object(b.weights) || !object(b.effectiveWeights) || !object(b.signals)) return fail();
    for (const channel of channels) {
      const signal = b.signals[channel];
      if (!finiteUnit(b.weights[channel]) || !finiteUnit(b.effectiveWeights[channel]) || !object(signal) || !["available", "empty", "unavailable", "disabled"].includes(signal.status) || !(signal.modelVersion === null || typeof signal.modelVersion === "string") || !(signal.datasetVersion === null || typeof signal.datasetVersion === "string") || (signal.status !== "available" && b.effectiveWeights[channel] !== 0)) return fail();
    }
    const total = channels.reduce((sum, c) => sum + b.weights[c], 0);
    const effective = channels.reduce((sum, c) => sum + b.effectiveWeights[c], 0);
    if (!close(total, 1) || !close(effective, channels.some((c) => b.signals[c].status === "available") ? 1 : 0)) return fail();
    blend = b as RecommendationBlend;
  } else if (input.blend !== undefined) return fail();
  const isRelation = request.strategy === "graph_pagerank" && seeds.length > 0;
  if (!isRelation && (input.strategy === "graph_pagerank" || input.relationGraph !== undefined)) return fail();
  if (request.strategy === "tfidf_cosine" && seeds.length && input.strategy !== "tfidf_cosine") return fail();
  if ((!request.strategy || request.strategy === "hybrid") && input.strategy !== undefined && input.strategy !== "hybrid") return fail();
  let relationGraph: RelationGraph | undefined;
  const relationEdges = new Map<string, RelationGraph["edges"][number]>();
  if (isRelation) {
    const g = input.relationGraph;
    if (input.strategy !== "graph_pagerank" || input.modelVersion !== "musicbrainz-relations-pagerank-v1" ||
        typeof input.datasetVersion !== "string" || !/^subgraph-sha256:[a-f0-9]{64}$/.test(input.datasetVersion) || !object(g) || g.version !== input.modelVersion ||
        !Array.isArray(g.nodes) || !Array.isArray(g.edges) || g.nodes.length > 300 || g.edges.length > 800 ||
        !object(g.seedNodes) || typeof g.truncated !== "boolean" || !object(g.limits)) return fail();
    const limits = g.limits;
    if (limits.max_depth !== 3 || limits.max_nodes !== 300 || limits.max_edges !== 800 || limits.neighbor_limit !== 100 ||
        limits.alpha !== 0.85 || limits.max_iter !== 100 || limits.tol !== 1e-6 || limits.deadline_seconds !== 35 || !object(limits.weights) ||
        limits.weights.credited_artist !== 1 || limits.weights.artist_recording !== 1 || limits.weights.collaboration !== 0.7 ||
        limits.weights.collaboration_reverse !== 0.7 || limits.weights.member_of_band !== 0.7 || limits.weights.member_of_band_reverse !== 0.7) return fail();
    const validNodes = new Map<string, RelationGraph["nodes"][number]>();
    for (const n of g.nodes) {
      if (!object(n) || (n.type !== "recording" && n.type !== "artist") || typeof n.label !== "string") return fail();
      const mbid = canonicalId(n.mbid), id = `${n.type}:${mbid}`;
      if (n.id !== id || validNodes.has(id)) return fail();
      validNodes.set(id, { id, type: n.type, mbid, label: n.label });
    }
    const types = new Set(["credited_artist", "artist_recording", "collaboration", "collaboration_reverse", "member_of_band", "member_of_band_reverse"]);
    for (const e of g.edges) {
      if (!object(e) || typeof e.id !== "string" || typeof e.type !== "string" || !types.has(e.type) ||
          typeof e.source !== "string" || typeof e.target !== "string" || !validNodes.has(e.source) || !validNodes.has(e.target) ||
          typeof e.weight !== "number" || !Number.isFinite(e.weight) || e.weight !== limits.weights[e.type] ||
          e.id !== `${e.type}:${e.source}:${e.target}` || relationEdges.has(e.id)) return fail();
      const from = validNodes.get(e.source)!, to = validNodes.get(e.target)!;
      if ((e.type === "credited_artist" && (from.type !== "recording" || to.type !== "artist")) ||
          (e.type === "artist_recording" && (from.type !== "artist" || to.type !== "recording")) ||
          (e.type !== "credited_artist" && e.type !== "artist_recording" && (from.type !== "artist" || to.type !== "artist")) ||
          e.provenance !== (e.type === "artist_recording" || e.type.endsWith("_reverse") ? "derived_reverse" : "observed")) return fail();
      relationEdges.set(e.id, e as RelationGraph["edges"][number]);
    }
    const seedNodes: Record<string, string> = {};
    for (const [seed, node] of Object.entries(g.seedNodes)) {
      const canonicalSeed = canonicalId(seed);
      if (!seeds.includes(canonicalSeed) || typeof node !== "string" || validNodes.get(node)?.type !== "recording") return fail();
      seedNodes[canonicalSeed] = node;
    }
    relationGraph = { version: g.version, nodes: [...validNodes.values()], edges: [...relationEdges.values()], seedNodes,
      truncated: g.truncated, limits: g.limits as RelationGraph["limits"] };
  }
  const excluded = new Set(request.excludeRecordings);
  const recIds: string[] = [];
  const expectedNodes = new Map<string, string>();
  const expectedEdges = new Set<string>();
  const edge = (from: string, to: string) => expectedEdges.add(JSON.stringify([from, to]));
  seeds.forEach((id) => expectedNodes.set(`seed:${id}`, "seed"));
  const recommendations = input.recommendations.map((r: unknown) => {
    if (!object(r) || !Array.isArray(r.reasons) || !r.reasons.length || !strings(r.seedIds) || !strings(r.sharedTags) || !strings(r.signals) || !r.signals.every((x: string) => validSignals.has(x) || (isWeighted && (x === "graph" || x === "listens"))) || typeof r.score !== "number" || !Number.isFinite(r.score) || ((isRelation || isWeighted) && (r.score < 0 || r.score > 1 + 1e-6))) return fail();
    if (isWeighted) {
      if (!object(r.signalScores)) return fail();
      let sum = 0;
      for (const channel of channels) {
        const score = r.signalScores[channel];
        if (!object(score) || !finiteUnit(score.contribution) || !((score.rawScore === null && score.normalizedScore === null && score.contribution === 0) || (typeof score.rawScore === "number" && Number.isFinite(score.rawScore) && score.rawScore >= 0 && finiteUnit(score.normalizedScore) && blend!.signals[channel].status === "available" && close(score.contribution, blend!.effectiveWeights[channel] * score.normalizedScore)))) return fail();
        sum += score.contribution;
      }
      if (!close(r.score, sum)) return fail();
    } else if (r.signalScores !== undefined) return fail();
    const item = song(r.song); const artistId = canonicalId(r.artistId);
    if (excluded.has(item.id) || request.excludeArtists.includes(artistId) || seeds.includes(item.id) || recIds.includes(item.id) ||
        (isRelation && Object.values(relationGraph!.seedNodes).includes(`recording:${item.id}`)) ||
        ((isRelation || isWeighted) && request.excludeVersions.some((version) => version.artistId === artistId && version.title.trim().toLowerCase() === item.title.trim().toLowerCase()))) return fail();
    recIds.push(item.id);
    const seedIds = r.seedIds.map(canonicalId);
    const reasons = r.reasons.map((reason: unknown) => {
      if (!object(reason) || (isRelation ? reason.score !== undefined : typeof reason.score !== "number" || !Number.isFinite(reason.score) || (isWeighted && reason.score < 0)) || !strings(reason.sharedTags) || !strings(reason.signals) || !reason.signals.every((x: string) => validSignals.has(x) || (isWeighted && (x === "graph" || x === "listens")))) return fail();
      const seedId = canonicalId(reason.seedId);
      if (!seeds.includes(seedId)) return fail();
      let tagSource: RecommendationReason["tagSource"];
      if (reason.tagSource !== undefined) {
        const source = reason.tagSource;
        if (request.strategy !== "tfidf_cosine" || !object(source) || !reason.sharedTags.length ||
            (source.type !== "recording" && source.type !== "artist" && source.type !== "album") ||
            typeof source.name !== "string" || !source.name.trim()) return fail();
        tagSource = { type: source.type, id: canonicalId(source.id), name: source.name };
      }
      let connectionIds: string[] | undefined;
      if (isRelation) {
        if (!strings(reason.connectionIds) || !reason.connectionIds.length || reason.sharedTags.length || reason.signals.length) return fail();
        connectionIds = reason.connectionIds;
        let current = relationGraph!.seedNodes[seedId];
        if (!current) return fail();
        for (const id of connectionIds!) {
          const connection = relationEdges.get(id);
          if (!connection || connection.source !== current) return fail();
          current = connection.target;
        }
        if (current !== `recording:${item.id}`) return fail();
      }
      const artistNode = `artist:${seedId}:${artistId}:${item.id}`;
      expectedNodes.set(`song:${item.id}`, "song"); expectedNodes.set(artistNode, "artist"); edge(artistNode, `song:${item.id}`);
      for (const tag of reason.sharedTags) { const node = `tag:${seedId}:${tag}`; expectedNodes.set(node, "tag"); edge(`seed:${seedId}`, node); edge(node, artistNode); }
      for (const signal of reason.signals) { const node = `signal:${seedId}:${signal}`; expectedNodes.set(node, "signal"); edge(`seed:${seedId}`, node); edge(node, artistNode); }
      return { seedId, ...(isRelation ? {} : { score: reason.score }), sharedTags: [...reason.sharedTags], signals: [...reason.signals], ...(connectionIds ? { connectionIds } : {}), ...(tagSource ? { tagSource } : {}) };
    });
    if (!same(seedIds, reasons.map((x: { seedId: string }) => x.seedId)) || (!isRelation && reasons.some((reason: { sharedTags: string[]; signals: string[] }) => !reason.sharedTags.length && !reason.signals.length))) return fail();
    const tags = [...new Set<string>(reasons.flatMap((reason: { sharedTags: string[] }) => reason.sharedTags))];
    const signals = [...new Set<string>(reasons.flatMap((reason: { signals: string[] }) => reason.signals))];
    if (!same(r.sharedTags, tags) || !same(r.signals, signals) || (!isRelation && !isWeighted && r.score !== Math.max(...reasons.map((reason) => reason.score)))) return fail();
    return { song: item, artistId, seedIds, reasons, score: r.score, sharedTags: [...r.sharedTags], signals: [...r.signals], ...(isWeighted ? { signalScores: r.signalScores } : {}), ...(r.resultId === undefined ? {} : { resultId: canonicalId(r.resultId) }) };
  });
  const statuses = new Set(["recommended", "no_candidates", "no_tracks", "no_vector", "limit", "search_limit", "unavailable", "not_found"]);
  if (!unique(recommendations.flatMap((r) => r.resultId ? [r.resultId] : []))) return fail();
  const seedResults = input.seedResults.map((r: unknown) => {
    if (!object(r) || typeof r.title !== "string" || typeof r.artist !== "string" || typeof r.message !== "string" || !statuses.has(r.status) || !strings(r.recommendationIds) || !(r.searchLimited === undefined || typeof r.searchLimited === "boolean")) return fail();
    const seedId = canonicalId(r.seedId); const recommendationIds = r.recommendationIds.map(canonicalId);
    if (!seeds.includes(seedId) || !same(recommendationIds, recommendations.filter((rec: { seedIds: string[] }) => rec.seedIds.includes(seedId)).map((rec: { song: Song }) => rec.song.id)) || (r.status === "recommended") !== (recommendationIds.length > 0)) return fail();
    if (r.status !== "recommended") { expectedNodes.set(`status:${seedId}`, "status"); edge(`seed:${seedId}`, `status:${seedId}`); }
    return { seedId, title: r.title, artist: r.artist, status: r.status, message: r.message, recommendationIds, ...(r.artistId === undefined ? {} : { artistId: r.artistId === null ? null : canonicalId(r.artistId) }), ...(r.searchLimited === undefined ? {} : { searchLimited: r.searchLimited }) };
  });
  if (!same(seedResults.map((r: { seedId: string }) => r.seedId), seeds)) return fail();
  if (isRelation && seedResults.some((seed: { seedId: string; status: string }) => (seed.status === "not_found") === !!relationGraph!.seedNodes[seed.seedId])) return fail();
  const nodes = input.graph.nodes.map((node: unknown) => {
    if (!object(node) || typeof node.id !== "string" || typeof node.label !== "string" || typeof node.type !== "string" || !(node.detail === undefined || typeof node.detail === "string") || !(node.score === undefined || (typeof node.score === "number" && Number.isFinite(node.score)))) return fail();
    const id = graphId(node.id); if (isRelation || expectedNodes.get(id) !== node.type) return fail();
    return { ...node, id };
  });
  if (!unique(nodes.map((n: { id: string }) => n.id)) || nodes.length !== (isRelation ? 0 : expectedNodes.size)) return fail();
  const edges = input.graph.edges.map((e: unknown) => {
    if (!object(e) || typeof e.from !== "string" || typeof e.to !== "string") return fail();
    const from = graphId(e.from), to = graphId(e.to); if (isRelation || !expectedEdges.has(JSON.stringify([from, to]))) return fail(); return { from, to };
  });
  if (!unique(edges.map((e: { from: string; to: string }) => JSON.stringify([e.from, e.to]))) || edges.length !== (isRelation ? 0 : expectedEdges.size)) return fail();
  let diagnostics: ExplorationResponse["diagnostics"];
  if (input.diagnostics !== undefined) {
    if (!object(input.diagnostics) || !strings(input.diagnostics.catalogFailures) || !strings(input.diagnostics.artistsWithoutEligibleRecording) || !(input.diagnostics.artistsSearchLimited === undefined || strings(input.diagnostics.artistsSearchLimited))) return fail();
    diagnostics = { catalogFailures: [...input.diagnostics.catalogFailures], artistsWithoutEligibleRecording: [...input.diagnostics.artistsWithoutEligibleRecording], ...(input.diagnostics.artistsSearchLimited === undefined ? {} : { artistsSearchLimited: [...input.diagnostics.artistsSearchLimited] }) };
  }
  return { seedTags: [...input.seedTags], recommendations, seedResults, graph: { nodes, edges }, ...(isRelation ? { strategy: "graph_pagerank", modelVersion: input.modelVersion, datasetVersion: input.datasetVersion, relationGraph } : {}), ...(isWeighted ? { strategy: "weighted_hybrid", modelVersion: input.modelVersion, datasetVersion: input.datasetVersion, blend } : {}), ...(input.requestId === undefined ? {} : { requestId: canonicalId(input.requestId) }), ...(resolvedSeeds ? { resolvedSeeds } : {}), ...(diagnostics ? { diagnostics } : {}) } as ExplorationResponse;
}
