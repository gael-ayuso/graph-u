import { randomUUID } from "node:crypto";
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { GET as listPlaylists } from "@/app/api/me/playlists/route";
import { getDb } from "@/lib/db";

const { getCurrentUserProfile } = vi.hoisted(() => ({ getCurrentUserProfile: vi.fn() }));
vi.mock("@/lib/users/current-user", () => ({ getCurrentUserProfile }));
const testUrl = process.env.TEST_PLAYLIST_ISOLATED_DATABASE_URL;
const safeUrl = testUrl && (() => { const url = new URL(testUrl); return url.hostname === "127.0.0.1" && url.port === "55448" && url.pathname === "/t04test"; })();
const userId = randomUUID();
const request = (query: string) => new Request(`http://localhost/api/me/playlists?${query}`);

describe.skipIf(!safeUrl)("stable playlist cursor in isolated PostgreSQL", () => {
  let db: ReturnType<typeof getDb>;
  beforeAll(async () => {
    vi.stubEnv("DATABASE_URL", testUrl!);
    db = getDb();
    await db.user.create({ data: { id: userId, clerkId: `t04-cursor-${userId}`, clerkUpdatedAt: new Date() } });
    getCurrentUserProfile.mockResolvedValue({ id: userId });
  });
  afterEach(async () => {
    await db.playlist.deleteMany({ where: { userId } });
  });
  afterAll(async () => {
    if (db) {
      await db.user.deleteMany({ where: { id: userId } });
      await db.$disconnect();
    }
    vi.unstubAllEnvs();
  });

  it.each(["insert", "delete"])("continues after %s before the cursor, including equal timestamps", async (change) => {
    const ids = Array.from({ length: 4 }, () => randomUUID()).sort();
    const createdAt = new Date("2025-01-02T00:00:00.000Z");
    await db.playlist.createMany({ data: ids.map((id, i) => ({ id, userId, name: `Fixture ${i}`, createdAt })) });
    const first = await listPlaylists(request("limit=2&cursorMode=1"));
    expect(first.status).toBe(200);
    const page1 = await first.json();
    expect(page1.items.map((item: { id: string }) => item.id)).toEqual(ids.slice(0, 2));
    expect(page1.pagination.hasMore).toBe(true);
    expect(page1.pagination.nextCursor).toEqual(expect.any(String));

    if (change === "insert") await db.playlist.create({ data: { userId, name: "Inserted ahead", createdAt: new Date("2025-01-03T00:00:00.000Z") } });
    // Delete the cursor row itself: continuation must use its encoded immutable key.
    if (change === "delete") await db.playlist.delete({ where: { id: ids[1] } });
    const params = new URLSearchParams({ limit: "2", cursorMode: "1", cursor: page1.pagination.nextCursor });
    const second = await listPlaylists(request(params.toString()));
    expect(second.status).toBe(200);
    const page2 = await second.json();
    expect(page2.items.map((item: { id: string }) => item.id)).toEqual(ids.slice(2));
    expect(page2.pagination.hasMore).toBe(false);
    expect(page2.pagination.nextCursor).toBeNull();
  });
});
