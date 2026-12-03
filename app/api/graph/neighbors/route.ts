import { unstable_rethrow } from "next/navigation";
import { backendFetch, MusicBrainzError } from "@/lib/musicbrainz";
import { isValidMbid } from "@/lib/music-library/catalog";
import { isGraphExpansion } from "@/lib/relation-graph-state";

const headers = { "Cache-Control": "no-store" };

export async function GET(request: Request) {
  const params = new URL(request.url).searchParams;
  const type = params.get("type") ?? "";
  const mbid = params.get("mbid") ?? "";
  const version = params.get("version") ?? "";
  if (!["recording", "artist"].includes(type) || !isValidMbid(mbid) || !version || version.length > 100) {
    return Response.json({ error: "Solicitud de relaciones no válida.", code: "INVALID_GRAPH_REQUEST" }, { status: 400, headers });
  }
  try {
    const query = new URLSearchParams({ type, mbid, version });
    const data = await backendFetch<unknown>(`/api/graph/neighbors?${query}`, undefined, 15_000);
    // The service may resolve an old MBID to a canonical ID; validate the
    // response against that canonical source before passing it to the client.
    const source = data && typeof data === "object" && "node" in data ? data.node : null;
    if (typeof source !== "string" || !isGraphExpansion(data, version, source) || !source.startsWith(`${type}:`)) {
      return Response.json({ error: "El servicio devolvió relaciones incompatibles.", code: "INVALID_GRAPH_RESPONSE" }, { status: 502, headers });
    }
    return Response.json(data, { headers });
  } catch (error) {
    unstable_rethrow(error);
    if (error instanceof MusicBrainzError) {
      return Response.json({ error: error.message, code: error.code }, { status: error.status, headers });
    }
    return Response.json({ error: "No se pudieron consultar las relaciones.", code: "GRAPH_CATALOG_UNAVAILABLE" }, { status: 503, headers });
  }
}
