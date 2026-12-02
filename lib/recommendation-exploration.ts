import type { ExcludedVersion, RecommendationResponse, Song } from "./musicbrainz-types";
import { canonicalId, canonicalSong, validateExplorationResponse } from "./recommendation-exploration-validation";

export const EXPLORATION_CAP = 200;
export const SELECTION_CAP = 10;
const SESSION_STORAGE_PREFIX = "graphu.exploration.v1:";
export type ExplorationSong = { song: Song; artistId: string | null; batchId: string | null };
export type SeedSource = { type: "favoriteRecording" | "like" } | { type: "favoriteArtist"; artistId: string };
export type ResolvedSeed = { recordingId: string; song: Song; sources: SeedSource[] };
export type ExplorationResponse = RecommendationResponse & { resolvedSeeds?: ResolvedSeed[]; diagnostics?: { catalogFailures: string[]; artistsWithoutEligibleRecording: string[]; artistsSearchLimited?: string[] } };
export type RecommendationStrategy = "hybrid" | "tfidf_cosine" | "graph_pagerank" | "weighted_hybrid";
export type ExplorationRequest = { kind: "start" | "expand" | "alternatives"; source?: "favorites"; strategy?: RecommendationStrategy; idempotencyKey?: string; seeds: Song[]; excludeArtists: string[]; excludeRecordings: string[]; excludeVersions: ExcludedVersion[]; limit: number };
export type ExplorationBatch = { id: string; inputs: Song[]; originBatchIds: string[]; newSongIds: string[]; response: ExplorationResponse; requestId?: string };
export type ExplorationAttempt = { request: ExplorationRequest; response?: ExplorationResponse; error?: string };
export type ExplorationState = { id: string | null; revision: number; strategy: RecommendationStrategy; originals: Song[]; songsById: Record<string, ExplorationSong>; batches: ExplorationBatch[]; selectedIds: string[]; focusedBatchId: string | null; pending: ExplorationRequest | null; lastAttempt: ExplorationAttempt | null };
export const initialExplorationState = (): ExplorationState => ({ id: null, revision: 0, strategy: "hybrid", originals: [], songsById: {}, batches: [], selectedIds: [], focusedBatchId: null, pending: null, lastAttempt: null });
export type ExplorationAction =
  | { type: "begin"; request: ExplorationRequest }
  | { type: "complete"; request: ExplorationRequest; response: ExplorationResponse; id: string; batchId: string }
  | { type: "failure"; request: ExplorationRequest; error: string; id: string }
  | { type: "select"; id: string; selected: boolean }
  | { type: "focus"; id: string | null }
  | { type: "cancel" } | { type: "reset" };

type PersistedExploration = Pick<ExplorationState, "id" | "strategy" | "originals" | "songsById" | "batches" | "selectedIds" | "focusedBatchId">;

