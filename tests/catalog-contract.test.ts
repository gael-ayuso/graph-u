import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  backendFetch,
  INTERNAL_AUTH_HEADER,
  MusicBrainzError,
} from "@/lib/musicbrainz";
import {
  CatalogError,
  getCatalogArtistDetail,
  getCatalogArtistSummary,
  getCatalogRecordingDetail,
  getCatalogRecordingSummary,
  searchCatalog,
} from "@/lib/music-library/catalog";
import { GET as searchRouteGET } from "@/app/api/catalog/search/route";
import { GET as recordingDetailGET } from "@/app/api/catalog/recordings/[mbid]/route";
import { GET as artistDetailGET } from "@/app/api/catalog/artists/[mbid]/route";
import { GET as albumDetailGET } from "@/app/api/catalog/albums/[mbid]/route";

const fetchMock = vi.fn();
vi.stubGlobal("fetch", fetchMock);

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const RECORDING_MBID = "11111111-2222-4333-8444-555555555555";
const ARTIST_MBID = "99999999-8888-4777-8666-555555555555";
const ARTIST_2_MBID = "88888888-7777-4666-8555-444444444444";
const RELEASE_MBID = "77777777-6666-4555-8444-333333333333";
const RELEASE_2_MBID = "77777777-6666-4555-8444-333333333334";
const RELEASE_GROUP_MBID = "66666666-5555-4444-8333-222222222222";

