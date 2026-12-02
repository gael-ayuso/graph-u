import { randomUUID } from "node:crypto";
import { PrismaPg } from "@prisma/adapter-pg";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { PrismaClient } from "@/lib/generated/prisma/client";
import { POST as generate } from "@/app/api/recommendations/route";
import { PUT as setFeedback } from "@/app/api/me/recommendations/[requestId]/feedback/route";
import { buildPageRankResponse } from "@/tests/fixtures/graph-pagerank";
import { makeSong } from "@/tests/fixtures/recommendation-exploration";

const auth = vi.hoisted(() => ({ current: vi.fn() }));
let db: PrismaClient;
vi.mock("@/lib/users/current-user", () => ({ getCurrentUserProfile: auth.current }));
vi.mock("@/lib/db", () => ({ getDb: () => db }));

// TEST_DATABASE_URL must point to a disposable PostgreSQL
// instance with Prisma migrations applied (`DATABASE_URL=$TEST_DATABASE_URL npx prisma migrate deploy`).
// Command: `TEST_DATABASE_URL="postgresql://..." npx vitest run tests/t07-graph-pagerank-lifecycle.integration.test.ts`
// Never falls back to DATABASE_URL; cleanup removes only fixture users (cascading owned rows)
// and any unreferenced graph_pagerank RecommendationModel rows created during this suite.
const testUrl = process.env.TEST_DATABASE_URL;
const MODEL_NAME = "graph_pagerank";
const MODEL_VERSION = "musicbrainz-relations-pagerank-v1";
const TRACKED_VERSIONS = ["unresolved", MODEL_VERSION];

const users = [randomUUID(), randomUUID()];
const seed = randomUUID();
const firstRecording = randomUUID();
const secondRecording = randomUUID();
const firstArtist = randomUUID();
const secondArtist = randomUUID();

const seedSong = makeSong(1, { id: seed });
const firstCandidate = makeSong(2, { id: firstRecording });
const secondCandidate = makeSong(3, { id: secondRecording });
const firstEngineResponse = buildPageRankResponse([seedSong], firstCandidate, firstArtist);
const secondEngineResponse = buildPageRankResponse([seedSong], secondCandidate, secondArtist);

const jsonRequest = (url: string, method: "POST" | "PUT", payload: unknown) =>
  new Request(url, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });

const recommendationRequest = (payload: unknown) =>
  jsonRequest("http://localhost/api/recommendations", "POST", payload);

const feedbackRequest = (requestId: string, resultId: string, value: "LIKE" | "DISLIKE" | null) =>
  setFeedback(
    jsonRequest(`http://localhost/api/me/recommendations/${requestId}/feedback`, "PUT", { resultId, value }),
    { params: Promise.resolve({ requestId }) },
  );

const body = (key: string) => ({
  seeds: [seed],
  strategy: "graph_pagerank" as const,
  idempotencyKey: key,
});

