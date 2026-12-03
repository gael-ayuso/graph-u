import { randomUUID } from "node:crypto";
import { Client } from "pg";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";

// Explicit opt-in; never write fixtures to DATABASE_URL.
const connectionString = process.env.TEST_DATABASE_URL;

describe.skipIf(!connectionString)("application schema against PostgreSQL", () => {
  const db = new Client({ connectionString });
  let userId: string;
  let otherUserId: string;
  let modelId: string;
  let requestId: string;
  let resultId: string;

  beforeAll(async () => { await db.connect(); });
  afterAll(async () => { await db.end(); });
  beforeEach(async () => {
    await db.query("BEGIN");
    userId = randomUUID();
    otherUserId = randomUUID();
    modelId = randomUUID();
    requestId = randomUUID();
    resultId = randomUUID();
    await db.query(`INSERT INTO app.users (id, "clerkId", "clerkUpdatedAt", "updatedAt")
      VALUES ($1, $1, now(), now()), ($2, $2, now(), now())`, [userId, otherUserId]);
    await db.query(`INSERT INTO app.recommendation_model (id, name, version)
      VALUES ($1, $2, '1')`, [modelId, modelId]);
    await db.query(`INSERT INTO app.recommendation_request (id, "userId", "modelId")
      VALUES ($1, $2, $3)`, [requestId, userId, modelId]);
    await db.query(`INSERT INTO app.recommendation_result (id, "requestId", "recordingId", rank, score)
      VALUES ($1, $2, $3, 1, 0.8)`, [resultId, requestId, randomUUID()]);
  });
  afterEach(async () => { await db.query("ROLLBACK"); });

  it("stores library data and a complete recommendation history", async () => {
    await db.query(`INSERT INTO app.user_preferences ("userId", "updatedAt") VALUES ($1, now())`, [userId]);
    await db.query(`INSERT INTO app.user_favorite_recording (id, "userId", "recordingId") VALUES ($1, $2, $3), ($4, $2, $5)`, [randomUUID(), userId, randomUUID(), randomUUID(), randomUUID()]);
    await db.query(`INSERT INTO app.user_favorite_artist (id, "userId", "artistId") VALUES ($1, $2, $3), ($4, $2, $5)`, [randomUUID(), userId, randomUUID(), randomUUID(), randomUUID()]);
    const playlistId = randomUUID();
    await db.query(`INSERT INTO app.playlist (id, "userId", name, "updatedAt") VALUES ($1, $2, 'Favorites', now())`, [playlistId, userId]);
    await db.query(`INSERT INTO app.playlist_track (id, "playlistId", "recordingId", position) VALUES ($1, $2, $3, 0)`, [randomUUID(), playlistId, randomUUID()]);
    await db.query(`INSERT INTO app.recommendation_seed ("requestId", "recordingId", position) VALUES ($1, $2, 0)`, [requestId, randomUUID()]);
    // Request-level events may omit a result.
    await db.query(`INSERT INTO app.recommendation_event (id, "userId", "requestId", type) VALUES ($1, $2, $3, 'view')`, [randomUUID(), userId, requestId]);
    await db.query(`INSERT INTO app.user_feedback (id, "userId", "requestId", "resultId", value, "updatedAt") VALUES ($1, $2, $3, $4, 'LIKE', now())`, [randomUUID(), userId, requestId, resultId]);
    await db.query(`INSERT INTO app.recommendation_evaluation (id, "requestId", metrics) VALUES ($1, $2, '{"precisionAt10":0.8}')`, [randomUUID(), requestId]);
    const { rows } = await db.query(`SELECT status FROM app.recommendation_request WHERE id = $1`, [requestId]);
    expect(rows[0].status).toBe("PENDING");
  });

  it("supports all RecommendationStatus values on insert and update", async () => {
    const statuses = ["PENDING", "COMPLETED", "INSUFFICIENT_DATA", "FAILED"] as const;
    const insertedIds: string[] = [];

    for (const status of statuses) {
      const id = randomUUID();
      insertedIds.push(id);
      await db.query(
        `INSERT INTO app.recommendation_request (id, "userId", "modelId", status) VALUES ($1, $2, $3, $4)`,
        [id, userId, modelId, status],
      );
    }

    const { rows: insertedRows } = await db.query(
      `SELECT id, status FROM app.recommendation_request WHERE id = ANY($1::text[])`,
      [insertedIds],
    );
    const insertedById = new Map(insertedRows.map((row) => [row.id, row.status]));
    statuses.forEach((status, index) => {
      expect(insertedById.get(insertedIds[index])).toBe(status);
    });

    for (const nextStatus of ["COMPLETED", "INSUFFICIENT_DATA", "FAILED", "PENDING"] as const) {
      await db.query(
        `UPDATE app.recommendation_request SET status = $1 WHERE id = $2`,
        [nextStatus, requestId],
      );
      const { rows } = await db.query(
        `SELECT status FROM app.recommendation_request WHERE id = $1`,
        [requestId],
      );
      expect(rows[0].status).toBe(nextStatus);
    }
  });

  it("enforces RecommendationRequest.idempotencyKey uniqueness, owner isolation, null compatibility, and non-blank check", async () => {
    // Multiple NULL idempotencyKey rows are allowed for the same user.
    const nullReqA = randomUUID();
    const nullReqB = randomUUID();
    await db.query(
      `INSERT INTO app.recommendation_request (id, "userId", "modelId", "idempotencyKey")
       VALUES ($1, $3, $4, NULL), ($2, $3, $4, NULL)`,
      [nullReqA, nullReqB, userId, modelId],
    );
    const { rows: nullRows } = await db.query(
      `SELECT count(*)::int AS count FROM app.recommendation_request WHERE "userId" = $1 AND "idempotencyKey" IS NULL`,
      [userId],
    );
    expect(nullRows[0].count).toBeGreaterThanOrEqual(3);

    // Non-null idempotencyKey must be unique per user, but another user may reuse the same key.
    const sharedKey = `req-key-${randomUUID()}`;
    await db.query(
      `INSERT INTO app.recommendation_request (id, "userId", "modelId", "idempotencyKey")
       VALUES ($1, $2, $3, $4)`,
      [randomUUID(), userId, modelId, sharedKey],
    );
    await db.query(
      `INSERT INTO app.recommendation_request (id, "userId", "modelId", "idempotencyKey")
       VALUES ($1, $2, $3, $4)`,
      [randomUUID(), otherUserId, modelId, sharedKey],
    );

    await db.query("SAVEPOINT dup_idempotency_key");
    await expect(
      db.query(
        `INSERT INTO app.recommendation_request (id, "userId", "modelId", "idempotencyKey")
         VALUES ($1, $2, $3, $4)`,
        [randomUUID(), userId, modelId, sharedKey],
      ),
    ).rejects.toMatchObject({ code: "23505" });
    await db.query("ROLLBACK TO SAVEPOINT dup_idempotency_key");

    // Empty or whitespace-only idempotencyKey values are rejected by check constraint.
    for (const blankKey of ["", "   "]) {
      await db.query("SAVEPOINT blank_idempotency_key");
      await expect(
        db.query(
          `INSERT INTO app.recommendation_request (id, "userId", "modelId", "idempotencyKey")
           VALUES ($1, $2, $3, $4)`,
          [randomUUID(), userId, modelId, blankKey],
        ),
      ).rejects.toMatchObject({ code: "23514" });
      await db.query("ROLLBACK TO SAVEPOINT blank_idempotency_key");
    }
  });

  it("rejects duplicate favorites for one user but permits another user", async () => {
    const recordingId = randomUUID();
    await db.query(`INSERT INTO app.user_favorite_recording (id, "userId", "recordingId") VALUES ($1, $3, $5), ($2, $4, $5)`, [randomUUID(), randomUUID(), userId, otherUserId, recordingId]);
    await expect(db.query(`INSERT INTO app.user_favorite_recording (id, "userId", "recordingId") VALUES ($1, $2, $3)`, [randomUUID(), userId, recordingId])).rejects.toMatchObject({ code: "23505" });
  });

  it("rejects duplicate favorite artists for one user but permits another user", async () => {
    const artistId = randomUUID();
    await db.query(
      `INSERT INTO app.user_favorite_artist (id, "userId", "artistId")
       VALUES ($1, $3, $5), ($2, $4, $5)`,
      [randomUUID(), randomUUID(), userId, otherUserId, artistId],
    );
    await expect(
      db.query(
        `INSERT INTO app.user_favorite_artist (id, "userId", "artistId") VALUES ($1, $2, $3)`,
        [randomUUID(), userId, artistId],
      ),
    ).rejects.toMatchObject({ code: "23505" });
  });

  it("rejects duplicate recordings within the same playlist but permits another playlist", async () => {
    const playlistA = randomUUID();
    const playlistB = randomUUID();
    const recordingId = randomUUID();
    await db.query(
      `INSERT INTO app.playlist (id, "userId", name, "updatedAt")
       VALUES ($1, $3, 'Mix A', now()), ($2, $3, 'Mix B', now())`,
      [playlistA, playlistB, userId],
    );
    await db.query(
      `INSERT INTO app.playlist_track (id, "playlistId", "recordingId", position)
       VALUES ($1, $3, $5, 0), ($2, $4, $5, 0)`,
      [randomUUID(), randomUUID(), playlistA, playlistB, recordingId],
    );
    await expect(
      db.query(
        `INSERT INTO app.playlist_track (id, "playlistId", "recordingId", position)
         VALUES ($1, $2, $3, 1)`,
        [randomUUID(), playlistA, recordingId],
      ),
    ).rejects.toMatchObject({ code: "23505" });
  });

  it("rejects feedback by a user who does not own the request", async () => {
    await expect(db.query(`INSERT INTO app.user_feedback (id, "userId", "requestId", "resultId", value, "updatedAt") VALUES ($1, $2, $3, $4, 'LIKE', now())`, [randomUUID(), otherUserId, requestId, resultId])).rejects.toMatchObject({ code: "23503" });
  });

  it("rejects a recommendation event created by another user on someone else's request", async () => {
    await expect(
      db.query(
        `INSERT INTO app.recommendation_event (id, "userId", "requestId", "resultId", type)
         VALUES ($1, $2, $3, $4, 'view')`,
        [randomUUID(), otherUserId, requestId, resultId],
      ),
    ).rejects.toMatchObject({ code: "23503" });
  });

  it("rejects an event attaching a result from a different request", async () => {
    const otherRequestId = randomUUID();
    await db.query(`INSERT INTO app.recommendation_request (id, "userId", "modelId") VALUES ($1, $2, $3)`, [otherRequestId, userId, modelId]);
    await expect(db.query(`INSERT INTO app.recommendation_event (id, "userId", "requestId", "resultId", type) VALUES ($1, $2, $3, $4, 'play')`, [randomUUID(), userId, otherRequestId, resultId])).rejects.toMatchObject({ code: "23503" });
  });

  it("rejects feedback attaching a result from a different request", async () => {
    const otherRequestId = randomUUID();
    await db.query(
      `INSERT INTO app.recommendation_request (id, "userId", "modelId") VALUES ($1, $2, $3)`,
      [otherRequestId, userId, modelId],
    );
    await expect(
      db.query(
        `INSERT INTO app.user_feedback (id, "userId", "requestId", "resultId", value, "updatedAt")
         VALUES ($1, $2, $3, $4, 'LIKE', now())`,
        [randomUUID(), userId, otherRequestId, resultId],
      ),
    ).rejects.toMatchObject({ code: "23503" });
  });

  it("rejects duplicate user feedback for the same (userId, resultId)", async () => {
    await db.query(
      `INSERT INTO app.user_feedback (id, "userId", "requestId", "resultId", value, "updatedAt")
       VALUES ($1, $2, $3, $4, 'LIKE', now())`,
      [randomUUID(), userId, requestId, resultId],
    );
    await expect(
      db.query(
        `INSERT INTO app.user_feedback (id, "userId", "requestId", "resultId", value, "updatedAt")
         VALUES ($1, $2, $3, $4, 'DISLIKE', now())`,
        [randomUUID(), userId, requestId, resultId],
      ),
    ).rejects.toMatchObject({ code: "23505" });
  });

  it("projects FEEDBACK events into user_recording_feedback via trigger and cascades on user deletion", async () => {
    const { rows: resultRows } = await db.query(
      `SELECT "recordingId" FROM app.recommendation_result WHERE id = $1`,
      [resultId],
    );
    const recordingId: string = resultRows[0].recordingId;

    await db.query(
      `INSERT INTO app.recommendation_event (id, "userId", "requestId", "resultId", type, metadata)
       VALUES ($1, $2, $3, $4, 'FEEDBACK', '{"value":"LIKE"}'::jsonb)`,
      [randomUUID(), userId, requestId, resultId],
    );
    let projected = await db.query(
      `SELECT value FROM app.user_recording_feedback WHERE "userId" = $1 AND "recordingId" = $2`,
      [userId, recordingId],
    );
    expect(projected.rows).toEqual([{ value: "LIKE" }]);

    await db.query(
      `INSERT INTO app.recommendation_event (id, "userId", "requestId", "resultId", type, metadata)
       VALUES ($1, $2, $3, $4, 'FEEDBACK', '{"value":"DISLIKE"}'::jsonb)`,
      [randomUUID(), userId, requestId, resultId],
    );
    projected = await db.query(
      `SELECT value FROM app.user_recording_feedback WHERE "userId" = $1 AND "recordingId" = $2`,
      [userId, recordingId],
    );
    expect(projected.rows).toEqual([{ value: "DISLIKE" }]);

    await db.query(
      `INSERT INTO app.recommendation_event (id, "userId", "requestId", "resultId", type, metadata)
       VALUES ($1, $2, $3, $4, 'FEEDBACK', '{"value":null}'::jsonb)`,
      [randomUUID(), userId, requestId, resultId],
    );
    projected = await db.query(
      `SELECT value FROM app.user_recording_feedback WHERE "userId" = $1 AND "recordingId" = $2`,
      [userId, recordingId],
    );
    expect(projected.rows).toEqual([{ value: null }]);

    await db.query(`DELETE FROM app.users WHERE id = $1`, [userId]);
    const remaining = await db.query(
      `SELECT count(*)::int AS count FROM app.user_recording_feedback WHERE "userId" = $1`,
      [userId],
    );
    expect(remaining.rows[0].count).toBe(0);
  });

  it("rejects negative positions and rolls back a failed reorder", async () => {
    const playlistId = randomUUID();
    await db.query(`INSERT INTO app.playlist (id, "userId", name, "updatedAt") VALUES ($1, $2, 'Favorites', now())`, [playlistId, userId]);
    const trackIds = [randomUUID(), randomUUID()];
    await db.query(`INSERT INTO app.playlist_track (id, "playlistId", "recordingId", position) VALUES ($1, $2, $3, 0), ($4, $2, $5, 1)`, [trackIds[0], playlistId, randomUUID(), trackIds[1], randomUUID()]);
    await db.query("SAVEPOINT reorder");
    await expect(db.query(`UPDATE app.playlist_track SET position = 1 WHERE id = $1`, [trackIds[0]])).rejects.toMatchObject({ code: "23505" });
    await db.query("ROLLBACK TO SAVEPOINT reorder");
    const { rows } = await db.query(`SELECT position FROM app.playlist_track WHERE "playlistId" = $1 ORDER BY position`, [playlistId]);
    expect(rows.map(row => row.position)).toEqual([0, 1]);
    await expect(db.query(`UPDATE app.playlist_track SET position = -1 WHERE id = $1`, [trackIds[0]])).rejects.toMatchObject({ code: "23514" });
  });

  it("allows an atomic successful playlist reorder", async () => {
    const playlistId = randomUUID();
    await db.query(`INSERT INTO app.playlist (id, "userId", name, "updatedAt") VALUES ($1, $2, 'Favorites', now())`, [playlistId, userId]);
    const trackIds = [randomUUID(), randomUUID()];
    await db.query(`INSERT INTO app.playlist_track (id, "playlistId", "recordingId", position) VALUES ($1, $3, $4, 0), ($2, $3, $5, 1)`, [trackIds[0], trackIds[1], playlistId, randomUUID(), randomUUID()]);

    await db.query("SAVEPOINT reorder_success");
    // Move both tracks out of the occupied range before assigning the swapped positions.
    await db.query(`UPDATE app.playlist_track SET position = position + 2 WHERE "playlistId" = $1`, [playlistId]);
    await db.query(`UPDATE app.playlist_track SET position = CASE id WHEN $1 THEN 1 ELSE 0 END WHERE "playlistId" = $2`, [trackIds[0], playlistId]);
    await db.query("RELEASE SAVEPOINT reorder_success");

    const { rows } = await db.query(`SELECT id, position FROM app.playlist_track WHERE "playlistId" = $1 ORDER BY position`, [playlistId]);
    expect(rows).toEqual([{ id: trackIds[1], position: 0 }, { id: trackIds[0], position: 1 }]);
  });

  it("cascades user data deletion and retains the shared model", async () => {
    await db.query(`INSERT INTO app.recommendation_event (id, "userId", "requestId", "resultId", type) VALUES ($1, $2, $3, $4, 'view')`, [randomUUID(), userId, requestId, resultId]);
    await db.query(`INSERT INTO app.user_feedback (id, "userId", "requestId", "resultId", value, "updatedAt") VALUES ($1, $2, $3, $4, 'DISLIKE', now())`, [randomUUID(), userId, requestId, resultId]);
    await db.query(`INSERT INTO app.recommendation_evaluation (id, "requestId", metrics) VALUES ($1, $2, '{}')`, [randomUUID(), requestId]);
    await db.query("DELETE FROM app.users WHERE id = $1", [userId]);
    for (const table of ["recommendation_request", "recommendation_result", "recommendation_event", "user_feedback", "recommendation_evaluation"]) {
      const column = table === "recommendation_request" ? "id" : '"requestId"';
      const { rows } = await db.query(`SELECT count(*)::int AS count FROM app.${table} WHERE ${column} = $1`, [requestId]);
      expect(rows[0].count).toBe(0);
    }
    expect((await db.query("SELECT id FROM app.recommendation_model WHERE id = $1", [modelId])).rows).toHaveLength(1);
  });
});