describe("Catalog contract (internal auth, error mapping, and Next.js BFF routes)", () => {
  const originalBackendUrl = process.env.BACKEND_URL;
  const originalInternalToken = process.env.GRAPHU_INTERNAL_API_TOKEN;

  beforeEach(() => {
    fetchMock.mockReset();
    process.env.BACKEND_URL = "http://127.0.0.1:8000";
    delete process.env.GRAPHU_INTERNAL_API_TOKEN;
  });

  afterEach(() => {
    fetchMock.mockReset();
    if (originalBackendUrl === undefined) {
      delete process.env.BACKEND_URL;
    } else {
      process.env.BACKEND_URL = originalBackendUrl;
    }
    if (originalInternalToken === undefined) {
      delete process.env.GRAPHU_INTERNAL_API_TOKEN;
    } else {
      process.env.GRAPHU_INTERNAL_API_TOKEN = originalInternalToken;
    }
  });

  describe("X-GraphU-Internal-Token propagation", () => {
    it("sends X-GraphU-Internal-Token from backendFetch and catalog client when configured", async () => {
      process.env.GRAPHU_INTERNAL_API_TOKEN = "  secret-token-graphu-01  ";

      fetchMock.mockResolvedValueOnce(jsonResponse({ ok: true }));
      await backendFetch("/health");
      const firstInit = fetchMock.mock.calls[0][1] as RequestInit;
      expect(firstInit.headers).toEqual({
        [INTERNAL_AUTH_HEADER]: "secret-token-graphu-01",
      });

      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          type: "recording",
          query: { q: "Reckoner", artist: "" },
          pagination: { limit: 20, offset: 0, count: 0, hasMore: false, nextOffset: null },
          source: "local_db",
          items: [],
        }),
      );
      await searchCatalog({ type: "recording", q: "Reckoner" });
      const secondInit = fetchMock.mock.calls[1][1] as RequestInit;
      expect(secondInit.headers).toEqual({
        [INTERNAL_AUTH_HEADER]: "secret-token-graphu-01",
      });
    });

    it("omits X-GraphU-Internal-Token when GRAPHU_INTERNAL_API_TOKEN is undefined or blank", async () => {
      delete process.env.GRAPHU_INTERNAL_API_TOKEN;
      fetchMock.mockResolvedValueOnce(jsonResponse({ ok: true }));
      await backendFetch("/health");
      expect((fetchMock.mock.calls[0][1] as RequestInit).headers).toBeUndefined();

      process.env.GRAPHU_INTERNAL_API_TOKEN = "   ";
      fetchMock.mockResolvedValueOnce(jsonResponse({ ok: true }));
      await backendFetch("/health");
      expect((fetchMock.mock.calls[1][1] as RequestInit).headers).toBeUndefined();
    });
  });

  describe("Safe error mapping", () => {
    it("maps internal 401 from backend to 503 CATALOG_UNAVAILABLE without leaking the token", async () => {
      const secretToken = "top-secret-token-999";
      process.env.GRAPHU_INTERNAL_API_TOKEN = secretToken;

      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          { detail: `Invalid token ${secretToken}`, code: "INVALID_INTERNAL_AUTH" },
          401,
        ),
      );
      const mbErr: unknown = await backendFetch("/api/catalog/search?q=Reckoner").catch((e: unknown) => e);
      expect(mbErr).toBeInstanceOf(MusicBrainzError);
      if (!(mbErr instanceof MusicBrainzError)) {
        expect.unreachable("Expected MusicBrainzError");
      }
      expect(mbErr).toMatchObject({ status: 503, code: "CATALOG_UNAVAILABLE" });
      expect(mbErr.message).not.toContain(secretToken);

      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          { detail: `Rejected ${secretToken}`, code: "INVALID_INTERNAL_AUTH" },
          401,
        ),
      );
      const catErr: unknown = await getCatalogRecordingDetail(RECORDING_MBID).catch((e: unknown) => e);
      expect(catErr).toBeInstanceOf(CatalogError);
      if (!(catErr instanceof CatalogError)) {
        expect.unreachable("Expected CatalogError");
      }
      expect(catErr).toMatchObject({ status: 503, code: "CATALOG_UNAVAILABLE" });
      expect(catErr.message).not.toContain(secretToken);
    });

    it("sanitizes 5xx backend errors (INTERNAL_AUTH_MISCONFIGURED and 500 internal details) without leaking details or tokens", async () => {
      const secretToken = "internal-token-do-not-leak-555";
      process.env.GRAPHU_INTERNAL_API_TOKEN = secretToken;

      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          {
            detail: `Missing GRAPHU_INTERNAL_API_TOKEN expected=${secretToken}`,
            code: "INTERNAL_AUTH_MISCONFIGURED",
          },
          503,
        ),
      );
      const misconfErr: unknown = await backendFetch("/api/catalog/search?q=Reckoner").catch((e: unknown) => e);
      expect(misconfErr).toBeInstanceOf(MusicBrainzError);
      if (!(misconfErr instanceof MusicBrainzError)) {
        expect.unreachable("Expected MusicBrainzError");
      }
      expect(misconfErr).toMatchObject({ status: 503, code: "CATALOG_UNAVAILABLE" });
      expect(misconfErr.message).not.toContain("GRAPHU_INTERNAL_API_TOKEN");
      expect(misconfErr.message).not.toContain(secretToken);

      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          {
            detail: `psycopg.OperationalError: password=${secretToken} host=10.0.0.4`,
          },
          500,
        ),
      );
      const serverErr: unknown = await backendFetch("/api/catalog/search?q=Reckoner").catch((e: unknown) => e);
      expect(serverErr).toBeInstanceOf(MusicBrainzError);
      if (!(serverErr instanceof MusicBrainzError)) {
        expect.unreachable("Expected MusicBrainzError");
      }
      expect(serverErr).toMatchObject({ status: 503, code: "CATALOG_UNAVAILABLE" });
      expect(serverErr.message).not.toContain("OperationalError");
      expect(serverErr.message).not.toContain("10.0.0.4");
      expect(serverErr.message).not.toContain(secretToken);
    });

    it("maps fetch TimeoutError and backend CATALOG_TIMEOUT to 503 CATALOG_TIMEOUT", async () => {
      const timeoutError = Object.assign(new Error("The operation timed out"), {
        name: "TimeoutError",
      });
      fetchMock.mockRejectedValueOnce(timeoutError);
      await expect(searchCatalog({ type: "recording", q: "Reckoner" })).rejects.toMatchObject({
        name: "CatalogError",
        status: 503,
        code: "CATALOG_TIMEOUT",
      });

      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          { detail: "Statement timeout on DB", code: "CATALOG_TIMEOUT" },
          503,
        ),
      );
      await expect(getCatalogRecordingDetail(RECORDING_MBID)).rejects.toMatchObject({
        name: "CatalogError",
        status: 503,
        code: "CATALOG_TIMEOUT",
      });
    });

    it("maps network ECONNREFUSED to 503 CATALOG_UNAVAILABLE without exposing network details", async () => {
      fetchMock.mockRejectedValueOnce(new Error("connect ECONNREFUSED 127.0.0.1:8000"));
      const mbErr: unknown = await backendFetch("/api/catalog/search?q=Reckoner").catch((e: unknown) => e);
      expect(mbErr).toBeInstanceOf(MusicBrainzError);
      if (!(mbErr instanceof MusicBrainzError)) {
        expect.unreachable("Expected MusicBrainzError");
      }
      expect(mbErr).toMatchObject({ status: 503, code: "CATALOG_UNAVAILABLE" });
      expect(mbErr.message).not.toContain("ECONNREFUSED");
      expect(mbErr.message).not.toContain("127.0.0.1:8000");

      fetchMock.mockRejectedValueOnce(new Error("connect ECONNREFUSED 10.0.0.9:8000"));
      const catErr: unknown = await searchCatalog({ type: "recording", q: "Reckoner" }).catch((e: unknown) => e);
      expect(catErr).toBeInstanceOf(CatalogError);
      if (!(catErr instanceof CatalogError)) {
        expect.unreachable("Expected CatalogError");
      }
      expect(catErr).toMatchObject({ status: 503, code: "CATALOG_UNAVAILABLE" });
      expect(catErr.message).not.toContain("ECONNREFUSED");
      expect(catErr.message).not.toContain("10.0.0.9");
    });
  });

  describe("Catalog client contracts (H2 pagination cap, H4 summaries, H7 artist cover fallback)", () => {
    it("H2: searchCatalog clamps pagination so nextOffset never exceeds 200 and hasMore becomes false", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          type: "recording",
          query: { q: "Reckoner", artist: "" },
          pagination: { limit: 20, offset: 190, count: 1, hasMore: true, nextOffset: 210 },
          source: "local_db",
          items: [
            {
              entityType: "recording",
              recordingMbid: RECORDING_MBID,
              title: "Reckoner",
              artistName: "Radiohead",
              artistMbid: ARTIST_MBID,
              durationMs: 290213,
              comment: null,
              releaseTitle: null,
              releaseMbid: null,
              releaseGroupMbid: null,
              coverReleaseMbid: null,
              coverReleaseGroupMbid: null,
            },
          ],
        }),
      );
      const clamped = await searchCatalog({ type: "recording", q: "Reckoner", limit: 20, offset: 190 });
      expect(clamped.pagination.hasMore).toBe(false);
      expect(clamped.pagination.nextOffset).toBeNull();

      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          type: "recording",
          query: { q: "Reckoner", artist: "" },
          pagination: { limit: 15, offset: 185, count: 1, hasMore: true, nextOffset: 200 },
          source: "local_db",
          items: [
            {
              entityType: "recording",
              recordingMbid: RECORDING_MBID,
              title: "Reckoner",
              artistName: "Radiohead",
              artistMbid: ARTIST_MBID,
              durationMs: 290213,
              comment: null,
              releaseTitle: null,
              releaseMbid: null,
              releaseGroupMbid: null,
              coverReleaseMbid: null,
              coverReleaseGroupMbid: null,
            },
          ],
        }),
      );
      const boundary = await searchCatalog({ type: "recording", q: "Reckoner", limit: 15, offset: 185 });
      expect(boundary.pagination.hasMore).toBe(true);
      expect(boundary.pagination.nextOffset).toBe(200);
    });

    it("H4: getCatalogRecordingSummary and getCatalogArtistSummary call lightweight /summary endpoints", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "recording",
          recordingMbid: RECORDING_MBID.toUpperCase(),
          title: "Reckoner",
          artistName: "Radiohead",
          artistMbid: ARTIST_MBID.toUpperCase(),
          durationMs: 290213,
          comment: null,
          releaseTitle: "In Rainbows",
          releaseMbid: RELEASE_MBID.toUpperCase(),
          releaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
          coverReleaseMbid: RELEASE_MBID.toUpperCase(),
          coverReleaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
          source: "local_db",
        }),
      );
      const recSummary = await getCatalogRecordingSummary(RECORDING_MBID.toUpperCase());
      expect(fetchMock.mock.calls[0][0]).toBe(
        `http://127.0.0.1:8000/api/catalog/recordings/${RECORDING_MBID}/summary`,
      );
      expect(recSummary).toMatchObject({
        entityType: "recording",
        recordingMbid: RECORDING_MBID,
        artistMbid: ARTIST_MBID,
        coverUrl: `/api/music/cover?type=release&mbid=${RELEASE_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      });

      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "artist",
          artistMbid: ARTIST_MBID.toUpperCase(),
          name: "Radiohead",
          sortName: "Radiohead",
          type: "Group",
          country: "GB",
          area: "United Kingdom",
          beginYear: 1985,
          endYear: null,
          ended: false,
          comment: null,
          coverReleaseMbid: RELEASE_MBID.toUpperCase(),
          coverReleaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
          source: "local_db",
        }),
      );
      const artSummary = await getCatalogArtistSummary(ARTIST_MBID.toUpperCase());
      expect(fetchMock.mock.calls[1][0]).toBe(
        `http://127.0.0.1:8000/api/catalog/artists/${ARTIST_MBID}/summary`,
      );
      expect(artSummary).toMatchObject({
        entityType: "artist",
        artistMbid: ARTIST_MBID,
        coverUrl: `/api/music/cover?type=artist&mbid=${ARTIST_MBID}&releaseMbid=${RELEASE_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      });
    });

    it("H7: builds artist coverUrl when only coverReleaseGroupMbid is present and returns null when both are null", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          type: "artist",
          query: { q: "Radiohead", artist: "" },
          pagination: { limit: 20, offset: 0, count: 2, hasMore: false, nextOffset: null },
          source: "public_api",
          items: [
            {
              entityType: "artist",
              artistMbid: ARTIST_MBID,
              name: "Radiohead",
              sortName: "Radiohead",
              type: "Group",
              country: "GB",
              area: "United Kingdom",
              beginYear: 1985,
              endYear: null,
              ended: false,
              comment: null,
              coverReleaseMbid: null,
              coverReleaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
            },
            {
              entityType: "artist",
              artistMbid: ARTIST_2_MBID,
              name: "Unknown Artist",
              sortName: "Unknown Artist",
              type: "Person",
              country: null,
              area: null,
              beginYear: null,
              endYear: null,
              ended: false,
              comment: null,
              coverReleaseMbid: null,
              coverReleaseGroupMbid: null,
            },
          ],
        }),
      );
      const searchRes = await searchCatalog({ type: "artist", q: "Radiohead" });
      expect(searchRes.items[0].coverUrl).toBe(
        `/api/music/cover?type=artist&mbid=${ARTIST_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      );
      expect(searchRes.items[1].coverUrl).toBeNull();

      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "artist",
          artistMbid: ARTIST_MBID,
          name: "Radiohead",
          sortName: "Radiohead",
          type: "Group",
          country: "GB",
          area: "United Kingdom",
          beginYear: 1985,
          endYear: null,
          ended: false,
          comment: null,
          coverReleaseMbid: null,
          coverReleaseGroupMbid: RELEASE_GROUP_MBID,
          source: "public_api",
        }),
      );
      const summary = await getCatalogArtistSummary(ARTIST_MBID);
      expect(summary.coverUrl).toBe(
        `/api/music/cover?type=artist&mbid=${ARTIST_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      );

      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "artist",
          artistMbid: ARTIST_MBID,
          name: "Radiohead",
          sortName: "Radiohead",
          type: "Group",
          country: "GB",
          area: "United Kingdom",
          beginYear: 1985,
          endYear: null,
          ended: false,
          comment: null,
          tags: [],
          albums: [],
          topRecordings: [],
          relations: [],
          coverReleaseMbid: null,
          coverReleaseGroupMbid: RELEASE_GROUP_MBID,
          source: "public_api",
        }),
      );
      const detail = await getCatalogArtistDetail(ARTIST_MBID);
      expect(detail.coverUrl).toBe(
        `/api/music/cover?type=artist&mbid=${ARTIST_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      );

      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "artist",
          artistMbid: ARTIST_2_MBID,
          name: "Unknown Artist",
          sortName: "Unknown Artist",
          type: "Person",
          country: null,
          area: null,
          beginYear: null,
          endYear: null,
          ended: false,
          comment: null,
          tags: [],
          albums: [],
          topRecordings: [],
          relations: [],
          coverReleaseMbid: null,
          coverReleaseGroupMbid: null,
          source: "public_api",
        }),
      );
      const detailNoCover = await getCatalogArtistDetail(ARTIST_2_MBID);
      expect(detailNoCover.coverUrl).toBeNull();
    });
  });

  describe("GET /api/catalog/search BFF route", () => {
    const callSearch = (queryString: string) =>
      searchRouteGET(new Request(`http://localhost/api/catalog/search?${queryString}`));

    it.each([
      ["type=release&q=In+Rainbows", "INVALID_ENTITY_TYPE"],
      ["type=recording&q=Reckoner&limit=0", "INVALID_QUERY"],
      ["type=recording&q=Reckoner&limit=51", "INVALID_QUERY"],
      ["type=recording&q=Reckoner&limit=abc", "INVALID_QUERY"],
      ["type=recording&q=Reckoner&offset=-1", "INVALID_QUERY"],
      ["type=recording&q=Reckoner&offset=201", "INVALID_QUERY"],
      ["type=recording&q=&artist=", "INVALID_QUERY"],
      ["type=recording&q=a", "INVALID_QUERY"],
      ["type=recording&artist=a", "INVALID_QUERY"],
      [`type=recording&q=${"x".repeat(151)}`, "INVALID_QUERY"],
      ["type=artist&q=a", "INVALID_QUERY"],
      ["type=artist&artist=Radiohead", "INVALID_QUERY"],
      ["type=album&q=a", "INVALID_QUERY"],
    ])("returns 400 with Cache-Control: no-store for invalid query (%s)", async (qs, expectedCode) => {
      const res = await callSearch(qs);
      expect(res.status).toBe(400);
      expect(res.headers.get("cache-control")).toBe("no-store");
      expect(await res.json()).toMatchObject({ code: expectedCode });
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it("returns 200 with Cache-Control: no-store and enriches coverUrl for recordings, artists, and release-group albums", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          type: "recording",
          query: { q: "Reckoner", artist: "Radiohead" },
          pagination: { limit: 10, offset: 0, count: 1, hasMore: false, nextOffset: null },
          source: "local_db",
          items: [
            {
              entityType: "recording",
              recordingMbid: RECORDING_MBID.toUpperCase(),
              title: "Reckoner",
              artistName: "Radiohead",
              artistMbid: ARTIST_MBID.toUpperCase(),
              durationMs: 290213,
              comment: null,
              releaseTitle: "In Rainbows",
              releaseMbid: RELEASE_MBID.toUpperCase(),
              releaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
              coverReleaseMbid: RELEASE_MBID.toUpperCase(),
              coverReleaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
            },
          ],
        }),
      );

      const recRes = await callSearch("type=recording&q=Reckoner&artist=Radiohead&limit=10");
      expect(recRes.status).toBe(200);
      expect(recRes.headers.get("cache-control")).toBe("no-store");
      const recBody = await recRes.json();
      expect(recBody.items[0].coverUrl).toBe(
        `/api/music/cover?type=release&mbid=${RELEASE_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      );

      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          type: "album",
          query: { q: "In Rainbows", artist: "" },
          pagination: { limit: 20, offset: 0, count: 1, hasMore: false, nextOffset: null },
          source: "local_db",
          items: [
            {
              entityType: "release-group",
              releaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
              title: "In Rainbows",
              artistName: "Radiohead",
              artistMbid: ARTIST_MBID,
              primaryType: "Album",
              secondaryTypes: [],
              firstReleaseDate: "2007-10-10",
              comment: null,
              representativeReleaseMbid: RELEASE_MBID.toUpperCase(),
              coverReleaseMbid: RELEASE_MBID.toUpperCase(),
              coverReleaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
            },
          ],
        }),
      );

      const albRes = await callSearch("type=album&q=In+Rainbows");
      expect(albRes.status).toBe(200);
      expect(albRes.headers.get("cache-control")).toBe("no-store");
      const albBody = await albRes.json();
      expect(albBody.items[0]).toMatchObject({
        entityType: "release-group",
        releaseGroupMbid: RELEASE_GROUP_MBID,
        representativeReleaseMbid: RELEASE_MBID,
        coverUrl: `/api/music/cover?type=release-group&mbid=${RELEASE_GROUP_MBID}&releaseMbid=${RELEASE_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      });
    });

    it("propagates 503 errors with Retry-After: 3 and Cache-Control: no-store", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({ detail: "Timeout", code: "CATALOG_TIMEOUT" }, 503),
      );
      const res = await callSearch("type=recording&q=Reckoner");
      expect(res.status).toBe(503);
      expect(res.headers.get("cache-control")).toBe("no-store");
      expect(res.headers.get("retry-after")).toBe("3");
      expect(await res.json()).toMatchObject({ code: "CATALOG_TIMEOUT" });
    });
  });

  describe("Detail BFF routes (/recordings/[mbid], /artists/[mbid], /albums/[mbid])", () => {
    it("rejects invalid MBIDs with 400 INVALID_MBID before calling backend", async () => {
      for (const handler of [recordingDetailGET, artistDetailGET, albumDetailGET]) {
        const res = await handler(new Request("http://localhost/api/catalog/test"), {
          params: Promise.resolve({ mbid: "not-a-valid-uuid" }),
        });
        expect(res.status).toBe(400);
        expect(res.headers.get("cache-control")).toBe("no-store");
        expect(await res.json()).toMatchObject({ code: "INVALID_MBID" });
      }
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it("returns enriched recording, artist, and album details with Cache-Control: no-store and release-group vs release distinction", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "recording",
          recordingMbid: RECORDING_MBID,
          title: "Reckoner",
          artistName: "Radiohead",
          artistMbid: ARTIST_MBID,
          artists: [{ artistMbid: ARTIST_MBID, name: "Radiohead", joinPhrase: "" }],
          durationMs: 290213,
          comment: null,
          isrc: ["GBAYE0700123"],
          tags: [{ name: "alternative rock", count: 15 }],
          releases: [
            {
              releaseMbid: RELEASE_MBID,
              releaseGroupMbid: RELEASE_GROUP_MBID,
              title: "In Rainbows",
              releaseGroupTitle: "In Rainbows",
              primaryType: "Album",
              status: "Official",
              date: "2007-10-10",
            },
          ],
          coverReleaseMbid: RELEASE_MBID,
          coverReleaseGroupMbid: RELEASE_GROUP_MBID,
          source: "local_db",
        }),
      );

      const recRes = await recordingDetailGET(
        new Request(`http://localhost/api/catalog/recordings/${RECORDING_MBID}`),
        { params: Promise.resolve({ mbid: RECORDING_MBID }) },
      );
      expect(recRes.status).toBe(200);
      expect(recRes.headers.get("cache-control")).toBe("no-store");
      expect(await recRes.json()).toMatchObject({
        entityType: "recording",
        recordingMbid: RECORDING_MBID,
        coverUrl: `/api/music/cover?type=release&mbid=${RELEASE_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      });

      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "artist",
          artistMbid: ARTIST_MBID,
          name: "Radiohead",
          sortName: "Radiohead",
          type: "Group",
          country: "GB",
          area: "United Kingdom",
          beginYear: 1985,
          endYear: null,
          ended: false,
          comment: null,
          tags: [{ name: "art rock", count: 30 }],
          albums: [
            {
              entityType: "release-group",
              releaseGroupMbid: RELEASE_GROUP_MBID,
              title: "In Rainbows",
              artistName: "Radiohead",
              artistMbid: ARTIST_MBID,
              primaryType: "Album",
              secondaryTypes: [],
              firstReleaseDate: "2007-10-10",
              comment: null,
              representativeReleaseMbid: RELEASE_MBID,
              coverReleaseMbid: RELEASE_MBID,
              coverReleaseGroupMbid: RELEASE_GROUP_MBID,
            },
          ],
          topRecordings: [
            {
              entityType: "recording",
              recordingMbid: RECORDING_MBID,
              title: "Reckoner",
              artistName: "Radiohead",
              artistMbid: ARTIST_MBID,
              durationMs: 290213,
              comment: null,
              releaseTitle: "In Rainbows",
              releaseMbid: RELEASE_MBID,
              releaseGroupMbid: RELEASE_GROUP_MBID,
              coverReleaseMbid: RELEASE_MBID,
              coverReleaseGroupMbid: RELEASE_GROUP_MBID,
            },
          ],
          relations: [
            {
              type: "member of band",
              direction: "backward",
              targetType: "artist",
              targetMbid: ARTIST_2_MBID,
              targetName: "Thom Yorke",
            },
          ],
          coverReleaseMbid: RELEASE_MBID,
          coverReleaseGroupMbid: RELEASE_GROUP_MBID,
          source: "local_db",
        }),
      );

      const artRes = await artistDetailGET(
        new Request(`http://localhost/api/catalog/artists/${ARTIST_MBID}`),
        { params: Promise.resolve({ mbid: ARTIST_MBID }) },
      );
      expect(artRes.status).toBe(200);
      expect(artRes.headers.get("cache-control")).toBe("no-store");
      const artBody = await artRes.json();
      expect(artBody.coverUrl).toBe(
        `/api/music/cover?type=artist&mbid=${ARTIST_MBID}&releaseMbid=${RELEASE_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      );
      expect(artBody.albums[0].coverUrl).toContain(`/api/music/cover?type=release-group&mbid=${RELEASE_GROUP_MBID}`);
      expect(artBody.topRecordings[0].coverUrl).toContain(`/api/music/cover?type=release&mbid=${RELEASE_MBID}`);

      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "release-group",
          releaseGroupMbid: RELEASE_GROUP_MBID,
          title: "In Rainbows",
          artistName: "Radiohead",
          artistMbid: ARTIST_MBID,
          artists: [{ artistMbid: ARTIST_MBID, name: "Radiohead", joinPhrase: "" }],
          primaryType: "Album",
          secondaryTypes: [],
          firstReleaseDate: "2007-10-10",
          comment: null,
          tags: [{ name: "alternative rock", count: 25 }],
          representativeRelease: {
            releaseMbid: RELEASE_MBID,
            title: "In Rainbows",
            status: "Official",
            date: "2007-10-10",
            country: "XW",
            trackCount: 10,
            comment: "Digital",
          },
          releases: [
            {
              releaseMbid: RELEASE_MBID,
              title: "In Rainbows",
              status: "Official",
              date: "2007-10-10",
              country: "XW",
              trackCount: 10,
              comment: "Digital",
            },
            {
              releaseMbid: RELEASE_2_MBID,
              title: "In Rainbows (CD)",
              status: "Official",
              date: "2007-12-31",
              country: "GB",
              trackCount: 10,
              comment: "CD",
            },
          ],
          tracks: [
            {
              recordingMbid: RECORDING_MBID,
              title: "Reckoner",
              artistName: "Radiohead",
              artistMbid: ARTIST_MBID,
              durationMs: 290213,
              discNumber: 1,
              position: 7,
              trackNumber: "7",
            },
          ],
          coverReleaseMbid: RELEASE_MBID,
          coverReleaseGroupMbid: RELEASE_GROUP_MBID,
          source: "local_db",
        }),
      );

      const albRes = await albumDetailGET(
        new Request(`http://localhost/api/catalog/albums/${RELEASE_GROUP_MBID}`),
        { params: Promise.resolve({ mbid: RELEASE_GROUP_MBID }) },
      );
      expect(albRes.status).toBe(200);
      expect(albRes.headers.get("cache-control")).toBe("no-store");
      const albBody = await albRes.json();
      expect(albBody.entityType).toBe("release-group");
      expect(albBody.releaseGroupMbid).toBe(RELEASE_GROUP_MBID);
      expect(albBody.representativeRelease.releaseMbid).toBe(RELEASE_MBID);
      expect(albBody.releases.map((r: { releaseMbid: string }) => r.releaseMbid)).toEqual([
        RELEASE_MBID,
        RELEASE_2_MBID,
      ]);
      expect(albBody.coverUrl).toBe(
        `/api/music/cover?type=release-group&mbid=${RELEASE_GROUP_MBID}&releaseMbid=${RELEASE_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      );
    });

    it("propagates 404 NOT_FOUND without Retry-After and 503 with Retry-After: 3 across detail routes", async () => {
      for (const [handler, mbid] of [
        [recordingDetailGET, RECORDING_MBID],
        [artistDetailGET, ARTIST_MBID],
        [albumDetailGET, RELEASE_GROUP_MBID],
      ] as const) {
        fetchMock.mockResolvedValueOnce(
          jsonResponse({ detail: "Not found", code: "NOT_FOUND" }, 404),
        );
        const notFoundRes = await handler(new Request("http://localhost/api/catalog/item"), {
          params: Promise.resolve({ mbid }),
        });
        expect(notFoundRes.status).toBe(404);
        expect(notFoundRes.headers.get("cache-control")).toBe("no-store");
        expect(notFoundRes.headers.get("retry-after")).toBeNull();
        expect(await notFoundRes.json()).toMatchObject({ code: "NOT_FOUND" });

        fetchMock.mockResolvedValueOnce(
          jsonResponse({ detail: "Service down", code: "CATALOG_UNAVAILABLE" }, 503),
        );
        const unavailableRes = await handler(new Request("http://localhost/api/catalog/item"), {
          params: Promise.resolve({ mbid }),
        });
        expect(unavailableRes.status).toBe(503);
        expect(unavailableRes.headers.get("cache-control")).toBe("no-store");
        expect(unavailableRes.headers.get("retry-after")).toBe("3");
        expect(await unavailableRes.json()).toMatchObject({ code: "CATALOG_UNAVAILABLE" });
      }
    });
  });
});
