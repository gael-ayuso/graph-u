import type { RelationGraph, Song } from "@/lib/musicbrainz-types";
import type { ExplorationResponse } from "@/lib/recommendation-exploration";
import { makeUuid } from "./recommendation-exploration";

export function buildPageRankResponse(
  seeds: Song[],
  candidate: Song,
  artistId = makeUuid(40, 1),
  persistence?: { requestId: string; resultId: string },
) {
  const artist = `artist:${artistId}`;
  const target = `recording:${candidate.id}`;
  const version = "musicbrainz-relations-pagerank-v1";
  const seedNodes = Object.fromEntries(seeds.map((seed) => [seed.id, `recording:${seed.id}`]));
  const outgoing = { id: `artist_recording:${artist}:${target}`, source: artist, target,
    type: "artist_recording", weight: 1, provenance: "derived_reverse" } as const;
  const credits = seeds.map((seed) => ({
    id: `credited_artist:${seedNodes[seed.id]}:${artist}`, source: seedNodes[seed.id], target: artist,
    type: "credited_artist", weight: 1, provenance: "observed" as const,
  }));
  const relationGraph: RelationGraph = {
    version,
    nodes: [
      ...[...seeds, candidate].map((song) => ({
        id: `recording:${song.id}`, type: "recording" as const, mbid: song.id, label: song.title,
      })),
      { id: artist, type: "artist", mbid: artistId, label: candidate.artist },
    ],
    edges: [...credits, outgoing],
    seedNodes,
    truncated: true,
    limits: { max_depth: 3, max_nodes: 300, max_edges: 800, neighbor_limit: 100,
      weights: { credited_artist: 1, artist_recording: 1, collaboration: 0.7,
        collaboration_reverse: 0.7, member_of_band: 0.7, member_of_band_reverse: 0.7 },
      alpha: 0.85, max_iter: 100, tol: 1e-6, deadline_seconds: 35 },
  };
  return {
    strategy: "graph_pagerank",
    modelVersion: version,
    datasetVersion: `subgraph-sha256:${"a".repeat(64)}`,
    ...(persistence ? { requestId: persistence.requestId } : {}),
    seedTags: [],
    recommendations: [{
      song: candidate, score: 0.15, artistId, seedIds: seeds.map((seed) => seed.id), sharedTags: [], signals: [],
      ...(persistence ? { resultId: persistence.resultId } : {}),
      reasons: seeds.map((seed, index) => ({ seedId: seed.id, sharedTags: [], signals: [],
        connectionIds: [credits[index].id, outgoing.id] })),
    }],
    seedResults: seeds.map((seed) => ({
      seedId: seed.id, title: seed.title, artist: seed.artist, status: "recommended" as const,
      message: "Conexiones observadas en MusicBrainz.", searchLimited: true, recommendationIds: [candidate.id],
    })),
    graph: { nodes: [], edges: [] },
    relationGraph,
  } satisfies ExplorationResponse;
}
