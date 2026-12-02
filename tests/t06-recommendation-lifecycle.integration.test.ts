import { randomUUID } from "node:crypto";
import { PrismaPg } from "@prisma/adapter-pg";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { PrismaClient } from "@/lib/generated/prisma/client";
import { POST as generate } from "@/app/api/recommendations/route";
import { POST as impression } from "@/app/api/me/recommendations/[requestId]/impressions/route";
import { buildExplorationResponse, makeSong } from "@/tests/fixtures/recommendation-exploration";

const auth = vi.hoisted(() => ({ current: vi.fn() }));
let db: PrismaClient;
vi.mock("@/lib/users/current-user", () => ({ getCurrentUserProfile: auth.current }));
vi.mock("@/lib/db", () => ({ getDb: () => db }));

// This URL must point to a disposable PostgreSQL database with migrations applied.
// No fallback to DATABASE_URL: only fixture users and their cascaded rows are removed.
const testUrl = process.env.TEST_DATABASE_URL;
const users = [randomUUID(), randomUUID()];
const seed = randomUUID();
const recording = randomUUID();
const modelVersion = `t06-${randomUUID()}`;
const seedSong = makeSong(1, { id: seed });
const emptyResponse = (status: "no_vector" | "unavailable") => buildExplorationResponse({
  seeds: [seedSong], recommendations: [], seedStatuses: { [seed]: { status } },
});
const engineResponse = buildExplorationResponse({
  seeds: [seedSong], recommendations: [{ song: makeSong(2, { id: recording }), artistId: randomUUID(),
    reasons: [{ seedId: seed, score: 0.8, sharedTags: ["rock"], signals: [] }] }],
});
const jsonRequest = (body: unknown) => new Request("http://localhost/api/recommendations", {
  method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
});
const body = (key: string) => ({ seeds: [seed], idempotencyKey: key });
const context = (requestId: string) => ({ params: Promise.resolve({ requestId }) });
const emitImpression = (requestId: string, resultId: string) => impression(jsonRequest({ resultId }), context(requestId));
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

