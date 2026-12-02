import "server-only";

import { createHash, randomUUID } from "node:crypto";
import { getDb } from "@/lib/db";
import { lockActiveUser } from "@/lib/users/active-user-lock";
import type { Prisma } from "@/lib/generated/prisma/client";
import type { RecommendationResponse } from "@/lib/musicbrainz-types";

const LEASE_MS = 10 * 60 * 1000;
const json = (value: unknown) => JSON.parse(JSON.stringify(value)) as Prisma.InputJsonValue;
type Metadata = { fingerprint: string; attempt: string; startedAt: number; requestPayload?: unknown; response?: RecommendationResponse };

export class RecommendationRequestError extends Error {
  constructor(message: string, readonly status: number, readonly code: string) { super(message); }
}

/** Reserve work under the same user lock used by account deletion. Never hold it across network calls. */
export async function reserveRecommendation(userId: string, key: string | null, payload: unknown) {
  const db = getDb();
  const fingerprint = createHash("sha256").update(JSON.stringify(payload)).digest("hex");
  const attempt = randomUUID();
  const selected = (payload as { strategy?: unknown })?.strategy;
  const requestedStrategy = selected === "tfidf_cosine" || selected === "graph_pagerank" || selected === "weighted_hybrid" ? selected : "hybrid-tags-lastfm";
  const initialVersion = requestedStrategy !== "hybrid-tags-lastfm" ? "unresolved" : "1";
  return db.$transaction(async (tx) => {
    if (!await lockActiveUser(tx, userId)) throw new RecommendationRequestError("Cuenta no disponible.", 401, "USER_UNAVAILABLE");
    const existing = key ? await tx.recommendationRequest.findUnique({ where: { userId_idempotencyKey: { userId, idempotencyKey: key } } }) : null;
    if (existing) {
      const metadata = existing.parameters as unknown as Metadata;
      if (metadata.fingerprint !== fingerprint) throw new RecommendationRequestError("La clave ya se usó con otra solicitud.", 409, "IDEMPOTENCY_CONFLICT");
      if ((existing.status === "COMPLETED" || existing.status === "INSUFFICIENT_DATA") && metadata.response) {
        return { replay: metadata.response, id: existing.id, attempt: "" };
      }
      if (existing.status === "PENDING" && Date.now() - metadata.startedAt < LEASE_MS) {
        throw new RecommendationRequestError("La solicitud sigue en curso. Inténtalo de nuevo.", 409, "REQUEST_PENDING");
      }
      await tx.recommendationRequest.update({ where: { id: existing.id }, data: { status: "PENDING", completedAt: null, parameters: json({ fingerprint, attempt, startedAt: Date.now(), requestPayload: payload }) } });
      return { id: existing.id, attempt, replay: null };
    }
    const model = await tx.recommendationModel.upsert({
      where: { name_version: { name: requestedStrategy, version: initialVersion } },
      create: { name: requestedStrategy, version: initialVersion, active: requestedStrategy === "hybrid-tags-lastfm" }, update: {},
    });
    const row = await tx.recommendationRequest.create({ data: {
      userId, modelId: model.id, status: "PENDING", idempotencyKey: key,
      parameters: json({ fingerprint, attempt, startedAt: Date.now(), requestPayload: payload }),
    } });
    return { id: row.id, attempt, replay: null };
  });
}

export async function completeRecommendation(userId: string, id: string, attempt: string, seeds: string[], parameters: unknown, data: RecommendationResponse) {
  const db = getDb();
  return db.$transaction(async (tx) => {
    if (!await lockActiveUser(tx, userId)) throw new RecommendationRequestError("Cuenta no disponible.", 401, "USER_UNAVAILABLE");
    const row = await tx.recommendationRequest.findFirst({ where: { id, userId } });
    const metadata = row?.parameters as unknown as Metadata | undefined;
    if (!row || row.status !== "PENDING" || metadata?.attempt !== attempt) throw new RecommendationRequestError("La solicitud ya no está activa.", 409, "REQUEST_SUPERSEDED");
    const extra = data as RecommendationResponse & { strategy?: string; modelVersion?: string };
    const name = extra.modelVersion === "weighted-hybrid-v1" ? "weighted_hybrid" : extra.strategy === "tfidf_cosine" || extra.strategy === "graph_pagerank" ? extra.strategy : "hybrid-tags-lastfm";
    const version = name !== "hybrid-tags-lastfm" ? extra.modelVersion : "1";
    if (!version || version.length > 50) throw new Error("Invalid recommendation model version");
    const model = !seeds.length ? { id: row.modelId } : await tx.recommendationModel.upsert({ where: { name_version: { name, version } }, create: { name, version }, update: {} });
    await tx.recommendationSeed.createMany({ data: [...new Set(seeds)].map((recordingId, position) => ({ requestId: id, recordingId, position })) });
    const results = await Promise.all(data.recommendations.map((rec, index) => {
      const graph = data.relationGraph;
      const used = new Set(rec.reasons.flatMap((reason) => reason.connectionIds ?? []));
      const edges = graph?.edges.filter((edge) => used.has(edge.id)) ?? [];
      const nodeIds = new Set(edges.flatMap((edge) => [edge.source, edge.target]));
      const evidence = graph ? { version: graph.version, datasetVersion: data.datasetVersion, truncated: graph.truncated,
        nodes: graph.nodes.filter((node) => nodeIds.has(node.id)), edges } : undefined;
      return tx.recommendationResult.create({ data: {
        requestId: id, recordingId: rec.song.id, rank: index + 1, score: rec.score,
        explanation: json(evidence ? { ...rec, relationEvidence: evidence } : rec),
      }, select: { id: true, recordingId: true } });
    }));
    const response = { ...data, requestId: id, recommendations: data.recommendations.map((rec, index) => ({
      ...rec, resultId: results[index].id,
    })) };
    await tx.recommendationEvent.create({ data: { userId, requestId: id, type: "GENERATED", metadata: { count: results.length } } });
    const insufficient = !seeds.length || (!results.length && data.seedResults.length > 0 &&
      data.seedResults.every(({ status }) => status === "no_vector" ||
        ((extra.strategy === "graph_pagerank" || extra.strategy === "weighted_hybrid") && (status === "no_candidates" || status === "not_found"))));
    await tx.recommendationRequest.update({ where: { id }, data: {
      modelId: model.id, status: insufficient ? "INSUFFICIENT_DATA" : "COMPLETED", completedAt: new Date(),
      parameters: json({ ...metadata, requestParameters: parameters, response }),
    } });
    return response;
  });
}

export async function failRecommendation(userId: string, id: string, attempt: string) {
  await getDb().$transaction(async (tx) => {
    if (!await lockActiveUser(tx, userId)) return;
    const row = await tx.recommendationRequest.findFirst({ where: { id, userId } });
    if (row?.status === "PENDING" && (row.parameters as unknown as Metadata).attempt === attempt) {
      await tx.recommendationRequest.update({ where: { id }, data: { status: "FAILED", completedAt: new Date() } });
    }
  });
}