function getSessionStorage(): Storage | null {
  if (typeof window === "undefined") return null;
  try {
    return window.sessionStorage ?? null;
  } catch {
    return null;
  }
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

function isValidSongRecord(value: unknown): value is Song {
  if (!isPlainObject(value)) return false;
  return typeof value.id === "string"
    && value.id.length > 0
    && typeof value.title === "string"
    && value.title.trim().length > 0
    && typeof value.artist === "string"
    && value.artist.trim().length > 0
    && (value.release === null || typeof value.release === "string")
    && (value.comment === null || typeof value.comment === "string")
    && (value.duration === null || (typeof value.duration === "number" && Number.isFinite(value.duration)));
}

function maxSerialFrom(id: string, batches: ExplorationBatch[]): number {
  let max = 0;
  const check = (value: string) => {
    const match = /-(\d+)$/.exec(value);
    if (match) max = Math.max(max, Number(match[1]));
  };
  check(id);
  for (const batch of batches) check(batch.id);
  return max;
}

function readPersistedExploration(scope: string): { state: ExplorationState; serial: number } | null {
  if (scope === "loading") return null;
  const storage = getSessionStorage();
  if (!storage) return null;
  const key = `${SESSION_STORAGE_PREFIX}${scope}`;
  try {
    const raw = storage.getItem(key);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (!isPlainObject(parsed)) {
      storage.removeItem(key);
      return null;
    }
    const { id, originals, songsById, batches, selectedIds, focusedBatchId } = parsed;
    if (
      typeof id !== "string"
      || !id
      || !Array.isArray(originals)
      || !originals.length
      || !originals.every(isValidSongRecord)
      || !isPlainObject(songsById)
      || !Array.isArray(batches)
      || !batches.length
      || !Array.isArray(selectedIds)
      || !(focusedBatchId === null || typeof focusedBatchId === "string")
    ) {
      storage.removeItem(key);
      return null;
    }
    const knownSongs = new Set<string>();
    const validatedEntries: Record<string, ExplorationSong> = {};
    for (const [songId, entry] of Object.entries(songsById)) {
      if (!isPlainObject(entry) || !isValidSongRecord(entry.song) || entry.song.id !== songId) {
        storage.removeItem(key);
        return null;
      }
      if (!(entry.artistId === null || typeof entry.artistId === "string") || !(entry.batchId === null || typeof entry.batchId === "string")) {
        storage.removeItem(key);
        return null;
      }
      validatedEntries[songId] = {
        song: entry.song,
        artistId: entry.artistId,
        batchId: entry.batchId,
      };
    }
    for (const original of originals) {
      if (knownSongs.has(original.id) || !validatedEntries[original.id]) {
        storage.removeItem(key);
        return null;
      }
      knownSongs.add(original.id);
    }
    const batchIds = new Set<string>();
    const validatedBatches: ExplorationBatch[] = [];
    for (const batch of batches) {
      if (
        !isPlainObject(batch)
        || typeof batch.id !== "string"
        || !batch.id
        || batchIds.has(batch.id)
        || !Array.isArray(batch.inputs)
        || !batch.inputs.length
        || !batch.inputs.every((input) => isValidSongRecord(input) && knownSongs.has(input.id))
        || !Array.isArray(batch.originBatchIds)
        || !Array.isArray(batch.newSongIds)
        || !isPlainObject(batch.response)
        || !Array.isArray(batch.response.recommendations)
        || !batch.response.recommendations.length
      ) {
        storage.removeItem(key);
        return null;
      }
      batchIds.add(batch.id);
      const recs = batch.response.recommendations;
      if (batch.newSongIds.length !== recs.length) {
        storage.removeItem(key);
        return null;
      }
      if (batch.response.modelVersion === "weighted-hybrid-v1" || batch.response.strategy === "weighted_hybrid") {
        validateExplorationResponse(batch.response, { kind: "start", strategy: "weighted_hybrid", seeds: batch.inputs as Song[], excludeArtists: [], excludeRecordings: [], excludeVersions: [], limit: 30 });
      }
      for (const rec of recs) {
        if (
          !isPlainObject(rec)
          || !isValidSongRecord(rec.song)
          || knownSongs.has(rec.song.id)
          || !Array.isArray(rec.reasons)
          || !rec.reasons.length
          || !validatedEntries[rec.song.id]
        ) {
          storage.removeItem(key);
          return null;
        }
        knownSongs.add(rec.song.id);
      }
      validatedBatches.push(batch as ExplorationBatch);
    }
    const cleanSelected = selectedIds
      .filter((selectedId): selectedId is string => typeof selectedId === "string" && !!validatedEntries[selectedId]?.batchId)
      .slice(0, SELECTION_CAP);
    const cleanFocused = typeof focusedBatchId === "string" && batchIds.has(focusedBatchId) ? focusedBatchId : null;
    const frozenOriginals = originals.map((song) => Object.freeze({ ...song }));
    Object.freeze(frozenOriginals);
    return {
      state: {
        ...initialExplorationState(),
        id,
        strategy: parsed.strategy === "tfidf_cosine" || parsed.strategy === "graph_pagerank" || parsed.strategy === "weighted_hybrid" ? parsed.strategy : "hybrid",
        originals: frozenOriginals,
        songsById: validatedEntries,
        batches: validatedBatches,
        selectedIds: [...new Set(cleanSelected)],
        focusedBatchId: cleanFocused,
      },
      serial: maxSerialFrom(id, validatedBatches),
    };
  } catch {
    try {
      storage.removeItem(key);
    } catch {
      /* Ignore storage cleanup failures. */
    }
    return null;
  }
}

function writePersistedExploration(scope: string, state: ExplorationState) {
  if (scope === "loading") return;
  const storage = getSessionStorage();
  if (!storage) return;
  const key = `${SESSION_STORAGE_PREFIX}${scope}`;
  try {
    if (!state.id || !state.batches.length) {
      storage.removeItem(key);
      return;
    }
    const payload: PersistedExploration = {
      id: state.id,
      strategy: state.strategy,
      originals: state.originals,
      songsById: state.songsById,
      batches: state.batches,
      selectedIds: state.selectedIds,
      focusedBatchId: state.focusedBatchId,
    };
    storage.setItem(key, JSON.stringify(payload));
  } catch {
    /* Ignore sessionStorage quota/security failures. */
  }
}

function clearPersistedExploration(scope: string) {
  if (scope === "loading") return;
  const storage = getSessionStorage();
  if (!storage) return;
  try {
    storage.removeItem(`${SESSION_STORAGE_PREFIX}${scope}`);
  } catch {
    /* Ignore storage cleanup failures. */
  }
}

function initialFrom(request: ExplorationRequest, id: string, previous: ExplorationState): ExplorationState {
  const originals = request.seeds.map((s) => Object.freeze({ ...s }));
  Object.freeze(originals);
  return { ...initialExplorationState(), revision: previous.revision, strategy: request.strategy ?? "hybrid", id, originals, songsById: Object.fromEntries(originals.map((s) => [s.id, { song: s, artistId: null, batchId: null }])) };
}
export function explorationReducer(state: ExplorationState, action: ExplorationAction): ExplorationState {
  switch (action.type) {
    case "begin": return { ...state, pending: action.request, lastAttempt: null };
    case "cancel": return { ...state, pending: null, revision: state.revision + 1 };
    case "reset": return { ...initialExplorationState(), revision: state.revision + 1 };
    case "focus": return action.id === null || state.batches.some((b) => b.id === action.id) ? { ...state, focusedBatchId: action.id } : state;
    case "select": {
      if (state.pending || !state.songsById[action.id]?.batchId) return state;
      const selected = state.selectedIds.includes(action.id);
      if (selected === action.selected || (action.selected && state.selectedIds.length >= SELECTION_CAP)) return state;
      return { ...state, selectedIds: action.selected ? [...state.selectedIds, action.id] : state.selectedIds.filter((id) => id !== action.id) };
    }
    case "failure": {
      const base = state;
      return { ...base, pending: null, lastAttempt: { request: action.request, error: action.error } };
    }
    case "complete": {
      let base = action.request.kind === "start" && action.request.seeds.length && action.response.recommendations.length > 0 ? initialFrom(action.request, action.id, state) : state;
      const lastAttempt = { request: action.request, response: action.response };
      const songsById = { ...base.songsById };
      if (action.request.kind !== "start" || action.response.recommendations.length > 0) for (const result of action.response.seedResults) if (songsById[result.seedId] && result.artistId) songsById[result.seedId] = { ...songsById[result.seedId], artistId: result.artistId };
      if (!action.response.recommendations.length) return { ...base, songsById, pending: null, lastAttempt };
      for (const rec of action.response.recommendations) songsById[rec.song.id] = { song: rec.song, artistId: rec.artistId, batchId: action.batchId };
      const originBatchIds = [...new Set(action.request.seeds.map((s) => base.songsById[s.id]?.batchId).filter((id): id is string => !!id))];
      const batch: ExplorationBatch = { id: action.batchId, inputs: action.request.seeds, originBatchIds, newSongIds: action.response.recommendations.map((rec) => rec.song.id), response: action.response, requestId: action.response.requestId };
      base = { ...base, songsById, batches: [...base.batches, batch], focusedBatchId: null, selectedIds: [], pending: null, lastAttempt };
      return base;
    }
  }
}

export function remainingCapacity(state: ExplorationState) { return Math.max(0, EXPLORATION_CAP - Object.keys(state.songsById).length); }
export function selectedSongs(state: ExplorationState): ExplorationSong[] { return state.selectedIds.map((id) => state.songsById[id]).filter(Boolean); }
export type ExplorationTransport = (request: ExplorationRequest, signal: AbortSignal) => Promise<unknown>;
export async function fetchExploration(request: ExplorationRequest, signal: AbortSignal): Promise<unknown> {
  const response = await fetch("/api/recommendations", { method: "POST", headers: { "Content-Type": "application/json" }, signal, body: JSON.stringify({ ...(request.source === "favorites" ? { source: "favorites" } : { seeds: request.seeds.map((s) => s.id) }), ...(request.strategy ? { strategy: request.strategy } : {}), ...(request.idempotencyKey ? { idempotencyKey: request.idempotencyKey } : {}), excludeArtists: request.excludeArtists, excludeRecordings: request.excludeRecordings, excludeVersions: request.excludeVersions, maxResults: request.limit }) });
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    if (body?.code === "TFIDF_LOCAL_CATALOG_REQUIRED" || body?.code === "RECOMMENDATION_LOCAL_CATALOG_REQUIRED") throw new Error("Esta consulta necesita el catálogo local para respetar tus rechazos. Inténtalo cuando vuelva a estar disponible.");
    throw new Error(typeof body?.error === "string" && body.error ? body.error : "No se pudieron generar recomendaciones.");
  }
  return body;
}

