import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  CatalogError,
  isCatalogConfigured,
  isValidMbid,
  normalizeMbid,
  resolveArtistByMbid,
  resolveArtistCoverTarget,
  resolveRecordingByMbid,
  resolveRecordingCoverTarget,
  resolveReleaseGroupCoverTarget,
  searchCatalogArtists,
  searchCatalogRecordings,
} from "@/lib/music-library/catalog";

const fetchMock = vi.fn();
vi.stubGlobal("fetch", fetchMock);

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const RECORDING_MBID_UPPER = "  11111111-2222-4333-8444-555555555555  ";
const RECORDING_MBID = "11111111-2222-4333-8444-555555555555";
const CANONICAL_RECORDING_MBID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";
const ARTIST_MBID = "99999999-8888-4777-8666-555555555555";
const CANONICAL_ARTIST_MBID = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff";
const RELEASE_MBID = "77777777-6666-4555-8444-333333333333";
const RELEASE_GROUP_MBID = "66666666-5555-4444-8333-222222222222";

describe("lib/music-library/catalog (FastAPI-backed)", () => {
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

  describe("isValidMbid, normalizeMbid, isCatalogConfigured", () => {
    it("validates UUID MBIDs with optional surrounding whitespace and rejects invalid values", () => {
      expect(isValidMbid(RECORDING_MBID)).toBe(true);
      expect(isValidMbid(RECORDING_MBID_UPPER)).toBe(true);
      expect(isValidMbid("not-a-uuid")).toBe(false);
      expect(isValidMbid("11111111-2222-4333-8444-55555555555")).toBe(false);
      expect(isValidMbid("")).toBe(false);
      expect(isValidMbid(null as unknown as string)).toBe(false);
    });

    it("normalizes uppercase and padded MBIDs to lowercase and throws CatalogError 400 INVALID_MBID when invalid", () => {
      expect(normalizeMbid(RECORDING_MBID_UPPER)).toBe(RECORDING_MBID);

      for (const bad of ["invalid", "", "1234", null as unknown as string]) {
        try {
          normalizeMbid(bad);
          expect.unreachable("Expected normalizeMbid to throw");
        } catch (error) {
          expect(error).toBeInstanceOf(CatalogError);
          expect(error).toMatchObject({
            status: 400,
            code: "INVALID_MBID",
          });
        }
      }
    });

    it("reports whether BACKEND_URL enables the catalog service (empty disables without calling fetch)", async () => {
      expect(isCatalogConfigured()).toBe(true);

      delete process.env.BACKEND_URL;
      expect(isCatalogConfigured()).toBe(true);

      process.env.BACKEND_URL = "";
      expect(isCatalogConfigured()).toBe(false);
      await expect(resolveRecordingByMbid(RECORDING_MBID)).rejects.toMatchObject({
        name: "CatalogError",
        status: 503,
        code: "CATALOG_UNAVAILABLE",
      });
      expect(fetchMock).not.toHaveBeenCalled();

      process.env.BACKEND_URL = "   ";
      expect(isCatalogConfigured()).toBe(false);
    });
  });

  describe("resolveRecordingByMbid", () => {
    it("resolves a recording via lightweight FastAPI /summary, normalizes MBIDs, and maps legacy DTO", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "recording",
          recordingMbid: RECORDING_MBID.toUpperCase(),
          title: "Reckoner",
          artistName: "Radiohead",
          artistMbid: ARTIST_MBID.toUpperCase(),
          durationMs: 290000,
          comment: "",
          releaseTitle: null,
          releaseMbid: null,
          releaseGroupMbid: null,
          coverReleaseMbid: null,
          coverReleaseGroupMbid: null,
          source: "local_db",
        }),
      );

      const recording = await resolveRecordingByMbid(RECORDING_MBID_UPPER);

      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(fetchMock.mock.calls[0][0]).toBe(
        `http://127.0.0.1:8000/api/catalog/recordings/${RECORDING_MBID}/summary`,
      );
      expect(recording).toEqual({
        recordingMbid: RECORDING_MBID,
        title: "Reckoner",
        artistName: "Radiohead",
        artistMbid: ARTIST_MBID,
        durationMs: 290000,
        comment: null,
        coverReleaseMbid: null,
        coverReleaseGroupMbid: null,
        coverUrl: null,
      });
    });

    it("builds a proxy coverUrl when coverReleaseMbid or only coverReleaseGroupMbid is present", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "recording",
          recordingMbid: RECORDING_MBID,
          title: "Reckoner",
          artistName: "Radiohead",
          artistMbid: ARTIST_MBID,
          durationMs: 290000,
          comment: null,
          releaseTitle: "In Rainbows",
          releaseMbid: RELEASE_MBID,
          releaseGroupMbid: RELEASE_GROUP_MBID,
          coverReleaseMbid: RELEASE_MBID.toUpperCase(),
          coverReleaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
          source: "local_db",
        }),
      );

      const recording = await resolveRecordingByMbid(RECORDING_MBID);
      expect(recording).toEqual({
        recordingMbid: RECORDING_MBID,
        title: "Reckoner",
        artistName: "Radiohead",
        artistMbid: ARTIST_MBID,
        durationMs: 290000,
        comment: null,
        coverReleaseMbid: RELEASE_MBID,
        coverReleaseGroupMbid: RELEASE_GROUP_MBID,
        coverUrl: `/api/music/cover?type=release&mbid=${RELEASE_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      });

      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "recording",
          recordingMbid: RECORDING_MBID,
          title: "Reckoner",
          artistName: "Radiohead",
          artistMbid: ARTIST_MBID,
          durationMs: 290000,
          comment: null,
          releaseTitle: "In Rainbows",
          releaseMbid: null,
          releaseGroupMbid: RELEASE_GROUP_MBID,
          coverReleaseMbid: null,
          coverReleaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
          source: "public_api",
        }),
      );

      const rgOnlyRecording = await resolveRecordingByMbid(RECORDING_MBID);
      expect(rgOnlyRecording.coverReleaseMbid).toBeNull();
      expect(rgOnlyRecording.coverReleaseGroupMbid).toBe(RELEASE_GROUP_MBID);
      expect(rgOnlyRecording.coverUrl).toBe(
        `/api/music/cover?type=release-group&mbid=${RELEASE_GROUP_MBID}`,
      );
    });

    it("preserves canonical redirected MBID returned by FastAPI", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "recording",
          recordingMbid: CANONICAL_RECORDING_MBID.toUpperCase(),
          title: "Weird Fishes/Arpeggi",
          artistName: "Radiohead",
          artistMbid: null,
          durationMs: null,
          comment: "album version",
          releaseTitle: null,
          releaseMbid: null,
          releaseGroupMbid: null,
          coverReleaseMbid: null,
          coverReleaseGroupMbid: null,
          source: "local_db",
        }),
      );

      const recording = await resolveRecordingByMbid(RECORDING_MBID);
      expect(recording).toEqual({
        recordingMbid: CANONICAL_RECORDING_MBID,
        title: "Weird Fishes/Arpeggi",
        artistName: "Radiohead",
        artistMbid: null,
        durationMs: null,
        comment: "album version",
        coverReleaseMbid: null,
        coverReleaseGroupMbid: null,
        coverUrl: null,
      });
    });

    it("maps 404 NOT_FOUND, network failure 503 CATALOG_UNAVAILABLE, and timeout 503 CATALOG_TIMEOUT", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({ detail: "No existe", code: "NOT_FOUND" }, 404),
      );
      await expect(resolveRecordingByMbid(RECORDING_MBID)).rejects.toMatchObject({
        name: "CatalogError",
        status: 404,
        code: "NOT_FOUND",
      });

      fetchMock.mockRejectedValueOnce(new Error("connect ECONNREFUSED 127.0.0.1:8000"));
      await expect(resolveRecordingByMbid(RECORDING_MBID)).rejects.toMatchObject({
        name: "CatalogError",
        status: 503,
        code: "CATALOG_UNAVAILABLE",
      });

      fetchMock.mockResolvedValueOnce(
        jsonResponse({ detail: "Timeout", code: "CATALOG_TIMEOUT" }, 503),
      );
      await expect(resolveRecordingByMbid(RECORDING_MBID)).rejects.toMatchObject({
        name: "CatalogError",
        status: 503,
        code: "CATALOG_TIMEOUT",
      });
    });
  });

  describe("resolveArtistByMbid", () => {
    it("resolves a valid artist via /summary, normalizes redirected artistMbid, and builds coverUrl (including RG-only fallback)", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "artist",
          artistMbid: CANONICAL_ARTIST_MBID.toUpperCase(),
          name: "Radiohead",
          sortName: "Radiohead",
          type: "Group",
          country: "GB",
          area: "United Kingdom",
          beginYear: 1985,
          endYear: null,
          ended: false,
          comment: "UK rock band",
          coverReleaseMbid: RELEASE_MBID.toUpperCase(),
          coverReleaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
          source: "local_db",
        }),
      );

      const artist = await resolveArtistByMbid(`  ${ARTIST_MBID.toUpperCase()}  `);

      expect(fetchMock.mock.calls[0][0]).toBe(
        `http://127.0.0.1:8000/api/catalog/artists/${ARTIST_MBID}/summary`,
      );
      expect(artist).toEqual({
        artistMbid: CANONICAL_ARTIST_MBID,
        name: "Radiohead",
        sortName: "Radiohead",
        comment: "UK rock band",
        coverReleaseMbid: RELEASE_MBID,
        coverReleaseGroupMbid: RELEASE_GROUP_MBID,
        coverUrl: `/api/music/cover?type=artist&mbid=${CANONICAL_ARTIST_MBID}&releaseMbid=${RELEASE_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      });

      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          entityType: "artist",
          artistMbid: CANONICAL_ARTIST_MBID,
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
          source: "public_api",
        }),
      );

      const rgOnlyArtist = await resolveArtistByMbid(ARTIST_MBID);
      expect(rgOnlyArtist.coverReleaseMbid).toBeNull();
      expect(rgOnlyArtist.coverReleaseGroupMbid).toBe(RELEASE_GROUP_MBID);
      expect(rgOnlyArtist.coverUrl).toBe(
        `/api/music/cover?type=artist&mbid=${CANONICAL_ARTIST_MBID}&releaseGroupMbid=${RELEASE_GROUP_MBID}`,
      );
    });

    it("throws 404 NOT_FOUND, 503 CATALOG_UNAVAILABLE, and 503 CATALOG_TIMEOUT appropriately", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({ detail: "Not found", code: "NOT_FOUND" }, 404),
      );
      await expect(resolveArtistByMbid(ARTIST_MBID)).rejects.toMatchObject({
        name: "CatalogError",
        status: 404,
        code: "NOT_FOUND",
      });

      process.env.BACKEND_URL = "";
      await expect(resolveArtistByMbid(ARTIST_MBID)).rejects.toMatchObject({
        status: 503,
        code: "CATALOG_UNAVAILABLE",
      });
      expect(fetchMock).toHaveBeenCalledTimes(1);

      process.env.BACKEND_URL = "http://127.0.0.1:8000";
      fetchMock.mockRejectedValueOnce(
        Object.assign(new Error("timed out"), { name: "TimeoutError" }),
      );
      await expect(resolveArtistByMbid(ARTIST_MBID)).rejects.toMatchObject({
        status: 503,
        code: "CATALOG_TIMEOUT",
      });
    });
  });

  describe("searchCatalogRecordings", () => {
    it("returns [] without calling fetch when title and artist are empty", async () => {
      process.env.BACKEND_URL = "";

      await expect(searchCatalogRecordings("")).resolves.toEqual([]);
      await expect(searchCatalogRecordings("   ", "   ")).resolves.toEqual([]);
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it("searches via FastAPI, clamps limit between 1 and 50 (default 20), and maps legacy DTOs", async () => {
      fetchMock
        .mockResolvedValueOnce(
          jsonResponse({
            type: "recording",
            query: { q: "Reckoner", artist: "Radiohead" },
            pagination: { limit: 50, offset: 0, count: 1, hasMore: false, nextOffset: null },
            source: "local_db",
            items: [
              {
                entityType: "recording",
                recordingMbid: RECORDING_MBID.toUpperCase(),
                title: "Reckoner",
                artistName: "Radiohead",
                artistMbid: ARTIST_MBID.toUpperCase(),
                durationMs: 290000,
                comment: null,
                releaseTitle: "In Rainbows",
                releaseMbid: RELEASE_MBID,
                releaseGroupMbid: RELEASE_GROUP_MBID,
                coverReleaseMbid: null,
                coverReleaseGroupMbid: null,
              },
            ],
          }),
        )
        .mockResolvedValueOnce(
          jsonResponse({
            type: "recording",
            query: { q: "Reckoner", artist: "" },
            pagination: { limit: 1, offset: 0, count: 0, hasMore: false, nextOffset: null },
            source: "local_db",
            items: [],
          }),
        )
        .mockResolvedValueOnce(
          jsonResponse({
            type: "recording",
            query: { q: "Reckoner", artist: "" },
            pagination: { limit: 20, offset: 0, count: 0, hasMore: false, nextOffset: null },
            source: "local_db",
            items: [],
          }),
        );

      const results = await searchCatalogRecordings("  Reckoner  ", "  Radiohead  ", 999);
      expect(results).toEqual([
        {
          recordingMbid: RECORDING_MBID,
          title: "Reckoner",
          artistName: "Radiohead",
          artistMbid: ARTIST_MBID,
          durationMs: 290000,
          comment: null,
          coverReleaseMbid: null,
          coverReleaseGroupMbid: null,
          coverUrl: null,
        },
      ]);

      const url1 = new URL(fetchMock.mock.calls[0][0] as string);
      expect(url1.pathname).toBe("/api/catalog/search");
      expect(url1.searchParams.get("type")).toBe("recording");
      expect(url1.searchParams.get("q")).toBe("Reckoner");
      expect(url1.searchParams.get("artist")).toBe("Radiohead");
      expect(url1.searchParams.get("limit")).toBe("50");
      expect(url1.searchParams.get("offset")).toBe("0");

      await searchCatalogRecordings("Reckoner", undefined, 0);
      expect(new URL(fetchMock.mock.calls[1][0] as string).searchParams.get("limit")).toBe("1");

      await searchCatalogRecordings("Reckoner", undefined, Number.NaN);
      expect(new URL(fetchMock.mock.calls[2][0] as string).searchParams.get("limit")).toBe("20");
    });

    it("throws CatalogError 503 when FastAPI search fails", async () => {
      fetchMock.mockRejectedValueOnce(new Error("socket hang up"));

      await expect(searchCatalogRecordings("Reckoner")).rejects.toMatchObject({
        name: "CatalogError",
        status: 503,
        code: "CATALOG_UNAVAILABLE",
      });
    });
  });

  describe("searchCatalogArtists", () => {
    it("returns [] without calling fetch when query is empty or whitespace", async () => {
      process.env.BACKEND_URL = "";

      await expect(searchCatalogArtists("")).resolves.toEqual([]);
      await expect(searchCatalogArtists("   ")).resolves.toEqual([]);
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it("searches artists via FastAPI, clamps limit, and maps legacy DTOs", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          type: "artist",
          query: { q: "Radiohead", artist: "" },
          pagination: { limit: 50, offset: 0, count: 1, hasMore: false, nextOffset: null },
          source: "local_db",
          items: [
            {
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
              coverReleaseMbid: null,
              coverReleaseGroupMbid: null,
            },
          ],
        }),
      );

      const results = await searchCatalogArtists("  Radiohead  ", 120);

      const url = new URL(fetchMock.mock.calls[0][0] as string);
      expect(url.pathname).toBe("/api/catalog/search");
      expect(url.searchParams.get("type")).toBe("artist");
      expect(url.searchParams.get("q")).toBe("Radiohead");
      expect(url.searchParams.get("limit")).toBe("50");
      expect(results).toEqual([
        {
          artistMbid: ARTIST_MBID,
          name: "Radiohead",
          sortName: "Radiohead",
          comment: null,
          coverReleaseMbid: null,
          coverReleaseGroupMbid: null,
          coverUrl: null,
        },
      ]);
    });

    it("throws CatalogError 503 when FastAPI artist search fails", async () => {
      fetchMock.mockRejectedValueOnce(new Error("connection terminated"));

      await expect(searchCatalogArtists("Radiohead")).rejects.toMatchObject({
        name: "CatalogError",
        status: 503,
        code: "CATALOG_UNAVAILABLE",
      });
    });
  });

  describe("cover target resolvers", () => {
    it("resolves recording, artist, and release-group cover targets via FastAPI", async () => {
      fetchMock
        .mockResolvedValueOnce(
          jsonResponse({
            releaseMbid: RELEASE_MBID.toUpperCase(),
            releaseGroupMbid: RELEASE_GROUP_MBID.toUpperCase(),
          }),
        )
        .mockResolvedValueOnce(
          jsonResponse({
            releaseMbid: RELEASE_MBID.toUpperCase(),
            releaseGroupMbid: null,
          }),
        )
        .mockResolvedValueOnce(
          jsonResponse({
            releaseMbid: null,
            releaseGroupMbid: null,
          }),
        );

      await expect(resolveRecordingCoverTarget(RECORDING_MBID_UPPER)).resolves.toEqual({
        releaseMbid: RELEASE_MBID,
        releaseGroupMbid: RELEASE_GROUP_MBID,
      });
      expect(fetchMock.mock.calls[0][0]).toBe(
        `http://127.0.0.1:8000/api/catalog/covers/recording/${RECORDING_MBID}`,
      );

      await expect(resolveArtistCoverTarget(ARTIST_MBID.toUpperCase())).resolves.toEqual({
        releaseMbid: RELEASE_MBID,
        releaseGroupMbid: null,
      });
      expect(fetchMock.mock.calls[1][0]).toBe(
        `http://127.0.0.1:8000/api/catalog/covers/artist/${ARTIST_MBID}`,
      );

      await expect(resolveReleaseGroupCoverTarget(RELEASE_GROUP_MBID.toUpperCase())).resolves.toEqual({
        releaseMbid: null,
        releaseGroupMbid: RELEASE_GROUP_MBID,
      });
      expect(fetchMock.mock.calls[2][0]).toBe(
        `http://127.0.0.1:8000/api/catalog/covers/release-group/${RELEASE_GROUP_MBID}`,
      );
    });

    it("rejects invalid MBIDs with 400 INVALID_MBID without calling fetch", async () => {
      await expect(resolveRecordingCoverTarget("bad-mbid")).rejects.toMatchObject({
        name: "CatalogError",
        status: 400,
        code: "INVALID_MBID",
      });
      await expect(resolveArtistCoverTarget("bad-mbid")).rejects.toMatchObject({
        name: "CatalogError",
        status: 400,
        code: "INVALID_MBID",
      });
      await expect(resolveReleaseGroupCoverTarget("bad-mbid")).rejects.toMatchObject({
        name: "CatalogError",
        status: 400,
        code: "INVALID_MBID",
      });
      expect(fetchMock).not.toHaveBeenCalled();
    });
  });
});
