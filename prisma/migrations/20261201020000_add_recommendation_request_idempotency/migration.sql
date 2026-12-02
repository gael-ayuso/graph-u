-- AlterEnum
ALTER TYPE "app"."RecommendationStatus" ADD VALUE 'INSUFFICIENT_DATA';

-- AlterTable
ALTER TABLE "app"."recommendation_request" ADD COLUMN "idempotencyKey" VARCHAR(128);

-- CreateIndex
CREATE UNIQUE INDEX "recommendation_request_userId_idempotencyKey_key" ON "app"."recommendation_request"("userId", "idempotencyKey");

-- Domain constraint not expressible in the Prisma schema.
ALTER TABLE "app"."recommendation_request" ADD CONSTRAINT "recommendation_request_idempotency_key_not_blank" CHECK ("idempotencyKey" IS NULL OR length(btrim("idempotencyKey")) > 0);
