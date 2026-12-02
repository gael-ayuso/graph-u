import { randomUUID } from "node:crypto";
import { Client } from "pg";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { getDb } from "@/lib/db";
import { POST as createPlaylist } from "@/app/api/me/playlists/route";
import { POST as addTrack } from "@/app/api/me/playlists/[playlistId]/tracks/route";
import { PUT as reorder } from "@/app/api/me/playlists/[playlistId]/tracks/reorder/route";

const { getCurrentUserProfile, resolveRecordingByMbid } = vi.hoisted(() => ({
  getCurrentUserProfile: vi.fn(), resolveRecordingByMbid: vi.fn(),
}));
vi.mock("@/lib/users/current-user", () => ({ getCurrentUserProfile }));
vi.mock("@/lib/music-library/catalog", async () => ({
  ...await vi.importActual<typeof import("@/lib/music-library/catalog")>("@/lib/music-library/catalog"),
  resolveRecordingByMbid,
}));

// Explicit opt-in, and restricted to this dedicated local database to avoid touching a real account.
const testUrl = process.env.TEST_PLAYLIST_ISOLATED_DATABASE_URL;
const safeUrl = testUrl && (() => {
  const url = new URL(testUrl);
  return url.hostname === "127.0.0.1" && url.port === "55448" && url.pathname === "/t04test";
})();
const userId = randomUUID();
const otherUserId = randomUUID();
const request = (url: string, method: string, body: unknown) => new Request(`http://localhost${url}`, {
  method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
});
const context = (playlistId: string) => ({ params: Promise.resolve({ playlistId }) });

