import { randomUUID } from "node:crypto";
import { PrismaPg } from "@prisma/adapter-pg";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { PrismaClient } from "@/lib/generated/prisma/client";
import { POST as addTrack } from "@/app/api/me/playlists/[playlistId]/tracks/route";

const mocks = vi.hoisted(() => ({ user: vi.fn(), catalog: vi.fn(), getDb: vi.fn() }));
vi.mock("@/lib/users/current-user", () => ({ getCurrentUserProfile: mocks.user }));
vi.mock("@/lib/db", () => ({ getDb: mocks.getDb }));
vi.mock("@/lib/music-library/catalog", async () => ({
  ...await vi.importActual<typeof import("@/lib/music-library/catalog")>("@/lib/music-library/catalog"),
  resolveRecordingByMbid: mocks.catalog,
}));

const testUrl = process.env.TEST_DATABASE_URL;
const users = [randomUUID(), randomUUID()];
const recording = randomUUID();
const otherRecording = randomUUID();
let db: PrismaClient;
let playlistId: string;
let modelId: string;
let ownRequest: string;
let ownResult: string;
let foreignRequest: string;
let foreignResult: string;

function add(body: Record<string, unknown>) {
  return addTrack(new Request("http://localhost/api/me/playlists/tracks", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  }), { params: Promise.resolve({ playlistId }) });
}

describe.skipIf(!testUrl)("playlist recommendation attribution against PostgreSQL", () => {
  beforeAll(async () => {
    db = new PrismaClient({ adapter: new PrismaPg({ connectionString: testUrl! }) });
    await db.user.createMany({ data: users.map((id) => ({ id, clerkId: `playlist-attribution-${id}`, clerkUpdatedAt: new Date(), updatedAt: new Date() })) });
    const model = await db.recommendationModel.create({ data: { name: "playlist-attribution-test", version: randomUUID() } });
    modelId = model.id;
    playlistId = (await db.playlist.create({ data: { userId: users[0], name: "Attribution" } })).id;
    const own = await db.recommendationRequest.create({ data: { userId: users[0], modelId, results: { create: { recordingId: recording, rank: 1, score: 1 } } }, include: { results: true } });
    const foreign = await db.recommendationRequest.create({ data: { userId: users[1], modelId, results: { create: { recordingId: recording, rank: 1, score: 1 } } }, include: { results: true } });
    ownRequest = own.id; ownResult = own.results[0].id;
    foreignRequest = foreign.id; foreignResult = foreign.results[0].id;
  });
  beforeEach(async () => {
    mocks.user.mockResolvedValue({ id: users[0] });
    mocks.getDb.mockReturnValue(db);
    mocks.catalog.mockImplementation(async (id: string) => ({ recordingMbid: id, title: "Track", artistName: "Artist" }));
    await db.playlistTrack.deleteMany({ where: { playlistId } });
    await db.recommendationEvent.deleteMany({ where: { userId: users[0] } });
    await db.playlist.update({ where: { id: playlistId }, data: { version: 1 } });
  });
  afterAll(async () => {
    if (!db) return;
    await db.user.deleteMany({ where: { id: { in: users } } });
    if (modelId) await db.recommendationModel.deleteMany({ where: { id: modelId } });
    await db.$disconnect();
  });

  it("rejects another user's result, mismatched request and different recording without writes", async () => {
    for (const body of [
      { recordingId: recording, requestId: foreignRequest, resultId: foreignResult },
      { recordingId: recording, requestId: ownRequest, resultId: foreignResult },
      { recordingId: otherRecording, requestId: ownRequest, resultId: ownResult },
    ]) expect((await add(body)).status).toBe(404);
    expect(await db.playlistTrack.count({ where: { playlistId } })).toBe(0);
    expect(await db.recommendationEvent.count({ where: { userId: users[0] } })).toBe(0);
    expect((await db.playlist.findUniqueOrThrow({ where: { id: playlistId } })).version).toBe(1);
  });

  it("persists the track and attributed event together and leaves duplicates unchanged", async () => {
    const body = { recordingId: recording, requestId: ownRequest, resultId: ownResult };
    expect((await add(body)).status).toBe(201);
    expect((await add(body)).status).toBe(409);
    expect(await db.playlistTrack.count({ where: { playlistId } })).toBe(1);
    expect(await db.recommendationEvent.findMany({ where: { userId: users[0] }, select: { requestId: true, resultId: true, type: true, metadata: true } })).toEqual([
      { requestId: ownRequest, resultId: ownResult, type: "SAVE", metadata: { source: "playlist", playlistId } },
    ]);
    expect((await db.playlist.findUniqueOrThrow({ where: { id: playlistId } })).version).toBe(2);
  });

  it("rolls back the track and version when event insertion fails", async () => {
    const wrappedDb = new Proxy(db, { get(target, property, receiver) {
      if (property === "$transaction") return (callback: (tx: unknown) => Promise<unknown>) => target.$transaction(async (tx) => callback(new Proxy(tx, { get(inner, key, innerReceiver) {
        if (key === "recommendationEvent") return { create: async () => { throw new Error("injected event failure"); } };
        return Reflect.get(inner, key, innerReceiver);
      } })));
      return Reflect.get(target, property, receiver);
    } });
    mocks.getDb.mockReturnValue(wrappedDb);
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      expect((await add({ recordingId: recording, requestId: ownRequest, resultId: ownResult })).status).toBe(503);
    } finally { error.mockRestore(); }
    expect(await db.playlistTrack.count({ where: { playlistId } })).toBe(0);
    expect(await db.recommendationEvent.count({ where: { userId: users[0] } })).toBe(0);
    expect((await db.playlist.findUniqueOrThrow({ where: { id: playlistId } })).version).toBe(1);
  });
});
