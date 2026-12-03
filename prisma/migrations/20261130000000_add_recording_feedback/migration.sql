BEGIN;

CREATE TABLE "app"."user_recording_feedback" (
    "userId" TEXT NOT NULL,
    "recordingId" UUID NOT NULL,
    "value" "app"."FeedbackValue",
    CONSTRAINT "user_recording_feedback_pkey" PRIMARY KEY ("userId", "recordingId"),
    CONSTRAINT "user_recording_feedback_userId_fkey"
        FOREIGN KEY ("userId") REFERENCES "app"."users"("id") ON DELETE CASCADE ON UPDATE CASCADE
);

CREATE INDEX "user_recording_feedback_userId_value_idx"
    ON "app"."user_recording_feedback"("userId", "value");

CREATE FUNCTION "app"."project_recording_feedback"() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO "app"."user_recording_feedback" ("userId", "recordingId", "value")
    SELECT NEW."userId", result."recordingId", (NEW."metadata"->>'value')::"app"."FeedbackValue"
    FROM "app"."recommendation_result" AS result
    WHERE result."id" = NEW."resultId" AND result."requestId" = NEW."requestId"
    ON CONFLICT ("userId", "recordingId") DO UPDATE SET "value" = EXCLUDED."value";
    RETURN NEW;
END;
$$;

-- Keep historical events and the current vote in the same transaction, including
-- writers that are still on the previous application release during deployment.
CREATE TRIGGER "project_recording_feedback"
AFTER INSERT ON "app"."recommendation_event"
FOR EACH ROW
WHEN (NEW."type" = 'FEEDBACK' AND NEW."resultId" IS NOT NULL
    AND NEW."metadata"->'value' IN ('"LIKE"'::jsonb, '"DISLIKE"'::jsonb, 'null'::jsonb))
EXECUTE FUNCTION "app"."project_recording_feedback"();

-- Include undo events. Timestamps on historical events have millisecond precision.
INSERT INTO "app"."user_recording_feedback" ("userId", "recordingId", "value")
SELECT DISTINCT ON (event."userId", result."recordingId")
    event."userId", result."recordingId", (event."metadata"->>'value')::"app"."FeedbackValue"
FROM "app"."recommendation_event" AS event
JOIN "app"."recommendation_result" AS result
    ON result."id" = event."resultId" AND result."requestId" = event."requestId"
WHERE event."type" = 'FEEDBACK'
    AND event."metadata"->'value' IN ('"LIKE"'::jsonb, '"DISLIKE"'::jsonb, 'null'::jsonb)
ORDER BY event."userId", result."recordingId", event."createdAt" DESC, event."id" DESC;

COMMIT;