describe.skipIf(!safeUrl)("playlist isolation against dedicated PostgreSQL 18", () => {
  let db: ReturnType<typeof getDb>;
  let playlistId: string;
  let otherPlaylistId: string;
  let ids: string[];
  let foreignId: string;

  beforeAll(async () => {
    vi.stubEnv("DATABASE_URL", testUrl!);
    db = getDb();
    await db.user.createMany({ data: [userId, otherUserId].map((id) => ({ id, clerkId: `t04-${id}`, clerkUpdatedAt: new Date(), updatedAt: new Date() })) });
    getCurrentUserProfile.mockResolvedValue({ id: userId });
  });
  beforeEach(async () => {
    resolveRecordingByMbid.mockReset();
    await db.playlist.deleteMany({ where: { userId: { in: [userId, otherUserId] } } });
    await db.user.update({ where: { id: userId }, data: { deletedAt: null } });
    const first = await db.playlist.create({ data: { userId, name: "Propia" } });
    const second = await db.playlist.create({ data: { userId: otherUserId, name: "Ajena" } });
    playlistId = first.id;
    otherPlaylistId = second.id;
    ids = Array.from({ length: 3 }, () => randomUUID());
    foreignId = randomUUID();
    await db.playlistTrack.createMany({ data: [
      ...ids.map((id, position) => ({ id, playlistId, recordingId: randomUUID(), title: `Pista ${position}`, artistName: "Artista", position })),
      { id: foreignId, playlistId: otherPlaylistId, recordingId: randomUUID(), title: "Ajena", artistName: "Artista", position: 0 },
    ] });
  });
  afterAll(async () => {
    if (db) {
      await db.user.deleteMany({ where: { id: { in: [userId, otherUserId] } } });
      await db.$disconnect();
    }
    vi.unstubAllEnvs();
  });

  it("rolls back a foreign track substitution and rejects another user's playlist", async () => {
    const before = await db.playlistTrack.findMany({ where: { playlistId }, orderBy: { position: "asc" }, select: { id: true, position: true } });
    const mismatch = await reorder(request(`/reorder`, "PUT", { trackIds: [ids[0], foreignId, ids[2]], expectedVersion: 1 }), context(playlistId));
    expect(mismatch.status).toBe(409);
    expect(await mismatch.json()).toMatchObject({ code: "TRACK_SET_MISMATCH" });
    expect(await db.playlist.findUniqueOrThrow({ where: { id: playlistId }, select: { version: true } })).toEqual({ version: 1 });
    expect(await db.playlistTrack.findMany({ where: { playlistId }, orderBy: { position: "asc" }, select: { id: true, position: true } })).toEqual(before);
    const denied = await reorder(request(`/reorder`, "PUT", { trackIds: [foreignId], expectedVersion: 1 }), context(otherPlaylistId));
    expect(denied.status).toBe(404);
    expect(await db.playlist.findUniqueOrThrow({ where: { id: otherPlaylistId }, select: { version: true } })).toEqual({ version: 1 });
  });

  it("serializes two genuinely overlapping reorders and preserves exactly the winner's order", async () => {
    const blocker = new Client({ connectionString: testUrl });
    await blocker.connect();
    const orderA = [ids[2], ids[0], ids[1]];
    const orderB = [ids[1], ids[2], ids[0]];
    try {
      await blocker.query("BEGIN");
      await blocker.query('SELECT id FROM app.playlist WHERE id = $1 FOR UPDATE', [playlistId]);
      const pending = [orderA, orderB].map((trackIds) => reorder(request(`/reorder`, "PUT", { trackIds, expectedVersion: 1 }), context(playlistId)));
      let waiters = 0;
      for (let i = 0; i < 100 && waiters < 2; i += 1) {
        await blocker.query("SELECT pg_stat_clear_snapshot()");
        const result = await blocker.query("SELECT count(*)::int AS count FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()");
        waiters = result.rows[0].count;
        if (waiters < 2) await new Promise((resolve) => setTimeout(resolve, 20));
      }
      expect(waiters).toBeGreaterThanOrEqual(2);
      await blocker.query("COMMIT");
      const responses = await Promise.all(pending);
      expect(responses.map((response) => response.status).sort()).toEqual([200, 409]);
      const winner = responses[0].status === 200 ? orderA : orderB;
      const loser = responses.find((response) => response.status === 409)!;
      expect(await loser.json()).toMatchObject({ code: "VERSION_CONFLICT" });
      expect(await db.playlist.findUniqueOrThrow({ where: { id: playlistId }, select: { version: true } })).toEqual({ version: 2 });
      expect(await db.playlistTrack.findMany({ where: { playlistId }, orderBy: { position: "asc" }, select: { id: true, position: true } })).toEqual(winner.map((id, position) => ({ id, position })));
    } finally {
      await blocker.query("ROLLBACK").catch(() => {});
      await blocker.end();
    }
  });

  it("does not create a playlist for an already tombstoned user", async () => {
    await db.user.update({ where: { id: userId }, data: { deletedAt: new Date() } });
    const response = await createPlaylist(request("/create", "POST", { name: "No crear" }));
    expect(response.ok).toBe(false);
    expect(await db.playlist.count({ where: { userId, name: "No crear" } })).toBe(0);
  });

  it("does not recreate tracks when account purge finishes during catalog lookup", async () => {
    let release!: (value: unknown) => void;
    let lookupStarted!: () => void;
    const started = new Promise<void>((resolve) => { lookupStarted = resolve; });
    const blocked = new Promise((resolve) => { release = resolve; });
    const recordingId = randomUUID();
    resolveRecordingByMbid.mockImplementation(() => { lookupStarted(); return blocked; });
    const pending = addTrack(request("/tracks", "POST", { recordingId, expectedVersion: 1 }), context(playlistId));
    await started;
    await db.$transaction(async (tx) => {
      await tx.user.update({ where: { id: userId }, data: { deletedAt: new Date() } });
      await tx.playlist.deleteMany({ where: { userId } });
    });
    release({ recordingMbid: recordingId, title: "Pista", artistName: "Artista", durationMs: null, comment: null });
    expect((await pending).ok).toBe(false);
    expect(await db.playlist.count({ where: { userId } })).toBe(0);
    expect(await db.playlistTrack.count({ where: { playlistId } })).toBe(0);
    expect((await db.user.findUniqueOrThrow({ where: { id: userId } })).deletedAt).not.toBeNull();
  });
});
