import { randomUUID } from "node:crypto";
import { PrismaPg } from "@prisma/adapter-pg";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { PrismaClient } from "@/lib/generated/prisma/client";
import { addFavoriteArtist, addFavoriteTrack } from "@/lib/favorites/service";
import { purgeUserData, syncProfile, type ProfileSnapshot } from "@/lib/users/sync";

const catalog = vi.hoisted(() => ({
  resolveRecordingByMbid: vi.fn(),
  resolveArtistByMbid: vi.fn(),
}));

// The services receive only this dedicated client, never the application's singleton.
let db: PrismaClient;
vi.mock("@/lib/db", () => ({ getDb: () => db }));
vi.mock("@/lib/music-library/catalog", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/music-library/catalog")>(),
  ...catalog,
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

const connectionString = process.env.TEST_DATABASE_URL;
describe.skipIf(!connectionString)("favorite transactions against PostgreSQL", () => {
  const clerkIds: string[] = [];

  beforeAll(() => {
    if (!connectionString) throw new Error("TEST_DATABASE_URL is required");
    db = new PrismaClient({ adapter: new PrismaPg({ connectionString }) });
  });

  beforeEach(() => {
    catalog.resolveRecordingByMbid.mockReset();
    catalog.resolveArtistByMbid.mockReset();
    catalog.resolveRecordingByMbid.mockImplementation(async (recordingMbid: string) => ({
      recordingMbid, title: "Track", artistName: "Artist",
    }));
    catalog.resolveArtistByMbid.mockImplementation(async (artistMbid: string) => ({
      artistMbid, name: "Artist",
    }));
  });

  afterAll(async () => {
    if (!db) return;
    try {
      await db.user.deleteMany({ where: { clerkId: { in: clerkIds } } });
    } finally {
      await db.$disconnect();
    }
  });

  async function createUser() {
    const profile: ProfileSnapshot = {
      clerkId: `favorites_integration_${randomUUID()}`,
      name: "Test", email: "test@example.com", avatarUrl: null,
      clerkUpdatedAt: new Date(1000), deletedAt: null,
    };
    clerkIds.push(profile.clerkId);
    return { profile, user: await syncProfile(profile) };
  }

  const cases = [
    {
      label: "track",
      resolver: catalog.resolveRecordingByMbid,
      add: addFavoriteTrack,
      count: (userId: string) => db.userFavoriteRecording.count({ where: { userId } }),
      metadata: (id: string) => ({ recordingMbid: id, title: "Track", artistName: "Artist" }),
    },
    {
      label: "artist",
      resolver: catalog.resolveArtistByMbid,
      add: addFavoriteArtist,
      count: (userId: string) => db.userFavoriteArtist.count({ where: { userId } }),
      metadata: (id: string) => ({ artistMbid: id, name: "Artist" }),
    },
  ];

  it.each(cases)("does not recreate a $label after terminal deletion during catalog resolution", async ({ resolver, add, count, metadata }) => {
    const { profile, user } = await createUser();
    const entered = deferred<void>();
    const release = deferred<void>();
    resolver.mockImplementationOnce(async (id: string) => {
      entered.resolve();
      await release.promise;
      return metadata(id);
    });

    const pending = add(user.id, randomUUID());
    try {
      await entered.promise;
      await syncProfile({
        ...profile, name: null, email: null, avatarUrl: null,
        deletedAt: new Date(2000), clerkUpdatedAt: new Date(2000),
      });
    } finally {
      release.resolve();
    }

    expect(await pending).toBeNull();
    expect(await count(user.id)).toBe(0);
    expect((await db.user.findUniqueOrThrow({ where: { id: user.id } })).deletedAt).toEqual(new Date(2000));
  });

  it.each(cases)("serializes duplicate concurrent $label additions", async ({ resolver, add, count, metadata }) => {
    const { user } = await createUser();
    const bothEntered = deferred<void>();
    const release = deferred<void>();
    let entered = 0;
    resolver.mockImplementation(async (id: string) => {
      if (++entered === 2) bothEntered.resolve();
      await release.promise;
      return metadata(id);
    });

    const id = randomUUID();
    const first = add(user.id, id);
    const second = add(user.id, id);
    try {
      await bothEntered.promise;
    } finally {
      release.resolve();
    }
    const results = await Promise.all([first, second]);
    expect(results.map((result) => result?.created).sort()).toEqual([false, true]);
    expect(results.map((result) => result?.alreadyExists).sort()).toEqual([false, true]);
    expect(await count(user.id)).toBe(1);
  });

  it("waits for an in-flight terminal purge before rejecting an addition", async () => {
    const { user } = await createUser();
    const locked = deferred<number>();
    const release = deferred<void>();
    const purge = db.$transaction(async (tx) => {
      const [{ pid }] = await tx.$queryRaw<Array<{ pid: number }>>`SELECT pg_backend_pid() AS pid`;
      await tx.user.update({ where: { id: user.id }, data: { deletedAt: new Date(2000) } });
      await purgeUserData(tx, user.id);
      locked.resolve(pid);
      await release.promise;
    }, { timeout: 10000 });

    const holderPid = await locked.promise;
    const addition = addFavoriteTrack(user.id, randomUUID());
    try {
      const deadline = Date.now() + 5000;
      let blocked = false;
      while (!blocked && Date.now() < deadline) {
        const rows = await db.$queryRaw<Array<{ blocked: boolean }>>`
          SELECT EXISTS (
            SELECT 1 FROM pg_stat_activity
            WHERE ${holderPid} = ANY(pg_blocking_pids(pid)) AND wait_event_type = 'Lock'
          ) AS blocked
        `;
        blocked = rows[0].blocked;
        if (!blocked) await new Promise((resolve) => setTimeout(resolve, 25));
      }
      expect(blocked).toBe(true);
    } finally {
      release.resolve();
      await purge;
    }
    expect(await addition).toBeNull();
    expect(await db.userFavoriteRecording.count({ where: { userId: user.id } })).toBe(0);
  }, 15000);
});
