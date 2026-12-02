import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { QueryClient, QueryObserver } from "@tanstack/query-core";
import {
  findHostNodes,
  findButtons,
  clickButton,
  deferred,
  getTextContent,
  jsonResponse,
  reactTestRuntime,
  type VElement,
} from "./helpers/recommendation-library-harness";

vi.mock("react", async () => {
  const { reactTestRuntime: runtime } = await import(
    "./helpers/recommendation-library-harness"
  );
  return { ...runtime.reactMock, default: runtime.reactMock };
});

vi.mock("react/jsx-runtime", async () => {
  const { reactTestRuntime: runtime } = await import(
    "./helpers/recommendation-library-harness"
  );
  return runtime.jsxRuntimeMock;
});

vi.mock("react/jsx-dev-runtime", async () => {
  const { reactTestRuntime: runtime } = await import(
    "./helpers/recommendation-library-harness"
  );
  return runtime.jsxRuntimeMock;
});

const { useUserMock, usePathnameMock, useParamsMock } = vi.hoisted(() => ({
  useUserMock: vi.fn(), usePathnameMock: vi.fn(), useParamsMock: vi.fn(),
}));
const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });

vi.mock("next/link", async () => {
  const { jsxElement: createJsx } = await import(
    "./helpers/recommendation-library-harness"
  );
  return {
    default: ({
      href,
      children,
      ...rest
    }: {
      href: string;
      children?: ReactNode;
      [key: string]: unknown;
    }) => createJsx("a", { href, ...rest, children }),
  };
});

vi.mock("next/navigation", () => ({
  usePathname: usePathnameMock,
  useParams: useParamsMock,
}));

vi.mock("@clerk/nextjs", async () => {
  const { jsxElement: createJsx } = await import(
    "./helpers/recommendation-library-harness"
  );
  return {
    useUser: useUserMock,
    UserButton: () => createJsx("div", { "data-testid": "clerk-user-button" }),
  };
});

vi.mock("@tanstack/react-query", async () => {
  const { reactTestRuntime: runtime } = await import(
    "./helpers/recommendation-library-harness"
  );
  const { useEffect, useRef, useState } = runtime.reactMock;

  return {
    useQueryClient: () => queryClient,
    useQuery: <TData,>(options: { queryKey: readonly unknown[]; queryFn: (context: { signal: AbortSignal }) => Promise<TData>; enabled?: boolean; initialData?: TData }) => {
      const queryFnRef = useRef(options.queryFn);
      queryFnRef.current = options.queryFn;
      const observerRef = useRef<QueryObserver<TData> | null>(null);
      if (!observerRef.current) observerRef.current = new QueryObserver<TData>(queryClient, {
        queryKey: options.queryKey, queryFn: ({ signal }) => queryFnRef.current({ signal }), enabled: options.enabled, initialData: options.initialData, retry: false,
      });
      const observer = observerRef.current;
      const [, setTick] = useState(0);
      useEffect(() => observer.subscribe(() => setTick((tick) => tick + 1)), [observer]);
      const result = observer.getCurrentResult();
      return { ...result, refetch: () => observer.refetch() };
    },
    useMutation: <TData, TError extends Error, TVariables, TContext>(options: {
      mutationFn: (variables: TVariables) => Promise<TData>;
      onMutate?: (variables: TVariables) => Promise<TContext> | TContext;
      onSuccess?: (data: TData, variables: TVariables, context: TContext | undefined) => unknown;
      onError?: (error: TError, variables: TVariables, context: TContext | undefined) => unknown;
      onSettled?: (
        data: TData | undefined,
        error: TError | null,
        variables: TVariables,
        context: TContext | undefined,
      ) => unknown;
    }) => {
      const [state, setState] = useState<{
        isPending: boolean;
        isError: boolean;
        error: unknown;
      }>({ isPending: false, isError: false, error: null });

      const mutate = (variables: TVariables) => {
        setState({ isPending: true, isError: false, error: null });
        void (async () => {
          let context: TContext | undefined;
          try {
            if (options.onMutate) {
              context = await options.onMutate(variables);
            }
            const data = await options.mutationFn(variables);
            await options.onSuccess?.(data, variables, context);
            await options.onSettled?.(data, null, variables, context);
            setState({ isPending: false, isError: false, error: null });
          } catch (error) {
            await options.onError?.(error as TError, variables, context);
            await options.onSettled?.(undefined, error as TError, variables, context);
            setState({ isPending: false, isError: true, error });
          }
        })();
      };

      return {
        mutate,
        isPending: state.isPending,
        isError: state.isError,
        error: state.error,
      };
    },
  };
});

