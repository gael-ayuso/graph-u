import { spawnSync } from "node:child_process";
import { randomBytes, randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";
import { Client } from "pg";
import { afterAll, describe, expect, it } from "vitest";

// Explicit opt-in; never fall back to DATABASE_URL.
const connectionString = process.env.TEST_DATABASE_URL;

const EXPECTED_APP_TABLES = [
  // 13 T01 core tables
  "users",
  "user_preferences",
  "user_favorite_recording",
  "user_favorite_artist",
  "playlist",
  "playlist_track",
  "recommendation_model",
  "recommendation_request",
  "recommendation_seed",
  "recommendation_result",
  "recommendation_event",
  "user_feedback",
  "recommendation_evaluation",
  // Additional app tables present in migrations
  "cover_cache",
  "cover_image_cache",
  "user_recording_feedback",
] as const;

function withDatabase(baseUrl: string, databaseName: string): string {
  const url = new URL(baseUrl);
  url.pathname = `/${databaseName}`;
  return url.toString();
}

function runPrisma(args: string[], databaseUrl: string): void {
  const prismaCli = path.resolve(process.cwd(), "node_modules/prisma/build/index.js");
  const result = spawnSync(process.execPath, [prismaCli, ...args], {
    cwd: process.cwd(),
    env: { ...process.env, DATABASE_URL: databaseUrl },
    encoding: "utf8",
  });

  if (result.error) {
    throw result.error;
  }

  if (result.status !== 0) {
    throw new Error(
      `prisma ${args.join(" ")} exited with code ${result.status}\nSTDOUT:\n${result.stdout}\nSTDERR:\n${result.stderr}`,
    );
  }
}

describe.skipIf(!connectionString)("Prisma migrations against PostgreSQL", () => {
  const createdDatabases: string[] = [];

  async function createTempDatabase(prefix: string): Promise<{ name: string; url: string }> {
    const suffix = randomBytes(6).toString("hex");
    const name = `${prefix}_${suffix}`;
    if (!/^[a-z0-9_]+$/.test(name)) {
      throw new Error(`Unsafe temporary database identifier: ${name}`);
    }

    const admin = new Client({ connectionString });
    await admin.connect();
    try {
      await admin.query(`CREATE DATABASE "${name}"`);
      createdDatabases.push(name);
    } finally {
      await admin.end();
    }

    return { name, url: withDatabase(connectionString!, name) };
  }

  afterAll(async () => {
    if (createdDatabases.length === 0) return;

    const admin = new Client({ connectionString });
    await admin.connect();
    try {
      for (const dbName of createdDatabases) {
        await admin.query(
          `SELECT pg_terminate_backend(pid)
           FROM pg_stat_activity
           WHERE datname = $1 AND pid <> pg_backend_pid()`,
          [dbName],
        );
        await admin.query(`DROP DATABASE IF EXISTS "${dbName}" WITH (FORCE)`);
      }
    } finally {
      await admin.end();
    }
  });

  it("deploys all migrations cleanly onto a fresh empty database", async () => {
    const tempDb = await createTempDatabase("t01_mig_fresh");

    runPrisma(["migrate", "deploy"], tempDb.url);

    const db = new Client({ connectionString: tempDb.url });
    await db.connect();
    try {
      const { rows: tableRows } = await db.query<{ table_name: string }>(
        `SELECT table_name
         FROM information_schema.tables
         WHERE table_schema = 'app' AND table_type = 'BASE TABLE'`,
      );
      const tableNames = new Set(tableRows.map((row) => row.table_name));
      for (const expectedTable of EXPECTED_APP_TABLES) {
        expect(tableNames.has(expectedTable)).toBe(true);
      }

      const { rows: enumRows } = await db.query<{ enumlabel: string }>(
        `SELECT e.enumlabel
         FROM pg_enum e
         JOIN pg_type t ON t.oid = e.enumtypid
         JOIN pg_namespace n ON n.oid = t.typnamespace
         WHERE n.nspname = 'app' AND t.typname = 'RecommendationStatus'
         ORDER BY e.enumsortorder`,
      );
      const statusLabels = enumRows.map((row) => row.enumlabel);
      expect(statusLabels).toHaveLength(4);
      expect(statusLabels).toEqual(
        expect.arrayContaining(["PENDING", "COMPLETED", "INSUFFICIENT_DATA", "FAILED"]),
      );

      const { rows: colRows } = await db.query<{
        column_name: string;
        data_type: string;
        character_maximum_length: number | null;
        is_nullable: string;
      }>(
        `SELECT column_name, data_type, character_maximum_length, is_nullable
         FROM information_schema.columns
         WHERE table_schema = 'app'
           AND table_name = 'recommendation_request'
           AND column_name = 'idempotencyKey'`,
      );
      expect(colRows).toEqual([
        {
          column_name: "idempotencyKey",
          data_type: "character varying",
          character_maximum_length: 128,
          is_nullable: "YES",
        },
      ]);

      const { rows: indexRows } = await db.query<{ indexname: string; indisunique: boolean }>(
        `SELECT idx.relname AS indexname, i.indisunique
         FROM pg_index i
         JOIN pg_class tbl ON tbl.oid = i.indrelid
         JOIN pg_namespace ns ON ns.oid = tbl.relnamespace
         JOIN pg_class idx ON idx.oid = i.indexrelid
         WHERE ns.nspname = 'app'
           AND tbl.relname = 'recommendation_request'
           AND idx.relname = 'recommendation_request_userId_idempotencyKey_key'`,
      );
      expect(indexRows).toEqual([
        {
          indexname: "recommendation_request_userId_idempotencyKey_key",
          indisunique: true,
        },
      ]);

      const { rows: constraintRows } = await db.query<{ conname: string; contype: string }>(
        `SELECT c.conname, c.contype
         FROM pg_constraint c
         JOIN pg_class tbl ON tbl.oid = c.conrelid
         JOIN pg_namespace ns ON ns.oid = tbl.relnamespace
         WHERE ns.nspname = 'app'
           AND tbl.relname = 'recommendation_request'
           AND c.conname = 'recommendation_request_idempotency_key_not_blank'`,
      );
      expect(constraintRows).toEqual([
        {
          conname: "recommendation_request_idempotency_key_not_blank",
          contype: "c",
        },
      ]);
    } finally {
      await db.end();
    }
  }, 30_000);

  it("migrates existing public.\"User\" rows into app.users preserving IDs, fields, relations, and clerkId uniqueness", async () => {
    const tempDb = await createTempDatabase("t01_mig_existing");

    const createUserSql = readFileSync(
      path.resolve(process.cwd(), "prisma/migrations/20261029000000_create_user/migration.sql"),
      "utf8",
    );

    const preExistingUsers = [
      {
        id: randomUUID(),
        clerkId: `user_full_${randomUUID()}`,
        email: "active@example.com",
        name: "Active User",
        avatarUrl: "https://example.com/active.png",
        clerkUpdatedAt: new Date("2026-10-30T10:00:00.123Z"),
        deletedAt: null,
        createdAt: new Date("2026-10-29T08:00:00.000Z"),
        updatedAt: new Date("2026-10-30T10:00:00.456Z"),
      },
      {
        id: randomUUID(),
        clerkId: `user_minimal_${randomUUID()}`,
        email: null,
        name: null,
        avatarUrl: null,
        clerkUpdatedAt: new Date("2026-10-30T11:00:00.789Z"),
        deletedAt: null,
        createdAt: new Date("2026-10-29T09:00:00.000Z"),
        updatedAt: new Date("2026-10-30T11:00:00.789Z"),
      },
      {
        id: randomUUID(),
        clerkId: `user_deleted_${randomUUID()}`,
        email: null,
        name: null,
        avatarUrl: null,
        clerkUpdatedAt: new Date("2026-10-30T12:00:00.321Z"),
        deletedAt: new Date("2026-10-30T12:00:00.321Z"),
        createdAt: new Date("2026-10-29T10:00:00.000Z"),
        updatedAt: new Date("2026-10-30T12:00:00.321Z"),
      },
    ];

    const seedClient = new Client({ connectionString: tempDb.url });
    await seedClient.connect();
    try {
      await seedClient.query(createUserSql);
      for (const user of preExistingUsers) {
        await seedClient.query(
          `INSERT INTO public."User" (
            id, "clerkId", email, name, "avatarUrl",
            "clerkUpdatedAt", "deletedAt", "createdAt", "updatedAt"
          ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)`,
          [
            user.id,
            user.clerkId,
            user.email,
            user.name,
            user.avatarUrl,
            user.clerkUpdatedAt,
            user.deletedAt,
            user.createdAt,
            user.updatedAt,
          ],
        );
      }
    } finally {
      await seedClient.end();
    }

    runPrisma(["migrate", "resolve", "--applied", "20261029000000_create_user"], tempDb.url);
    runPrisma(["migrate", "deploy"], tempDb.url);

    const db = new Client({ connectionString: tempDb.url });
    await db.connect();
    try {
      const { rows: legacyRows } = await db.query<{ exists: string | null }>(
        `SELECT to_regclass('public."User"')::text AS exists`,
      );
      expect(legacyRows[0].exists).toBeNull();

      const { rows: migratedRows } = await db.query<{
        id: string;
        clerkId: string;
        email: string | null;
        name: string | null;
        avatarUrl: string | null;
        clerkUpdatedAt: Date;
        deletedAt: Date | null;
        createdAt: Date;
        updatedAt: Date;
      }>(
        `SELECT id, "clerkId", email, name, "avatarUrl",
                "clerkUpdatedAt", "deletedAt", "createdAt", "updatedAt"
         FROM app.users
         ORDER BY "createdAt" ASC`,
      );
      expect(migratedRows).toEqual(preExistingUsers);

      // Create dependent rows pointing to the preserved migrated user ID.
      const migratedUser = preExistingUsers[0];
      const recordingId = randomUUID();
      const playlistId = randomUUID();
      const modelId = randomUUID();
      const requestId = randomUUID();
      const idempotencyKey = `migrated-req-${randomUUID()}`;

      await db.query(
        `INSERT INTO app.user_preferences ("userId", settings, "updatedAt")
         VALUES ($1, '{"theme":"dark"}'::jsonb, now())`,
        [migratedUser.id],
      );
      await db.query(
        `INSERT INTO app.user_favorite_recording (id, "userId", "recordingId")
         VALUES ($1, $2, $3)`,
        [randomUUID(), migratedUser.id, recordingId],
      );
      await db.query(
        `INSERT INTO app.playlist (id, "userId", name, "updatedAt")
         VALUES ($1, $2, 'Migrated Mix', now())`,
        [playlistId, migratedUser.id],
      );
      await db.query(
        `INSERT INTO app.recommendation_model (id, name, version)
         VALUES ($1, $2, '1.0')`,
        [modelId, `model-${modelId}`],
      );
      await db.query(
        `INSERT INTO app.recommendation_request (id, "userId", "modelId", status, "idempotencyKey")
         VALUES ($1, $2, $3, 'INSUFFICIENT_DATA', $4)`,
        [requestId, migratedUser.id, modelId, idempotencyKey],
      );

      const { rows: reqRows } = await db.query(
        `SELECT "userId", status, "idempotencyKey"
         FROM app.recommendation_request
         WHERE id = $1`,
        [requestId],
      );
      expect(reqRows).toEqual([
        {
          userId: migratedUser.id,
          status: "INSUFFICIENT_DATA",
          idempotencyKey,
        },
      ]);

      // Verify clerkId unique index (users_clerkId_key) remains active.
      const { rows: clerkIdxRows } = await db.query<{ indexname: string; indisunique: boolean }>(
        `SELECT idx.relname AS indexname, i.indisunique
         FROM pg_index i
         JOIN pg_class tbl ON tbl.oid = i.indrelid
         JOIN pg_namespace ns ON ns.oid = tbl.relnamespace
         JOIN pg_class idx ON idx.oid = i.indexrelid
         WHERE ns.nspname = 'app'
           AND tbl.relname = 'users'
           AND idx.relname = 'users_clerkId_key'`,
      );
      expect(clerkIdxRows).toEqual([{ indexname: "users_clerkId_key", indisunique: true }]);

      await expect(
        db.query(
          `INSERT INTO app.users (id, "clerkId", "clerkUpdatedAt", "updatedAt")
           VALUES ($1, $2, now(), now())`,
          [randomUUID(), migratedUser.clerkId],
        ),
      ).rejects.toMatchObject({ code: "23505", constraint: "users_clerkId_key" });
    } finally {
      await db.end();
    }
  }, 30_000);
});
