import "server-only";

import type { Prisma } from "@/lib/generated/prisma/client";

/** Lock the active user before mutating their data, in the same transaction. */
export async function lockActiveUser(
  tx: Prisma.TransactionClient,
  userId: string,
): Promise<boolean> {
  const rows = await tx.$queryRaw<Array<{ id: string }>>`
    SELECT "id" FROM "app"."users"
    WHERE "id" = ${userId} AND "deletedAt" IS NULL
    FOR UPDATE
  `;
  return rows.length > 0;
}