import PlaylistDetailPage from "@/app/playlists/[id]/page";

const PLAYLIST_ID_1 = "11111111-2222-4333-8444-555555555555";
const TRACK_ID_1 = "aaaaaaaa-1111-4111-8111-111111111111";
const RECORDING_ID_1 = "dddddddd-4444-4444-8444-444444444444";

async function mountApp(node: ReactNode) {
  await reactTestRuntime.mount(node as unknown as VElement);
}


describe("playlist races with real QueryClient", () => {
  beforeEach(() => {
    queryClient.clear();
    usePathnameMock.mockReturnValue(`/playlists/${PLAYLIST_ID_1}`);
    useParamsMock.mockReturnValue({ id: PLAYLIST_ID_1 });
    useUserMock.mockReturnValue({ isLoaded: true, isSignedIn: true, user: { id: "clerk_user_1" } });
  });
  afterEach(() => { reactTestRuntime.unmount(); queryClient.clear(); vi.unstubAllGlobals(); vi.clearAllMocks(); });

  it("blocks a v1 edit draft after both queries refetch v2", async () => {
    let version = 1;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === "PATCH") throw new Error("stale draft was submitted");
      if (url.includes("/tracks?")) return jsonResponse({ playlistVersion: version, items: [], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: version === 1 ? "Original" : "Remote", description: null, version } });
    });
    vi.stubGlobal("fetch", fetchMock);
    await mountApp(<PlaylistDetailPage />);
    let tree = reactTestRuntime.getTree();
    clickButton(findButtons(tree, "Editar nombre")[0]);
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    const input = findHostNodes(tree, (node) => node.tag === "input" && node.props.id === "editName")[0];
    (input.props.onChange as (event: { target: { value: string } }) => void)({ target: { value: "My stale draft" } });
    await reactTestRuntime.flush();
    version = 2;
    await queryClient.invalidateQueries({ queryKey: ["playlist-detail", "clerk_user_1", PLAYLIST_ID_1] });
    await queryClient.invalidateQueries({ queryKey: ["playlist-tracks", "clerk_user_1", PLAYLIST_ID_1] });
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    expect(findButtons(tree, "Guardar cambios")[0].props.disabled).toBe(true);
    expect(getTextContent(tree)).toContain("Recargar lista");
    const form = findHostNodes(tree, (node) => node.tag === "form")[0];
    (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
    await reactTestRuntime.flush();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "PATCH")).toBe(false);
  });

  it("discards a v1 tracks GET in flight after PATCH and refetches v2", async () => {
    const oldFetch = deferred<Response>();
    const pendingPatch = deferred<Response>();
    let trackCalls = 0;
    let version = 1;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === "PATCH") return pendingPatch.promise;
      if (url.includes("/tracks?")) {
        trackCalls += 1;
        if (trackCalls === 2) return oldFetch.promise;
        return jsonResponse({ playlistVersion: version, items: [{ id: TRACK_ID_1, playlistId: PLAYLIST_ID_1, recordingId: RECORDING_ID_1, title: version === 1 ? "Old track" : "Fresh track", artistName: "Artist", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      }
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Lista", description: null, version } });
    });
    vi.stubGlobal("fetch", fetchMock);
    await mountApp(<PlaylistDetailPage />);
    clickButton(findButtons(reactTestRuntime.getTree(), "Editar nombre")[0]);
    await reactTestRuntime.flush();
    void queryClient.invalidateQueries({ queryKey: ["playlist-tracks", "clerk_user_1", PLAYLIST_ID_1] });
    await reactTestRuntime.flush();
    expect(trackCalls).toBe(2);
    const tree = reactTestRuntime.getTree();
    const form = findHostNodes(tree, (node) => node.tag === "form")[0];
    (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
    await reactTestRuntime.flush();
    version = 2;
    pendingPatch.resolve(jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Lista", description: null, version: 2 } }));
    await reactTestRuntime.flush();
    expect(trackCalls).toBeGreaterThanOrEqual(3);
    oldFetch.resolve(jsonResponse({ playlistVersion: 1, items: [{ id: TRACK_ID_1, playlistId: PLAYLIST_ID_1, recordingId: RECORDING_ID_1, title: "Stale track", artistName: "Artist", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } }));
    await reactTestRuntime.flush();
    const snapshot = queryClient.getQueryData<{ version: number; items: Array<{ title: string }> }>(["playlist-tracks", "clerk_user_1", PLAYLIST_ID_1]);
    expect(snapshot).toMatchObject({ version: 2, items: [{ title: "Fresh track" }] });
  });

  it.each([
    ["patch", 401, "tracks"], ["patch", 404, "tracks"], ["reorder", 401, "tracks"], ["reorder", 404, "tracks"],
    ["patch", 401, "detail"], ["patch", 404, "detail"], ["reorder", 401, "detail"], ["reorder", 404, "detail"],
  ] as const)("keeps GET access failure after late %s success (%s, %s)", async (operation, status, rejectedQuery) => {
    const pending = deferred<Response>();
    let accessDenied = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === "PATCH" || init?.method === "PUT") return pending.promise;
      if (url.includes("/tracks?")) {
        if (accessDenied && rejectedQuery === "tracks") return jsonResponse({ error: "Denied" }, status);
        return jsonResponse({ playlistVersion: 1, items: [
          { id: "track-a", playlistId: PLAYLIST_ID_1, recordingId: "recording-a", title: "Private First", artistName: "Artist", position: 0 },
          { id: "track-b", playlistId: PLAYLIST_ID_1, recordingId: "recording-b", title: "Private Second", artistName: "Artist", position: 1 },
        ], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      }
      if (accessDenied && rejectedQuery === "detail") return jsonResponse({ error: "Denied" }, status);
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Private List", description: null, version: 1 } });
    });
    vi.stubGlobal("fetch", fetchMock);
    await mountApp(<PlaylistDetailPage />);
    let tree = reactTestRuntime.getTree();
    if (operation === "patch") {
      clickButton(findButtons(tree, "Editar nombre")[0]);
      await reactTestRuntime.flush();
      tree = reactTestRuntime.getTree();
      const form = findHostNodes(tree, (node) => node.tag === "form")[0];
      (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
    } else clickButton(findButtons(tree, "Bajar Private First")[0]);
    await reactTestRuntime.flush();
    accessDenied = true;
    await queryClient.invalidateQueries({ queryKey: [rejectedQuery === "tracks" ? "playlist-tracks" : "playlist-detail", "clerk_user_1", PLAYLIST_ID_1] });
    await reactTestRuntime.flush();
    expect(getTextContent(reactTestRuntime.getTree())).not.toContain("Private First");
    pending.resolve(operation === "patch"
      ? jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Private List", description: null, version: 2 } })
      : jsonResponse({ ok: true, version: 2, trackIds: ["track-b", "track-a"] }));
    await reactTestRuntime.flush();
    const text = getTextContent(reactTestRuntime.getTree());
    expect(text).not.toContain("Private First");
    expect(text).toContain(status === 401 ? "expir\u00f3" : "No encontramos esta playlist");
  });

  it.each([
    ["patch", 401], ["patch", 404], ["reorder", 401], ["reorder", 404], ["remove", 401], ["add", 401],
  ] as const)("hides private tracks on %s mutation status %s", async (operation, status) => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method && init.method !== "GET") return jsonResponse({ error: "Denied" }, status);
      if (url.startsWith("/api/music/search?")) return jsonResponse({ songs: [{ id: "recording-c", title: "Third", artist: "Artist", release: null, duration: null, comment: null }] });
      if (url.includes("/tracks?")) return jsonResponse({ playlistVersion: 1, items: [
        { id: "track-a", playlistId: PLAYLIST_ID_1, recordingId: "recording-a", title: "Private First", artistName: "Artist", position: 0 },
        { id: "track-b", playlistId: PLAYLIST_ID_1, recordingId: "recording-b", title: "Private Second", artistName: "Artist", position: 1 },
      ], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Private List", description: null, version: 1 } });
    });
    vi.stubGlobal("fetch", fetchMock);
    await mountApp(<PlaylistDetailPage />);
    let tree = reactTestRuntime.getTree();
    if (operation === "patch") {
      clickButton(findButtons(tree, "Editar nombre")[0]);
      await reactTestRuntime.flush();
      const form = findHostNodes(reactTestRuntime.getTree(), (node) => node.tag === "form")[0];
      (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
    } else if (operation === "reorder") clickButton(findButtons(tree, "Bajar Private First")[0]);
    else if (operation === "remove") clickButton(findButtons(tree, "Quitar Private First de la playlist")[0]);
    else {
      clickButton(findButtons(tree, "+ Agregar canciones")[0]);
      await reactTestRuntime.flush();
      tree = reactTestRuntime.getTree();
      const input = findHostNodes(tree, (node) => node.tag === "input" && node.props.id === "catalogSongQuery")[0];
      (input.props.onChange as (event: { target: { value: string } }) => void)({ target: { value: "Third" } });
      await reactTestRuntime.flush();
      const form = findHostNodes(reactTestRuntime.getTree(), (node) => node.tag === "form")[0];
      (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
      await reactTestRuntime.flush();
      clickButton(findButtons(reactTestRuntime.getTree(), "Agregar Third")[0]);
    }
    await reactTestRuntime.flush();
    const text = getTextContent(reactTestRuntime.getTree());
    expect(text).not.toContain("Private First");
    expect(text).toContain(status === 401 ? "Denied" : "No encontramos esta playlist");
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method && init.method !== "GET")).toHaveLength(1);
  });

  it.each(["remove", "add"])("keeps the playlist visible on a track or catalog 404 during %s", async (operation) => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method && init.method !== "GET") return jsonResponse({ error: "Track unavailable", code: "NOT_FOUND" }, 404);
      if (url.startsWith("/api/music/search?")) return jsonResponse({ songs: [{ id: "recording-c", title: "Third", artist: "Artist", release: null, duration: null, comment: null }] });
      if (url.includes("/tracks?")) return jsonResponse({ playlistVersion: 1, items: [{ id: "track-a", playlistId: PLAYLIST_ID_1, recordingId: "recording-a", title: "Private First", artistName: "Artist", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Private List", description: null, version: 1 } });
    }));
    await mountApp(<PlaylistDetailPage />);
    let tree = reactTestRuntime.getTree();
    if (operation === "remove") clickButton(findButtons(tree, "Quitar Private First de la playlist")[0]);
    else {
      clickButton(findButtons(tree, "+ Agregar canciones")[0]);
      await reactTestRuntime.flush();
      tree = reactTestRuntime.getTree();
      const input = findHostNodes(tree, (node) => node.tag === "input" && node.props.id === "catalogSongQuery")[0];
      (input.props.onChange as (event: { target: { value: string } }) => void)({ target: { value: "Third" } });
      await reactTestRuntime.flush();
      const form = findHostNodes(reactTestRuntime.getTree(), (node) => node.tag === "form")[0];
      (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
      await reactTestRuntime.flush();
      clickButton(findButtons(reactTestRuntime.getTree(), "Agregar Third")[0]);
    }
    await reactTestRuntime.flush();
    const text = getTextContent(reactTestRuntime.getTree());
    expect(text).toContain("Private First");
    expect(text).toContain("Track unavailable");
  });


  it.each([401, 404])("does not restore cache after a shared GET from the previous mount fails %s", async (status) => {
    const pendingGet = deferred<Response>();
    const pendingPatch = deferred<Response>();
    let detailCalls = 0;
    let oldSignal: AbortSignal | undefined;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === "PATCH") return pendingPatch.promise;
      if (url.includes("/tracks?")) return jsonResponse({ playlistVersion: 1, items: [{ id: TRACK_ID_1, playlistId: PLAYLIST_ID_1, recordingId: RECORDING_ID_1, title: "Private track", artistName: "Artist", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      detailCalls += 1;
      if (detailCalls === 2) { oldSignal = init?.signal ?? undefined; return pendingGet.promise; }
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Private list", description: null, version: 1 } });
    }));
    await mountApp(<PlaylistDetailPage />);
    const key = ["playlist-detail", "clerk_user_1", PLAYLIST_ID_1] as const;
    const keeper = new QueryObserver(queryClient, { queryKey: key, enabled: false });
    const unsubscribe = keeper.subscribe(() => {});
    try {
      void queryClient.invalidateQueries({ queryKey: key });
      await reactTestRuntime.flush();
      expect(detailCalls).toBe(2);
      reactTestRuntime.unmount();
      expect(oldSignal?.aborted).toBe(false);
      await mountApp(<PlaylistDetailPage />);
      let tree = reactTestRuntime.getTree();
      clickButton(findButtons(tree, "Editar nombre")[0]);
      await reactTestRuntime.flush();
      tree = reactTestRuntime.getTree();
      const form = findHostNodes(tree, (node) => node.tag === "form")[0];
      (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
      await reactTestRuntime.flush();
      pendingGet.resolve(jsonResponse({ error: "Denied" }, status));
      await reactTestRuntime.flush();
      expect(queryClient.getQueryState(key)?.status).toBe("error");
      pendingPatch.resolve(jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Late private list", description: null, version: 2 } }));
      await reactTestRuntime.flush();
      const cached = queryClient.getQueryData<{ version: number }>(key);
      expect(cached?.version).toBe(1);
      expect(getTextContent(reactTestRuntime.getTree())).not.toContain("Private track");
      expect(queryClient.getQueryState(key)?.status).toBe("error");
    } finally { unsubscribe(); }
  });

  it.each(["tracks", "detail"])("ignores late 401 from a cancelled %s GET after a valid refetch", async (kind) => {
    const oldFetch = deferred<Response>();
    let calls = 0;
    let oldSignal: AbortSignal | undefined;
    let version = 1;
    const key = [kind === "tracks" ? "playlist-tracks" : "playlist-detail", "clerk_user_1", PLAYLIST_ID_1] as const;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const isTracks = String(input).includes("/tracks?");
      if (isTracks === (kind === "tracks")) {
        calls += 1;
        if (calls === 2) { oldSignal = init?.signal ?? undefined; return oldFetch.promise; }
      }
      if (isTracks) return jsonResponse({ playlistVersion: version, items: [{ id: TRACK_ID_1, playlistId: PLAYLIST_ID_1, recordingId: RECORDING_ID_1, title: "Valid track", artistName: "Artist", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Valid list", description: null, version } });
    }));
    await mountApp(<PlaylistDetailPage />);
    void queryClient.invalidateQueries({ queryKey: key });
    await reactTestRuntime.flush();
    expect(calls).toBe(2);
    await queryClient.cancelQueries({ queryKey: key });
    expect(oldSignal?.aborted).toBe(true);
    version = 2;
    await queryClient.invalidateQueries({ queryKey: ["playlist-detail", "clerk_user_1", PLAYLIST_ID_1] });
    await queryClient.invalidateQueries({ queryKey: ["playlist-tracks", "clerk_user_1", PLAYLIST_ID_1] });
    await reactTestRuntime.flush();
    expect(queryClient.getQueryState(key)?.status).toBe("success");
    oldFetch.resolve(jsonResponse({ error: "Expired" }, 401));
    await reactTestRuntime.flush();
    expect(getTextContent(reactTestRuntime.getTree())).toContain("Valid track");
    expect(queryClient.getQueryState(key)?.status).toBe("success");
  });

  it.each([
    ["add", true], ["remove", true], ["add", false], ["remove", false],
  ] as const)("revalidates access after %s 404 (playlist deleted: %s)", async (operation, deleted) => {
    let mutationFailed = false;
    let detailCalls = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method && init.method !== "GET") { mutationFailed = true; return jsonResponse({ error: "Track unavailable" }, 404); }
      if (url.startsWith("/api/music/search?")) return jsonResponse({ songs: [{ id: "recording-c", title: "Third", artist: "Artist", release: null, duration: null, comment: null }] });
      if (url.includes("/tracks?")) return jsonResponse({ playlistVersion: 1, items: [{ id: "track-a", playlistId: PLAYLIST_ID_1, recordingId: "recording-a", title: "Private track", artistName: "Artist", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      detailCalls += 1;
      if (mutationFailed && deleted) return jsonResponse({ error: "Not found" }, 404);
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Private list", description: null, version: 1 } });
    }));
    await mountApp(<PlaylistDetailPage />);
    let tree = reactTestRuntime.getTree();
    if (operation === "remove") clickButton(findButtons(tree, "Quitar Private track de la playlist")[0]);
    else {
      clickButton(findButtons(tree, "+ Agregar canciones")[0]);
      await reactTestRuntime.flush();
      tree = reactTestRuntime.getTree();
      const input = findHostNodes(tree, (node) => node.tag === "input" && node.props.id === "catalogSongQuery")[0];
      (input.props.onChange as (event: { target: { value: string } }) => void)({ target: { value: "Third" } });
      await reactTestRuntime.flush();
      const form = findHostNodes(reactTestRuntime.getTree(), (node) => node.tag === "form")[0];
      (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
      await reactTestRuntime.flush();
      clickButton(findButtons(reactTestRuntime.getTree(), "Agregar Third")[0]);
    }
    await reactTestRuntime.flush();
    expect(detailCalls).toBeGreaterThanOrEqual(2);
    const text = getTextContent(reactTestRuntime.getTree());
    if (deleted) { expect(text).not.toContain("Private track"); expect(text).toContain("No encontramos esta playlist"); }
    else { expect(text).toContain("Private track"); expect(text).toContain("Track unavailable"); }
  });

});
