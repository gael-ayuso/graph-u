import { unstable_rethrow } from "next/navigation";
import {
  CatalogError,
  getCatalogRecordingDetail,
} from "@/lib/music-library/catalog";

const NO_STORE_HEADERS = { "Cache-Control": "no-store" };

export async function GET(
  _request: Request,
  context: { params: Promise<{ mbid: string }> }
) {
  try {
    const { mbid } = await context.params;
    const detail = await getCatalogRecordingDetail(mbid);
    return Response.json(detail, { headers: NO_STORE_HEADERS });
  } catch (error) {
    unstable_rethrow(error);
    if (error instanceof CatalogError) {
      return Response.json(
        { error: error.message, code: error.code },
        {
          status: error.status,
          headers:
            error.status === 503
              ? { ...NO_STORE_HEADERS, "Retry-After": "3" }
              : NO_STORE_HEADERS,
        }
      );
    }
    return Response.json(
      {
        error: "No se pudo consultar la grabación en este momento.",
        code: "CATALOG_UNAVAILABLE",
      },
      { status: 503, headers: { ...NO_STORE_HEADERS, "Retry-After": "3" } }
    );
  }
}
