import type { DiscoveryMode } from "./users/profile-settings";

export type Song = {
  id: string;
  title: string;
  artist: string;
  release: string | null;
  duration: number | null;
  comment: string | null;
  releaseMbid?: string | null;
  releaseGroupMbid?: string | null;
  coverUrl?: string | null;
};

export type Recommendation = {
  resultId?: string;
  song: Song;
  score: number;
  sharedTags: string[];
  /** Otras señales: canción o artista similar en Last.fm, o colaboraciones. */
  signals: ("songs" | "versions" | "listeners" | "collab" | "graph" | "listens")[];
  artistId: string;
  seedIds: string[];
  reasons: RecommendationReason[];
  signalScores?: Record<BlendSignal, { rawScore: number | null; normalizedScore: number | null; contribution: number }>;
};

export type BlendSignal = "tags" | "graph" | "listens";
export type RecommendationBlend = {
  policy: "request_available_max_v1";
  weights: Record<BlendSignal, number>;
  effectiveWeights: Record<BlendSignal, number>;
  signals: Record<BlendSignal, { status: "available" | "empty" | "unavailable" | "disabled"; modelVersion: string | null; datasetVersion: string | null }>;
  diversification: "artist_rounds_v1";
};

export type RecommendationReason = {
  seedId: string;
  score?: number;
  sharedTags: string[];
  signals: Recommendation["signals"];
  connectionIds?: string[];
  tagSource?: { type: "recording" | "artist" | "album"; id: string; name: string };
};

export type RelationGraph = {
  version: string;
  nodes: { id: string; type: "recording" | "artist"; mbid: string; label: string }[];
  edges: { id: string; source: string; target: string; type: string; weight: number; provenance: "observed" | "derived_reverse" }[];
  seedNodes: Record<string, string>;
  truncated: boolean;
  limits: { max_depth: number; max_nodes: number; max_edges: number; neighbor_limit: number; weights: Record<string, number>; alpha: number; max_iter: number; tol: number; deadline_seconds: number };
};

export type ExcludedVersion = { artistId: string; title: string };

export type RecommendationOptions = {
  strategy?: "tfidf_cosine" | "graph_pagerank" | "weighted_hybrid";
  discoveryMode?: DiscoveryMode;
  allowExplicit?: boolean;
  preferredTags?: string[];
  limit?: number;
  excludeRecordings?: string[];
  rejectedRecordingIds?: string[];
  excludeVersions?: ExcludedVersion[];
};

export type SeedResult = {
  artistId?: string | null;
  searchLimited?: boolean;
  seedId: string;
  title: string;
  artist: string;
  status: "recommended" | "no_candidates" | "no_tracks" | "no_vector" | "limit" | "search_limit" | "unavailable" | "not_found";
  message: string;
  recommendationIds: string[];
};

export type GraphNode = {
  id: string;
  type: "seed" | "tag" | "signal" | "artist" | "song" | "status";
  label: string;
  detail?: string;
  score?: number;
  degree?: number; // conexiones del nodo (NetworkX)
};

export type RecommendationGraph = {
  nodes: GraphNode[];
  edges: { from: string; to: string }[];
};

export type RecommendationResponse = {
  requestId?: string;
  strategy?: "hybrid" | "tfidf_cosine" | "graph_pagerank" | "weighted_hybrid";
  modelVersion?: string;
  datasetVersion?: string;
  blend?: RecommendationBlend;
  relationGraph?: RelationGraph;
  seedTags: string[];
  recommendations: Recommendation[];
  seedResults: SeedResult[];
  graph: RecommendationGraph;
};