function freezeRequest(request: ExplorationRequest): ExplorationRequest {
  request.seeds.forEach(Object.freeze);
  request.excludeVersions.forEach(Object.freeze);
  Object.freeze(request.seeds); Object.freeze(request.excludeArtists); Object.freeze(request.excludeRecordings); Object.freeze(request.excludeVersions);
  return Object.freeze(request);
}

/** A per-provider coordinator; no browser or server global state. */
export class ExplorationCoordinator {
  private state = initialExplorationState();
  private listeners = new Set<() => void>();
  private active: { controller: AbortController; revision: number; scope: string } | null = null;
  private serial = 0;
  private mounted = true;
  private hydrated = false;
  constructor(private readonly scope: string, private readonly transport: ExplorationTransport = fetchExploration) {}
  getSnapshot = () => this.state;
  subscribe = (listener: () => void) => { this.listeners.add(listener); return () => { this.listeners.delete(listener); }; };
  private dispatch(action: ExplorationAction) {
    this.state = explorationReducer(this.state, action);
    if (this.mounted && this.scope !== "loading") {
      if (action.type === "reset") {
        clearPersistedExploration(this.scope);
      } else if (action.type === "complete" || action.type === "select" || action.type === "focus") {
        writePersistedExploration(this.scope, this.state);
      }
    }
    this.listeners.forEach((listener) => listener());
  }
  activate = () => {
    this.mounted = true;
    if (
      this.scope !== "loading"
      && !this.hydrated
      && !this.state.id
      && !this.state.pending
      && this.state.batches.length === 0
      && this.state.revision === 0
    ) {
      this.hydrated = true;
      const restored = readPersistedExploration(this.scope);
      if (restored) {
        this.serial = Math.max(this.serial, restored.serial);
        this.state = restored.state;
        this.listeners.forEach((listener) => listener());
      }
    }
  };
  dispose = () => {
    this.mounted = false;
    if (this.active) {
      this.active.controller.abort();
      this.active = null;
      // Clear the pending snapshot silently during unmount; React may reactivate this instance.
      this.state = explorationReducer(this.state, { type: "cancel" });
    }
  };
  cancel = () => { this.active?.controller.abort(); this.active = null; this.dispatch({ type: "cancel" }); };
  reset = () => { this.active?.controller.abort(); this.active = null; this.dispatch({ type: "reset" }); };
  select = (id: string, selected: boolean) => { try { this.dispatch({ type: "select", id: canonicalId(id), selected }); } catch { /* Invalid selection is ignored. */ } };
  focus = (id: string | null) => this.dispatch({ type: "focus", id });
  start = (songs: Song[], strategy: RecommendationStrategy = "hybrid") => this.run("start", songs, undefined, undefined, strategy);
  startFavorites = (strategy: RecommendationStrategy = "hybrid") => this.run("start", undefined, "favorites", undefined, strategy);
  expand = () => this.run("expand");
  alternatives = () => this.run("alternatives");
  retry = () => {
    const attempt = this.state.lastAttempt;
    if (!attempt) return Promise.resolve(false);
    const request = attempt.request;
    const selectionChanged = request.kind === "expand" && selectedSongs(this.state).map((entry) => entry.song.id).join(",") !== request.seeds.map((song) => song.id).join(",");
    if (!attempt.error || selectionChanged) return this.run(request.kind, request.kind === "start" && !request.source ? request.seeds : undefined, request.source, undefined, request.strategy);
    return this.run(request.kind, undefined, undefined, request);
  };
  private async run(kind: ExplorationRequest["kind"], songs?: Song[], source?: "favorites", retryRequest?: ExplorationRequest, strategy?: RecommendationStrategy): Promise<boolean> {
    if (!this.mounted || this.scope === "loading" || this.active) return false;
    if ((source === "favorites" || retryRequest?.source === "favorites") && !this.scope.startsWith("user:")) return false;
    let seeds: Song[];
    try { seeds = (retryRequest?.seeds ?? (kind === "start" ? (songs ?? []).slice(0, 10) : kind === "expand" ? selectedSongs(this.state).map((entry) => entry.song) : this.state.originals)).map(canonicalSong); } catch { return false; }
    if ((!seeds.length && source !== "favorites" && retryRequest?.source !== "favorites") || seeds.length > 10 || new Set(seeds.map((s) => s.id)).size !== seeds.length || (kind !== "start" && !this.state.id)) return false;
    const entries = kind === "start" ? seeds.map((s) => ({ song: s, artistId: null, batchId: null })) : Object.values(this.state.songsById);
    const remaining = EXPLORATION_CAP - entries.length;
    if (remaining <= 0) return false;
    // The request limit is a capacity ceiling; the server applies the saved default.
    const chosenStrategy = kind === "start" ? strategy ?? "hybrid" : this.state.strategy;
    const request: ExplorationRequest = retryRequest ?? freezeRequest({ kind, ...(source ? { source } : {}), ...(chosenStrategy !== "hybrid" ? { strategy: chosenStrategy } : {}), ...(this.scope.startsWith("user:") ? { idempotencyKey: crypto.randomUUID() } : {}), seeds: seeds.map((s) => ({ ...s })), excludeArtists: kind === "alternatives" ? [...new Set(entries.filter((entry) => entry.batchId && entry.artistId).map((entry) => entry.artistId!))] : [], excludeRecordings: entries.map((entry) => entry.song.id), excludeVersions: entries.filter((entry) => entry.artistId && entry.song.title.trim()).map((entry) => ({ artistId: entry.artistId!, title: entry.song.title })), limit: Math.min(30, remaining) });
    const current = { controller: new AbortController(), revision: this.state.revision, scope: this.scope };
    this.active = current;
    const id = `exploration-${++this.serial}`;
    this.dispatch({ type: "begin", request });
    const valid = () => this.mounted && this.active === current && !current.controller.signal.aborted && this.state.revision === current.revision && this.scope === current.scope;
    try {
      const data = await this.transport(request, current.controller.signal);
      if (!valid()) return false;
      const response = validateExplorationResponse(data, request);
      if (this.scope.startsWith("user:") && (!response.requestId || response.recommendations.some((rec) => !rec.resultId))) throw new Error("Faltan los identificadores de la tanda para tu cuenta.");
      if (!valid()) return false;
      this.active = null;
      const effectiveRequest = request.source === "favorites" ? { ...request, seeds: response.resolvedSeeds!.map((seed) => seed.song) } : request;
      this.dispatch({ type: "complete", request: effectiveRequest, response, id, batchId: `batch-${++this.serial}` });
      return true;
    } catch (failure) {
      if (!valid()) return false;
      this.active = null;
      this.dispatch({ type: "failure", request, id, error: failure instanceof Error ? failure.message : "No se pudieron generar recomendaciones." });
      return false;
    }
  }
}