describe.skipIf(!testUrl)("T07 graph_pagerank lifecycle against isolated PostgreSQL", () => {
  let preExistingVersions = new Set<string>();

  beforeAll(async () => {
    db = new PrismaClient({ adapter: new PrismaPg({ connectionString: testUrl! }) });
    const existingModels = await db.recommendationModel.findMany({
      where: { name: MODEL_NAME, version: { in: TRACKED_VERSIONS } },
      select: { version: true },
    });
    preExistingVersions = new Set(existingModels.map((item) => item.version));
    await db.user.createMany({
      data: users.map((id) => ({
        id,
        clerkId: `t07-${id}`,
        clerkUpdatedAt: new Date(),
        updatedAt: new Date(),
      })),
    });
  });

  beforeEach(async () => {
    auth.current.mockReset().mockResolvedValue({ id: users[0] });
    vi.restoreAllMocks();
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => Response.json(firstEngineResponse));
    await db.userRecordingFeedback.deleteMany({ where: { userId: { in: users } } });
  });

  afterAll(async () => {
    if (db) {
      await db.user.deleteMany({ where: { id: { in: users } } });
      const createdVersions = TRACKED_VERSIONS.filter((version) => !preExistingVersions.has(version));
      if (createdVersions.length > 0) {
        await db.recommendationModel.deleteMany({
          where: {
            name: MODEL_NAME,
            version: { in: createdVersions },
            requests: { none: {} },
          },
        });
      }
      await db.$disconnect();
    }
    vi.restoreAllMocks();
  });

  it("persists PageRank model version and directed relation evidence and replays idempotently", async () => {
    const key = randomUUID();
    const first = await generate(recommendationRequest(body(key)));
    expect(first.status).toBe(200);
    const original = await first.json();
    expect(original).toMatchObject({
      strategy: "graph_pagerank",
      modelVersion: MODEL_VERSION,
      datasetVersion: firstEngineResponse.datasetVersion,
      relationGraph: firstEngineResponse.relationGraph,
    });

    const replay = await generate(recommendationRequest(body(key)));
    expect(replay.status).toBe(200);
    expect(await replay.json()).toEqual(original);

    const strategyConflict = await generate(recommendationRequest({ ...body(key), strategy: "tfidf_cosine" }));
    expect(strategyConflict.status).toBe(409);
    expect(await strategyConflict.json()).toMatchObject({ code: "IDEMPOTENCY_CONFLICT" });
    expect(fetch).toHaveBeenCalledTimes(1);

    const rows = await db.recommendationRequest.findMany({
      where: { userId: users[0], idempotencyKey: key },
      include: { model: true, seeds: true, results: true, events: true },
    });
    expect(rows).toHaveLength(1);
    const [stored] = rows;
    expect(stored.status).toBe("COMPLETED");
    expect(stored.model).toMatchObject({ name: MODEL_NAME, version: MODEL_VERSION });
    expect(stored.parameters).toMatchObject({
      fingerprint: expect.stringMatching(/^[a-f0-9]{64}$/),
      response: { datasetVersion: firstEngineResponse.datasetVersion, strategy: MODEL_NAME },
    });
    expect(stored.seeds.map((item) => item.recordingId)).toEqual([seed]);
    expect(stored.results).toHaveLength(1);
    expect(stored.results[0].recordingId).toBe(firstRecording);
    expect(stored.results[0].score).toBe(0.15);
    expect(original.recommendations[0].resultId).toBe(stored.results[0].id);

    const explanation = stored.results[0].explanation as Record<string, unknown>;
    expect(explanation.reasons).toEqual(firstEngineResponse.recommendations[0].reasons);
    expect((explanation.reasons as Record<string, unknown>[])[0]).not.toHaveProperty("score");
    expect(explanation.relationEvidence).toEqual({
      version: MODEL_VERSION,
      datasetVersion: firstEngineResponse.datasetVersion,
      truncated: firstEngineResponse.relationGraph.truncated,
      nodes: firstEngineResponse.relationGraph.nodes,
      edges: firstEngineResponse.relationGraph.edges,
    });
    expect(stored.events.filter((event) => event.type === "GENERATED")).toHaveLength(1);
  });

  it.each([
    ["no_candidates", false, "INSUFFICIENT_DATA"],
    ["search_limit", true, "COMPLETED"],
  ] as const)("persists and replays an empty %s diagnosis (searchLimited=%s)", async (status, searchLimited, expectedStatus) => {
    const key = randomUUID();
    const empty = {
      ...firstEngineResponse,
      recommendations: [],
      seedResults: [{ ...firstEngineResponse.seedResults[0], status, searchLimited, recommendationIds: [] }],
    };
    vi.mocked(fetch).mockResolvedValueOnce(Response.json(empty));
    const response = await generate(recommendationRequest(body(key)));
    expect(response.status).toBe(200);
    const result = await response.json();
    expect(result.seedResults[0]).toMatchObject({ status, searchLimited });
    const row = await db.recommendationRequest.findFirstOrThrow({
      where: { userId: users[0], idempotencyKey: key }, include: { model: true, seeds: true, results: true },
    });
    expect(row.status).toBe(expectedStatus);
    expect(row.model).toMatchObject({ name: MODEL_NAME, version: MODEL_VERSION });
    expect(row.seeds).toHaveLength(1);
    expect(row.results).toHaveLength(0);
    const replay = await generate(recommendationRequest(body(key)));
    expect(await replay.json()).toEqual(result);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["recording", { excludeRecordings: [firstRecording] }],
    ["artist", { excludeArtists: [firstArtist] }],
    ["version", { excludeVersions: [{ artistId: firstArtist, title: firstCandidate.title }] }],
  ])("rejects an engine response containing an excluded %s", async (_label, exclusions) => {
    const key = randomUUID();
    const response = await generate(recommendationRequest({ ...body(key), ...exclusions }));
    expect(response.status).toBe(503);
    expect(await response.json()).toMatchObject({ code: "INVALID_RECOMMENDATION_RESPONSE" });
    const row = await db.recommendationRequest.findFirstOrThrow({
      where: { userId: users[0], idempotencyKey: key }, include: { seeds: true, results: true, events: true },
    });
    expect(row.status).toBe("FAILED");
    expect(row.seeds).toHaveLength(0);
    expect(row.results).toHaveLength(0);
    expect(row.events).toHaveLength(0);
  });

  it("keeps feedback private to its owner and removes the rejection on undo", async () => {
    const initial = await generate(recommendationRequest(body(randomUUID())));
    expect(initial.status).toBe(200);
    const data = await initial.json();
    const requestId = data.requestId as string;
    const resultId = data.recommendations[0].resultId as string;
    expect((await feedbackRequest(requestId, resultId, "DISLIKE")).status).toBe(200);

    auth.current.mockResolvedValue({ id: users[1] });
    expect((await feedbackRequest(requestId, resultId, null)).status).toBe(404);
    const other = await generate(recommendationRequest(body(randomUUID())));
    expect(other.status).toBe(200);
    const otherPayload = JSON.parse(String(vi.mocked(fetch).mock.calls[1][1]?.body));
    expect(otherPayload.rejectedRecordingIds ?? []).not.toContain(firstRecording);

    auth.current.mockResolvedValue({ id: users[0] });
    expect((await feedbackRequest(requestId, resultId, null)).status).toBe(200);
    expect(await db.userFeedback.findUnique({ where: { userId_resultId: { userId: users[0], resultId } } })).toBeNull();
    expect(await db.userRecordingFeedback.findUnique({ where: { userId_recordingId: { userId: users[0], recordingId: firstRecording } } })).toMatchObject({ value: null });
    const afterUndo = await generate(recommendationRequest(body(randomUUID())));
    expect(afterUndo.status).toBe(200);
    const undoPayload = JSON.parse(String(vi.mocked(fetch).mock.calls[2][1]?.body));
    expect(undoPayload.rejectedRecordingIds ?? []).not.toContain(firstRecording);
  });

  it("applies DISLIKE feedback from a PageRank result to the next graph_pagerank batch", async () => {
    const firstKey = randomUUID();
    const initial = await generate(recommendationRequest(body(firstKey)));
    expect(initial.status).toBe(200);
    const initialData = await initial.json();
    const requestId = initialData.requestId as string;
    const resultId = initialData.recommendations[0].resultId as string;

    const vote = await feedbackRequest(requestId, resultId, "DISLIKE");
    expect(vote.status).toBe(200);
    expect(await vote.json()).toEqual({ value: "DISLIKE" });

    expect(
      await db.userRecordingFeedback.findUnique({
        where: { userId_recordingId: { userId: users[0], recordingId: firstRecording } },
      }),
    ).toMatchObject({ value: "DISLIKE" });
    expect(
      await db.userFeedback.findUnique({
        where: { userId_resultId: { userId: users[0], resultId } },
      }),
    ).toMatchObject({ requestId, value: "DISLIKE" });

    vi.mocked(fetch).mockResolvedValueOnce(Response.json(secondEngineResponse));
    const secondKey = randomUUID();
    const nextBatch = await generate(recommendationRequest(body(secondKey)));
    expect(nextBatch.status).toBe(200);
    const nextData = await nextBatch.json();
    expect(nextData.recommendations.map((item: { song: { id: string } }) => item.song.id)).toEqual([secondRecording]);

    const forwardedPayload = JSON.parse(String(vi.mocked(fetch).mock.calls[1][1]?.body));
    expect(forwardedPayload).toMatchObject({
      seeds: [seed],
      strategy: "graph_pagerank",
      rejectedRecordingIds: [firstRecording],
    });

    const persistedNext = await db.recommendationRequest.findFirstOrThrow({
      where: { userId: users[0], idempotencyKey: secondKey },
      include: { model: true, results: true },
    });
    expect(persistedNext.status).toBe("COMPLETED");
    expect(persistedNext.model).toMatchObject({ name: MODEL_NAME, version: MODEL_VERSION });
    expect(persistedNext.results.map((item) => item.recordingId)).toEqual([secondRecording]);
  });

  it("fails without saving results when the engine cannot enforce DISLIKE rejections", async () => {
    const setupResponse = await generate(recommendationRequest(body(randomUUID())));
    expect(setupResponse.status).toBe(200);
    const setupData = await setupResponse.json();
    const vote = await feedbackRequest(
      setupData.requestId as string,
      setupData.recommendations[0].resultId as string,
      "DISLIKE",
    );
    expect(vote.status).toBe(200);

    // Case 1: Backend signals 503 because local catalog is unavailable to verify rejections.
    const unavailableKey = randomUUID();
    vi.mocked(fetch).mockResolvedValueOnce(
      Response.json(
        { detail: "Local catalog required for rejections", code: "GRAPH_LOCAL_CATALOG_REQUIRED" },
        { status: 503 },
      ),
    );
    const unavailable = await generate(recommendationRequest(body(unavailableKey)));
    expect(unavailable.status).toBe(503);
    expect(await unavailable.json()).toMatchObject({ code: "GRAPH_LOCAL_CATALOG_REQUIRED" });

    const failedBackend = await db.recommendationRequest.findFirstOrThrow({
      where: { userId: users[0], idempotencyKey: unavailableKey },
      include: { seeds: true, results: true, events: true },
    });
    expect(failedBackend.status).toBe("FAILED");
    expect(failedBackend.seeds).toHaveLength(0);
    expect(failedBackend.results).toHaveLength(0);
    expect(failedBackend.events).toHaveLength(0);

    // Case 2: Engine returns 200 still including a disliked recording (even with uppercase UUID);
    // route rejects before persistence, then succeeds cleanly on retry once respected.
    const leakedKey = randomUUID();
    const leakedUppercase = {
      ...firstEngineResponse,
      recommendations: firstEngineResponse.recommendations.map((rec) => ({
        ...rec,
        song: { ...rec.song, id: rec.song.id.toUpperCase() },
      })),
    };
    vi.mocked(fetch)
      .mockResolvedValueOnce(Response.json(leakedUppercase))
      .mockResolvedValueOnce(Response.json(secondEngineResponse));

    const leaked = await generate(recommendationRequest(body(leakedKey)));
    expect(leaked.status).toBe(503);

    const failedLeak = await db.recommendationRequest.findFirstOrThrow({
      where: { userId: users[0], idempotencyKey: leakedKey },
      include: { seeds: true, results: true, events: true },
    });
    expect(failedLeak.status).toBe("FAILED");
    expect(failedLeak.seeds).toHaveLength(0);
    expect(failedLeak.results).toHaveLength(0);
    expect(failedLeak.events).toHaveLength(0);

    const retry = await generate(recommendationRequest(body(leakedKey)));
    expect(retry.status).toBe(200);
    const retryData = await retry.json();
    expect(retryData.requestId).toBe(failedLeak.id);
    expect(retryData.recommendations.map((item: { song: { id: string } }) => item.song.id)).toEqual([secondRecording]);

    const recovered = await db.recommendationRequest.findUniqueOrThrow({
      where: { id: failedLeak.id },
      include: { results: true },
    });
    expect(recovered.status).toBe("COMPLETED");
    expect(recovered.results.map((item) => item.recordingId)).toEqual([secondRecording]);
  });
});