describe.skipIf(!testUrl)("T06 lifecycle against isolated PostgreSQL", () => {
  beforeAll(async () => {
    db = new PrismaClient({ adapter: new PrismaPg({ connectionString: testUrl! }) });
    await db.user.createMany({ data: users.map((id) => ({ id, clerkId: `t06-${id}`, clerkUpdatedAt: new Date(), updatedAt: new Date() })) });
  });
  beforeEach(() => {
    auth.current.mockReset().mockResolvedValue({ id: users[0] });
    vi.restoreAllMocks();
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => Response.json(engineResponse));
  });
  afterAll(async () => {
    if (db) {
      await db.user.deleteMany({ where: { id: { in: users } } });
      await db.recommendationModel.deleteMany({ where: { name: "tfidf_cosine", version: modelVersion } });
      await db.$disconnect();
    }
    vi.restoreAllMocks();
  });

  it("replays a completed request exactly once and rejects a changed payload", async () => {
    const key = randomUUID();
    const first = await generate(jsonRequest(body(key)));
    expect(first.status).toBe(200);
    const original = await first.json();
    const replay = await generate(jsonRequest(body(key)));
    expect(replay.status).toBe(200);
    expect(await replay.json()).toEqual(original);
    const conflict = await generate(jsonRequest({ ...body(key), seeds: [randomUUID()] }));
    expect(conflict.status).toBe(409);
    expect(await conflict.json()).toMatchObject({ code: "IDEMPOTENCY_CONFLICT" });
    expect(fetch).toHaveBeenCalledTimes(1);
    const rows = await db.recommendationRequest.findMany({ where: { userId: users[0], idempotencyKey: key }, include: { seeds: true, results: true, events: true } });
    expect(rows).toHaveLength(1);
    expect(rows[0].status).toBe("COMPLETED");
    expect(rows[0].seeds).toHaveLength(1);
    expect(rows[0].results).toHaveLength(1);
    expect(rows[0].events.filter((event) => event.type === "GENERATED")).toHaveLength(1);
    expect(original.recommendations[0].resultId).toBe(rows[0].results[0].id);
  });

  it("scopes an idempotency key to its owner", async () => {
    const key = randomUUID();
    const first = await generate(jsonRequest(body(key)));
    expect(first.status).toBe(200);
    auth.current.mockResolvedValue({ id: users[1] });
    const second = await generate(jsonRequest(body(key)));
    expect(second.status).toBe(200);
    expect((await first.json()).requestId).not.toBe((await second.json()).requestId);
    expect(await db.recommendationRequest.count({ where: { userId: { in: users }, idempotencyKey: key } })).toBe(2);
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("attaches the persisted result ID to an uppercase recording UUID and preserves it on replay", async () => {
    const key = randomUUID();
    const uppercase = { ...engineResponse, recommendations: engineResponse.recommendations.map((item) => ({
      ...item, song: { ...item.song, id: item.song.id.toUpperCase() },
    })) };
    vi.mocked(fetch).mockResolvedValueOnce(Response.json(uppercase));
    const first = await generate(jsonRequest(body(key)));
    expect(first.status).toBe(200);
    const result = await first.json();
    const stored = await db.recommendationResult.findFirstOrThrow({ where: { requestId: result.requestId } });
    expect(stored.recordingId).toBe(recording);
    expect(result.recommendations[0].resultId).toBe(stored.id);
    const replay = await generate(jsonRequest(body(key)));
    expect(replay.status).toBe(200);
    expect(await replay.json()).toEqual(result);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("treats an omitted limit and an explicit limit of 10 as different payloads", async () => {
    const key = randomUUID();
    expect((await generate(jsonRequest(body(key)))).status).toBe(200);
    const conflict = await generate(jsonRequest({ ...body(key), limit: 10 }));
    expect(conflict.status).toBe(409);
    expect(await conflict.json()).toMatchObject({ code: "IDEMPOTENCY_CONFLICT" });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(await db.recommendationRequest.count({ where: { userId: users[0], idempotencyKey: key } })).toBe(1);
  });

  it.each([
    { description: "graph", response: { ...engineResponse, graph: { nodes: [], edges: [] } } },
    { description: "seed results", response: { ...engineResponse, seedResults: [] } },
  ])("fails and can retry a 200 engine response with invalid $description", async ({ response }) => {
    const key = randomUUID();
    vi.mocked(fetch).mockResolvedValueOnce(Response.json(response));
    const rejected = await generate(jsonRequest(body(key)));
    expect(rejected.status).toBe(503);
    expect(await rejected.json()).toMatchObject({ code: "INVALID_RECOMMENDATION_RESPONSE" });
    const failed = await db.recommendationRequest.findFirstOrThrow({ where: { userId: users[0], idempotencyKey: key }, include: { seeds: true, results: true, events: true } });
    expect(failed.status).toBe("FAILED");
    expect(failed.seeds).toHaveLength(0);
    expect(failed.results).toHaveLength(0);
    expect(failed.events).toHaveLength(0);
    const retry = await generate(jsonRequest(body(key)));
    expect(retry.status).toBe(200);
    expect((await retry.json()).requestId).toBe(failed.id);
    expect((await db.recommendationRequest.findUniqueOrThrow({ where: { id: failed.id } })).status).toBe("COMPLETED");
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("fails and retries when every seed is unavailable", async () => {
    const key = randomUUID();
    const secondSeed = makeSong(3, { id: randomUUID() });
    const payload = { ...body(key), seeds: [seed, secondSeed.id] };
    const unavailable = buildExplorationResponse({ seeds: [seedSong, secondSeed], recommendations: [],
      seedStatuses: { [seed]: { status: "unavailable" }, [secondSeed.id]: { status: "unavailable" } } });
    const recovered = buildExplorationResponse({ seeds: [seedSong, secondSeed], recommendations: [{
      song: makeSong(2, { id: recording }), artistId: randomUUID(),
      reasons: [{ seedId: seed, score: 0.8, sharedTags: ["rock"], signals: [] }],
    }] });
    vi.mocked(fetch).mockResolvedValueOnce(Response.json(unavailable)).mockResolvedValueOnce(Response.json(recovered));
    const rejected = await generate(jsonRequest(payload));
    expect(rejected.status).toBe(503);
    expect(await rejected.json()).toMatchObject({ code: "SEEDS_UNAVAILABLE" });
    const failed = await db.recommendationRequest.findFirstOrThrow({ where: { userId: users[0], idempotencyKey: key }, include: { results: true } });
    expect(failed.status).toBe("FAILED");
    expect(failed.results).toHaveLength(0);
    const retry = await generate(jsonRequest(payload));
    expect(retry.status).toBe(200);
    expect((await retry.json()).requestId).toBe(failed.id);
    expect((await db.recommendationRequest.findUniqueOrThrow({ where: { id: failed.id } })).status).toBe("COMPLETED");
  });

  it("fails and retries an empty partial response with one unavailable seed", async () => {
    const key = randomUUID();
    const secondSeed = makeSong(3, { id: randomUUID() });
    const payload = { ...body(key), seeds: [seed, secondSeed.id] };
    const partial = buildExplorationResponse({ seeds: [seedSong, secondSeed], recommendations: [],
      seedStatuses: { [seed]: { status: "unavailable" }, [secondSeed.id]: { status: "no_candidates" } } });
    const recovered = buildExplorationResponse({ seeds: [seedSong, secondSeed], recommendations: [] });
    vi.mocked(fetch).mockResolvedValueOnce(Response.json(partial)).mockResolvedValueOnce(Response.json(recovered));
    const response = await generate(jsonRequest(payload));
    expect(response.status).toBe(503);
    expect(await response.json()).toMatchObject({ code: "SEEDS_UNAVAILABLE" });
    const row = await db.recommendationRequest.findFirstOrThrow({ where: { userId: users[0], idempotencyKey: key }, include: { results: true } });
    expect(row.status).toBe("FAILED");
    expect(row.results).toHaveLength(0);
    const retry = await generate(jsonRequest(payload));
    expect(retry.status).toBe(200);
    expect((await retry.json()).requestId).toBe(row.id);
    expect((await db.recommendationRequest.findUniqueOrThrow({ where: { id: row.id } })).status).toBe("COMPLETED");
  });

  it("persists a partial response when another seed has results", async () => {
    const key = randomUUID();
    const secondSeed = makeSong(3, { id: randomUUID() });
    const partial = buildExplorationResponse({ seeds: [seedSong, secondSeed],
      recommendations: [{ song: makeSong(2, { id: recording }), artistId: randomUUID(),
        reasons: [{ seedId: seed, score: 0.8, sharedTags: ["rock"], signals: [] }] }],
      seedStatuses: { [secondSeed.id]: { status: "unavailable" } },
    });
    vi.mocked(fetch).mockResolvedValueOnce(Response.json(partial));
    const response = await generate(jsonRequest({ ...body(key), seeds: [seed, secondSeed.id] }));
    expect(response.status).toBe(200);
    const data = await response.json();
    expect(data.seedResults.map((result: { status: string }) => result.status)).toEqual(["recommended", "unavailable"]);
    expect(data.recommendations[0].resultId).toBeTruthy();
    const row = await db.recommendationRequest.findFirstOrThrow({ where: { userId: users[0], idempotencyKey: key }, include: { results: true } });
    expect(row.status).toBe("COMPLETED");
    expect(row.results).toHaveLength(1);
  });

  it("keeps the inactive TF-IDF placeholder for an empty favorites request", async () => {
    const userId = randomUUID();
    const key = randomUUID();
    await db.user.create({ data: { id: userId, clerkId: `t06-empty-${userId}`, clerkUpdatedAt: new Date(), updatedAt: new Date() } });
    auth.current.mockResolvedValue({ id: userId });
    try {
      const response = await generate(jsonRequest({ source: "favorites", strategy: "tfidf_cosine", idempotencyKey: key }));
      expect(response.status).toBe(200);
      expect(await response.json()).toMatchObject({ recommendations: [], resolvedSeeds: [] });
      expect(fetch).not.toHaveBeenCalled();
      const row = await db.recommendationRequest.findFirstOrThrow({ where: { userId, idempotencyKey: key }, include: { model: true, results: true } });
      expect(row.status).toBe("INSUFFICIENT_DATA");
      expect(row.model).toMatchObject({ name: "tfidf_cosine", version: "unresolved", active: false });
      expect(row.results).toHaveLength(0);
    } finally { await db.user.delete({ where: { id: userId } }); }
  });

  it("returns pending for a concurrent duplicate while the engine runs outside the user lock", async () => {
    const key = randomUUID();
    const entered = deferred<void>();
    const release = deferred<void>();
    vi.mocked(fetch).mockImplementationOnce(async () => { entered.resolve(); await release.promise; return Response.json(engineResponse); });
    const first = generate(jsonRequest(body(key)));
    try {
      await entered.promise;
      const duplicate = await generate(jsonRequest(body(key)));
      expect(duplicate.status).toBe(409);
      expect(await duplicate.json()).toMatchObject({ code: "REQUEST_PENDING" });
      const pending = await db.recommendationRequest.findFirstOrThrow({ where: { userId: users[0], idempotencyKey: key } });
      expect(pending.status).toBe("PENDING");
      // This write needs the same row lock and must finish before the engine is released.
      await db.user.update({ where: { id: users[0] }, data: { updatedAt: new Date() } });
    } finally {
      release.resolve();
    }
    expect((await first).status).toBe(200);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(await db.recommendationRequest.count({ where: { userId: users[0], idempotencyKey: key } })).toBe(1);
  }, 15000);

  it("records an engine failure and retries the same request without duplicate results", async () => {
    const key = randomUUID();
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ detail: "down" }, { status: 503 }));
    expect((await generate(jsonRequest(body(key)))).ok).toBe(false);
    const failed = await db.recommendationRequest.findFirstOrThrow({ where: { userId: users[0], idempotencyKey: key }, include: { results: true } });
    expect(failed.status).toBe("FAILED");
    expect(failed.results).toHaveLength(0);
    const retry = await generate(jsonRequest(body(key)));
    expect(retry.status).toBe(200);
    expect((await retry.json()).requestId).toBe(failed.id);
    const done = await db.recommendationRequest.findUniqueOrThrow({ where: { id: failed.id }, include: { results: true } });
    expect(done.status).toBe("COMPLETED");
    expect(done.results).toHaveLength(1);
  });

  it("rolls back partial persistence after a database failure and retries", async () => {
    const key = randomUUID();
    await db.$executeRawUnsafe(`CREATE FUNCTION app.t06_fail_result() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'injected failure'; END $$`);
    await db.$executeRawUnsafe(`CREATE TRIGGER t06_fail_result BEFORE INSERT ON app.recommendation_result FOR EACH ROW EXECUTE FUNCTION app.t06_fail_result()`);
    try {
      expect((await generate(jsonRequest(body(key)))).ok).toBe(false);
    } finally {
      await db.$executeRawUnsafe(`DROP TRIGGER t06_fail_result ON app.recommendation_result`);
      await db.$executeRawUnsafe(`DROP FUNCTION app.t06_fail_result()`);
    }
    const row = await db.recommendationRequest.findFirstOrThrow({ where: { userId: users[0], idempotencyKey: key }, include: { seeds: true, results: true, events: true } });
    expect(row.status).toBe("FAILED");
    expect(row.seeds).toHaveLength(0);
    expect(row.results).toHaveLength(0);
    expect(row.events).toHaveLength(0);
    expect((await generate(jsonRequest(body(key)))).status).toBe(200);
  });

  it("replays insufficient-data responses without recalling the engine", async () => {
    const key = randomUUID();
    vi.mocked(fetch).mockResolvedValueOnce(Response.json(emptyResponse("no_vector")));
    const first = await generate(jsonRequest(body(key)));
    expect(first.status).toBe(200);
    const original = await first.json();
    const retry = await generate(jsonRequest(body(key)));
    expect(retry.status).toBe(200);
    expect(await retry.json()).toEqual(original);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect((await db.recommendationRequest.findFirstOrThrow({ where: { userId: users[0], idempotencyKey: key } })).status).toBe("INSUFFICIENT_DATA");
  });

  it("persists the TF-IDF model version and marks a no-vector seed as insufficient", async () => {
    const key = randomUUID();
    const noVector = { ...emptyResponse("no_vector"), strategy: "tfidf_cosine", modelVersion };
    const entered = deferred<void>();
    const release = deferred<void>();
    vi.mocked(fetch).mockImplementationOnce(async () => { entered.resolve(); await release.promise; return Response.json(noVector); });
    const running = generate(jsonRequest({ ...body(key), strategy: "tfidf_cosine" }));
    try {
      await entered.promise;
      const pending = await db.recommendationRequest.findFirstOrThrow({ where: { userId: users[0], idempotencyKey: key }, include: { model: true } });
      expect(pending.status).toBe("PENDING");
      expect(pending.model).toMatchObject({ name: "tfidf_cosine", version: "unresolved", active: false });
    } finally { release.resolve(); }
    const response = await running;
    expect(response.status).toBe(200);
    expect(JSON.parse(String(vi.mocked(fetch).mock.calls[0][1]?.body))).toMatchObject({ strategy: "tfidf_cosine" });
    const row = await db.recommendationRequest.findFirstOrThrow({
      where: { userId: users[0], idempotencyKey: key }, include: { model: true, seeds: true, results: true },
    });
    expect(row.status).toBe("INSUFFICIENT_DATA");
    expect(row.model).toMatchObject({ name: "tfidf_cosine", version: modelVersion });
    expect(row.seeds.map((item) => item.recordingId)).toEqual([seed]);
    expect(row.results).toHaveLength(0);
  });

  it("does not persist results after the user is deleted while the engine is running", async () => {
    const userId = randomUUID();
    await db.user.create({ data: { id: userId, clerkId: `t06-${userId}`, clerkUpdatedAt: new Date(), updatedAt: new Date() } });
    auth.current.mockResolvedValue({ id: userId });
    const entered = deferred<void>();
    const release = deferred<void>();
    vi.mocked(fetch).mockImplementationOnce(async () => { entered.resolve(); await release.promise; return Response.json(engineResponse); });
    const pending = generate(jsonRequest(body(randomUUID())));
    try {
      await entered.promise;
      await db.$transaction(async (tx) => {
        await tx.user.update({ where: { id: userId }, data: { deletedAt: new Date() } });
        await tx.recommendationRequest.deleteMany({ where: { userId } });
      });
    } finally { release.resolve(); }
    try {
      expect((await pending).ok).toBe(false);
      expect(await db.recommendationRequest.count({ where: { userId } })).toBe(0);
    } finally { await db.user.delete({ where: { id: userId } }); }
  }, 15000);

  it("authorizes impressions and stores one event for concurrent repeats", async () => {
    const result = await generate(jsonRequest(body(randomUUID())));
    expect(result.status).toBe(200);
    const generated = await result.json();
    const requestId = generated.requestId as string;
    const resultId = generated.recommendations[0].resultId as string;
    const replies = await Promise.all(Array.from({ length: 6 }, () => emitImpression(requestId, resultId)));
    expect(replies.every((reply) => reply.status === 200)).toBe(true);
    expect(await db.recommendationEvent.count({ where: { userId: users[0], requestId, resultId, type: "IMPRESSION" } })).toBe(1);
    auth.current.mockResolvedValue({ id: users[1] });
    expect((await emitImpression(requestId, resultId)).status).toBe(404);
    auth.current.mockResolvedValue({ id: users[0] });
    expect((await emitImpression(requestId, randomUUID())).status).toBe(404);
    expect(await db.recommendationEvent.count({ where: { requestId, type: "IMPRESSION" } })).toBe(1);
  });
});
