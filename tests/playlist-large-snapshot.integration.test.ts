import { randomUUID } from "node:crypto";
import { Client } from "pg";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { getDb } from "@/lib/db";
import { GET as tracks } from "@/app/api/me/playlists/[playlistId]/tracks/route";
import { GET as playlists } from "@/app/api/me/playlists/route";
import { PUT as reorder } from "@/app/api/me/playlists/[playlistId]/tracks/reorder/route";
import { DELETE as remove } from "@/app/api/me/playlists/[playlistId]/tracks/[trackId]/route";
import { pagination } from "@/lib/app-api";

const { getCurrentUserProfile } = vi.hoisted(() => ({ getCurrentUserProfile: vi.fn() }));
vi.mock("@/lib/users/current-user", () => ({ getCurrentUserProfile }));
const testUrl = process.env.TEST_PLAYLIST_ISOLATED_DATABASE_URL;
const safeUrl = testUrl && (() => { const url = new URL(testUrl); return url.hostname === "127.0.0.1" && url.port === "55448" && url.pathname === "/t04test"; })();
const userId = randomUUID();
const context = (playlistId: string) => ({ params: Promise.resolve({ playlistId }) });
const request = (path: string, method = "GET", body?: unknown) => new Request(`http://localhost${path}`, {
  method, ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
});

describe.skipIf(!safeUrl)("large playlist and consistent snapshots in isolated PostgreSQL", () => {
  let db: ReturnType<typeof getDb>;
  let playlistId: string;
  beforeAll(async () => {
    vi.stubEnv("DATABASE_URL", testUrl!);
    db = getDb();
    await db.user.create({ data: { id: userId, clerkId: `t04-large-${userId}`, clerkUpdatedAt: new Date() } });
    const playlist = await db.playlist.create({ data: { userId, name: "Large" } });
    playlistId = playlist.id;
    getCurrentUserProfile.mockResolvedValue({ id: userId });
  });
  afterAll(async () => {
    if (db) {
      await db.user.deleteMany({ where: { id: userId } });
      await db.$disconnect();
    }
    vi.unstubAllEnvs();
  });

  it("returns the playlist version and tracks from the same repeatable-read snapshot", async () => {
    const id = randomUUID();
    await db.playlistTrack.create({ data: { id, playlistId, recordingId: randomUUID(), title: "Before", artistName: "Artist", position: 0 } });
    const blocker = new Client({ connectionString: testUrl });
    await blocker.connect();
    try {
      await blocker.query("BEGIN");
      await blocker.query("LOCK TABLE app.playlist_track IN ACCESS EXCLUSIVE MODE");
      const pending = tracks(request("/tracks?limit=100&offset=0"), context(playlistId));
      let waiters = 0;
      for (let i = 0; i < 150 && waiters < 1; i += 1) {
        await blocker.query("SELECT pg_stat_clear_snapshot()");
        const result = await blocker.query("SELECT count(*)::int AS count FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()");
        waiters = result.rows[0].count;
        if (!waiters) await new Promise((resolve) => setTimeout(resolve, 20));
      }
      expect(waiters).toBeGreaterThanOrEqual(1);
      await blocker.query('UPDATE app.playlist SET version = 2 WHERE id = $1', [playlistId]);
      await blocker.query('UPDATE app.playlist_track SET title = $1 WHERE id = $2', ["After", id]);
      await blocker.query("COMMIT");
      const first = await pending;
      expect(first.status).toBe(200);
      expect(await first.json()).toMatchObject({ playlistVersion: 1, items: [{ id, title: "Before" }] });
      const second = await tracks(request("/tracks?limit=100&offset=0"), context(playlistId));
      expect(await second.json()).toMatchObject({ playlistVersion: 2, items: [{ id, title: "After" }] });
    } finally {
      await blocker.query("ROLLBACK").catch(() => {});
      await blocker.end();
    }
  }, 15000);

  it("reorders 10,201 tracks and removes the first with contiguous persisted positions", async () => {
    await db.playlistTrack.deleteMany({ where: { playlistId } });
    await db.playlist.update({ where: { id: playlistId }, data: { version: 1 } });
    const ids = Array.from({ length: 10201 }, () => randomUUID());
    for (let start = 0; start < ids.length; start += 1000) {
      await db.playlistTrack.createMany({ data: ids.slice(start, start + 1000).map((id, index) => ({ id, playlistId, recordingId: randomUUID(), title: "Track", artistName: "Artist", position: start + index })) });
    }
    const expected = [...ids].reverse();
    const reordered = await reorder(request("/reorder", "PUT", { trackIds: expected, expectedVersion: 1 }), context(playlistId));
    expect(reordered.status).toBe(200);
    const removed = await remove(request("/track", "DELETE", { expectedVersion: 2 }), { params: Promise.resolve({ playlistId, trackId: expected[0] }) });
    expect(removed.status).toBe(200);
    const stored = await db.playlistTrack.findMany({ where: { playlistId }, orderBy: { position: "asc" }, select: { id: true, position: true } });
    expect(stored).toEqual(expected.slice(1).map((id, position) => ({ id, position })));
    expect(await db.playlist.findUniqueOrThrow({ where: { id: playlistId }, select: { version: true } })).toEqual({ version: 3 });
  }, 60000);

  it("accepts playlist offsets past 10,000 while other routes keep their default cap", async () => {
    const page = await playlists(request("/playlists?limit=100&offset=10100"));
    expect(page.status).toBe(200);
    expect(await page.json()).toMatchObject({ items: [], pagination: { offset: 10100, hasMore: false } });
    const boundary = await tracks(request("/tracks?limit=100&offset=10000"), context(playlistId));
    expect(boundary.status).toBe(200);
    expect(await boundary.json()).toMatchObject({ playlistVersion: 3, pagination: { offset: 10000, hasMore: true, nextOffset: 10100 } });
    const pageTracks = await tracks(request("/tracks?limit=100&offset=10100"), context(playlistId));
    expect(pageTracks.status).toBe(200);
    const body = await pageTracks.json();
    expect(body.items).toHaveLength(100);
    expect(body).toMatchObject({ playlistVersion: 3, pagination: { offset: 10100, hasMore: false } });
    expect(() => pagination(new URLSearchParams("offset=10100"))).toThrow();
  });
});
