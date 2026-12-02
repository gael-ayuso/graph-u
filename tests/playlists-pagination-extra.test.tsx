import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import {
  findByRole,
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

const {
  useUserMock,
  usePathnameMock,
  useParamsMock,
  createTestQueryClient,
} = vi.hoisted(() => {
  const makeQueryClient = () => {
    const cache = new Map<string, unknown>();
    const cacheListeners = new Map<string, Set<() => void>>();
    const invalidateListeners = new Map<string, Set<() => void>>();

    const keyToString = (queryKey: readonly unknown[]) => JSON.stringify(queryKey);

    const matchesPrefix = (targetKeyStr: string, prefixKey: readonly unknown[]) => {
      try {
        const target = JSON.parse(targetKeyStr) as unknown[];
        if (!Array.isArray(target) || target.length < prefixKey.length) return false;
        return prefixKey.every((part, idx) => JSON.stringify(target[idx]) === JSON.stringify(part));
      } catch {
        return false;
      }
    };

    const getQueryData = vi.fn(<T,>(queryKey: readonly unknown[]): T | undefined => {
      return cache.get(keyToString(queryKey)) as T | undefined;
    });

    const setQueryData = vi.fn(
      <T,>(queryKey: readonly unknown[], updater: T | ((prev: T | undefined) => T)) => {
        const keyStr = keyToString(queryKey);
        const prev = cache.get(keyStr) as T | undefined;
        const next =
          typeof updater === "function"
            ? (updater as (p: T | undefined) => T)(prev)
            : updater;
        cache.set(keyStr, next);
        const set = cacheListeners.get(keyStr);
        if (set) {
          for (const listener of [...set]) listener();
        }
        return next;
      },
    );

    const cancelQueries = vi.fn(async () => {});

    const invalidateQueries = vi.fn(async ({ queryKey }: { queryKey: readonly unknown[] }) => {
      for (const [registeredKeyStr, listeners] of invalidateListeners.entries()) {
        if (matchesPrefix(registeredKeyStr, queryKey)) {
          for (const listener of [...listeners]) listener();
        }
      }
    });

    return {
      cache,
      getQueryData,
      getQueryState: vi.fn(() => ({ status: "success" })),
      setQueryData,
      cancelQueries,
      invalidateQueries,
      subscribeCache(keyStr: string, listener: () => void) {
        if (!cacheListeners.has(keyStr)) cacheListeners.set(keyStr, new Set());
        cacheListeners.get(keyStr)!.add(listener);
        return () => {
          cacheListeners.get(keyStr)?.delete(listener);
        };
      },
      subscribeInvalidate(keyStr: string, listener: () => void) {
        if (!invalidateListeners.has(keyStr)) invalidateListeners.set(keyStr, new Set());
        invalidateListeners.get(keyStr)!.add(listener);
        return () => {
          invalidateListeners.get(keyStr)?.delete(listener);
        };
      },
      reset() {
        cache.clear();
        cacheListeners.clear();
        invalidateListeners.clear();
        getQueryData.mockClear();
        setQueryData.mockClear();
        cancelQueries.mockClear();
        invalidateQueries.mockClear();
      },
    };
  };

  return {
    useUserMock: vi.fn(),
    usePathnameMock: vi.fn(),
    useParamsMock: vi.fn(),
    createTestQueryClient: makeQueryClient,
  };
});

const queryClient = createTestQueryClient();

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
    useQuery: <TData,>(options: {
      queryKey: readonly unknown[];
      queryFn: (context: { signal: AbortSignal }) => Promise<TData>;
      enabled?: boolean;
      initialData?: TData;
    }) => {
      const enabled = options.enabled ?? true;
      const keyStr = JSON.stringify(options.queryKey);
      if (!queryClient.cache.has(keyStr) && options.initialData !== undefined) queryClient.cache.set(keyStr, options.initialData);
      const queryFnRef = useRef(options.queryFn);
      queryFnRef.current = options.queryFn;

      const [, setTick] = useState(0);
      const stateRef = useRef<{
        keyStr: string;
        status: "idle" | "loading" | "success" | "error";
        error: unknown;
      }>({ keyStr, status: "idle", error: null });

      if (stateRef.current.keyStr !== keyStr) {
        stateRef.current = { keyStr, status: "idle", error: null };
      }

      const runFetch = () => {
        if (!enabled) return Promise.resolve({ isSuccess: false });
        const requestKey = keyStr;
        if (!queryClient.cache.has(requestKey)) {
          stateRef.current.status = "loading";
        }
        stateRef.current.error = null;
        setTick((t) => t + 1);

        return queryFnRef
          .current({ signal: new AbortController().signal })
          .then((result) => {
            if (stateRef.current.keyStr !== requestKey) return;
            queryClient.cache.set(requestKey, result);
            stateRef.current.status = "success";
            stateRef.current.error = null;
            setTick((t) => t + 1);
            return { isSuccess: true };
          })
          .catch((error: unknown) => {
            if (stateRef.current.keyStr !== requestKey) return;
            stateRef.current.status = "error";
            stateRef.current.error = error;
            setTick((t) => t + 1);
            return { isSuccess: false };
          });
      };

      const runFetchRef = useRef(runFetch);
      runFetchRef.current = runFetch;

      useEffect(() => {
        const unsubCache = queryClient.subscribeCache(keyStr, () => {
          setTick((t) => t + 1);
        });
        const unsubInvalidate = queryClient.subscribeInvalidate(keyStr, () => {
          void runFetchRef.current();
        });

        if (enabled && !queryClient.cache.has(keyStr)) {
          void runFetchRef.current();
        }

        return () => {
          unsubCache();
          unsubInvalidate();
        };
      }, [keyStr, enabled]);

      const hasCached = queryClient.cache.has(keyStr);
      const isLoading =
        enabled &&
        !hasCached &&
        (stateRef.current.status === "idle" || stateRef.current.status === "loading");
      const isError = enabled && stateRef.current.status === "error";

      return {
        data: hasCached ? (queryClient.cache.get(keyStr) as TData) : undefined,
        isLoading,
        isError,
        error: isError ? stateRef.current.error : null,
        refetch: () => runFetchRef.current(),
      };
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

import PlaylistsPage from "@/app/playlists/page";
import PlaylistDetailPage from "@/app/playlists/[id]/page";

const PLAYLIST_ID_1 = "11111111-2222-4333-8444-555555555555";
const TRACK_ID_1 = "aaaaaaaa-1111-4111-8111-111111111111";
const RECORDING_ID_1 = "dddddddd-4444-4444-8444-444444444444";

async function mountApp(node: ReactNode) {
  await reactTestRuntime.mount(node as unknown as VElement);
}


describe("playlist pagination and cached library availability", () => {
  beforeEach(() => {
    queryClient.reset();
    usePathnameMock.mockReturnValue(`/playlists/${PLAYLIST_ID_1}`);
    useParamsMock.mockReturnValue({ id: PLAYLIST_ID_1 });
    useUserMock.mockReturnValue({ isLoaded: true, isSignedIn: true, user: { id: "clerk_user_1" } });
  });
  afterEach(() => {
    reactTestRuntime.unmount();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it("loads track pages beyond offset 10,100", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (!url.includes("/tracks?")) return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Lista extensa", description: null, version: 1 } });
      const offset = Number(new URL(url, "http://localhost").searchParams.get("offset"));
      const count = 1;
      return jsonResponse({
        playlistVersion: 1,
        items: Array.from({ length: count }, (_, i) => ({ id: `track-${offset + i}`, playlistId: PLAYLIST_ID_1, recordingId: `recording-${offset + i}`, title: `Canci?n ${offset + i}`, artistName: "Artista guardado", position: offset + i })),
        pagination: { limit: 100, offset, hasMore: offset < 10200, nextOffset: offset < 10200 ? offset + 100 : null },
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    await mountApp(<PlaylistDetailPage />);
    await reactTestRuntime.flush();
    const tree = reactTestRuntime.getTree();
    expect(getTextContent(tree)).toContain("Canci?n 10200");
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes("offset=10200"))).toBe(true);
  });

  it("reports incomplete pagination rather than showing a partial playlist", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => String(input).includes("/tracks?")
      ? jsonResponse({ playlistVersion: 1, items: [{ id: TRACK_ID_1, playlistId: PLAYLIST_ID_1, recordingId: RECORDING_ID_1, title: "Parcial", artistName: "Artista", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: true, nextOffset: null } })
      : jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Lista", description: null, version: 1 } })));
    await mountApp(<PlaylistDetailPage />);
    await reactTestRuntime.flush();
    const tree = reactTestRuntime.getTree();
    expect(getTextContent(findByRole(tree, "alert")[0])).toContain("Error al abrir playlist");
    expect(getTextContent(tree)).not.toContain("Parcial");
  });

  it("loads playlist pages beyond offset 10,100", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const offset = Number(new URL(String(input), "http://localhost").searchParams.get("cursor"));
      const count = 1;
      return jsonResponse({
        items: Array.from({ length: count }, (_, i) => ({ id: `playlist-${offset + i}`, name: `Lista ${offset + i}`, description: null, version: 1, _count: { tracks: 0 } })),
        pagination: { limit: 100, hasMore: offset < 10200, nextCursor: offset < 10200 ? String(offset + 100) : null },
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    await mountApp(<PlaylistsPage />);
    await reactTestRuntime.flush();
    expect(getTextContent(reactTestRuntime.getTree())).toContain("Lista 10200");
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes("cursor=10200"))).toBe(true);
  });

  it("reports incomplete playlist pagination rather than showing a partial library", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({
      items: [{ id: PLAYLIST_ID_1, name: "Lista parcial", description: null, version: 1 }],
      pagination: { limit: 100, offset: 0, hasMore: true, nextOffset: null },
    })));
    await mountApp(<PlaylistsPage />);
    await reactTestRuntime.flush();
    const tree = reactTestRuntime.getTree();
    expect(getTextContent(findByRole(tree, "alert")[0])).toContain("Error al cargar playlists");
    expect(getTextContent(tree)).not.toContain("Lista parcial");
  });


  it("keeps cached tracks visible when catalog search fails", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith("/api/music/search?")) return jsonResponse({ error: "Cat?logo no disponible" }, 503);
      if (url.includes("/tracks?")) return jsonResponse({ playlistVersion: 1, items: [{ id: TRACK_ID_1, playlistId: PLAYLIST_ID_1, recordingId: RECORDING_ID_1, title: "Pista guardada", artistName: "Artista guardado", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Lista", description: null, version: 1 } });
    }));
    await mountApp(<PlaylistDetailPage />);
    let tree = reactTestRuntime.getTree();
    clickButton(findButtons(tree, "+ Agregar canciones")[0]);
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    const input = findHostNodes(tree, (node) => node.tag === "input" && node.props.id === "catalogSongQuery")[0];
    (input.props.onChange as (event: { target: { value: string } }) => void)({ target: { value: "buscar" } });
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    const form = findHostNodes(tree, (node) => node.tag === "form")[0];
    (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
    await reactTestRuntime.flush();
    const text = getTextContent(reactTestRuntime.getTree());
    expect(text).toContain("Cat?logo no disponible");
    expect(text).toContain("Pista guardada");
    expect(text).toContain("Artista guardado");
  });


  it("rejects pages captured at different playlist versions", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (!url.includes("/tracks?")) return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Lista", description: null, version: 1 } });
      const offset = Number(new URL(url, "http://localhost").searchParams.get("offset"));
      return jsonResponse({ playlistVersion: offset === 0 ? 1 : 2, items: [{ id: `track-${offset}`, playlistId: PLAYLIST_ID_1, recordingId: `recording-${offset}`, title: `Partial ${offset}`, artistName: "Artist", position: offset }], pagination: { limit: 100, offset, hasMore: offset === 0, nextOffset: offset === 0 ? 100 : null } });
    });
    vi.stubGlobal("fetch", fetchMock);
    await mountApp(<PlaylistDetailPage />);
    await reactTestRuntime.flush();
    const text = getTextContent(reactTestRuntime.getTree());
    expect(text).toContain("La playlist cambi\u00f3 mientras se cargaban las canciones. Recarga la lista.");
    expect(text).not.toContain("Partial 0");
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes("offset=100"))).toBe(true);
  });

  it("blocks editing and offers reload when details and track snapshot disagree", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => String(input).includes("/tracks?")
      ? jsonResponse({ playlistVersion: 2, items: [{ id: TRACK_ID_1, playlistId: PLAYLIST_ID_1, recordingId: RECORDING_ID_1, title: "Saved", artistName: "Artist", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } })
      : jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Lista", description: null, version: 1 } })));
    await mountApp(<PlaylistDetailPage />);
    await reactTestRuntime.flush();
    const tree = reactTestRuntime.getTree();
    expect(getTextContent(tree)).toContain("Recargar lista");
    expect(findButtons(tree, "Quitar Saved de la playlist")[0].props.disabled).toBe(true);
    clickButton(findButtons(tree, "Editar nombre")[0]);
    await reactTestRuntime.flush();
    expect(findButtons(reactTestRuntime.getTree(), "Guardar cambios")[0].props.disabled).toBe(true);
  });

  it("sends the loaded tracks snapshot version when reordering", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === "PUT") return jsonResponse({ ok: true, version: 8, trackIds: ["track-2", "track-1"] });
      if (!url.includes("/tracks?")) return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Lista", description: null, version: 7 } });
      return jsonResponse({ playlistVersion: 7, items: [
        { id: "track-1", playlistId: PLAYLIST_ID_1, recordingId: RECORDING_ID_1, title: "First", artistName: "Artist", position: 0 },
        { id: "track-2", playlistId: PLAYLIST_ID_1, recordingId: "recording-2", title: "Second", artistName: "Artist", position: 1 },
      ], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
    });
    vi.stubGlobal("fetch", fetchMock);
    await mountApp(<PlaylistDetailPage />);
    clickButton(findButtons(reactTestRuntime.getTree(), "Bajar First")[0]);
    await reactTestRuntime.flush();
    expect(fetchMock).toHaveBeenCalledWith(`/api/me/playlists/${PLAYLIST_ID_1}/tracks/reorder`, expect.objectContaining({ method: "PUT", body: JSON.stringify({ trackIds: ["track-2", "track-1"], expectedVersion: 7 }) }));
  });


  it("blocks concurrent edits during an optimistic reorder and preserves a newer refetch after failure", async () => {
    const pendingReorder = deferred<Response>();
    let version = 1;
    let tracks = [
      { id: "track-a", playlistId: PLAYLIST_ID_1, recordingId: "recording-a", title: "First", artistName: "Artist", position: 0 },
      { id: "track-b", playlistId: PLAYLIST_ID_1, recordingId: "recording-b", title: "Second", artistName: "Artist", position: 1 },
    ];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/tracks/reorder") && method === "PUT") return pendingReorder.promise;
      if (url.startsWith("/api/music/search?")) return jsonResponse({ songs: [{ id: "recording-c", title: "Third", artist: "Artist", release: null, duration: null, comment: null }] });
      if (url.includes("/tracks?") && method === "GET") return jsonResponse({ playlistVersion: version, items: [...tracks], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      if (url === `/api/me/playlists/${PLAYLIST_ID_1}` && method === "GET") return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Lista", description: null, version } });
      throw new Error(`Unexpected mutation: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    await mountApp(<PlaylistDetailPage />);
    let tree = reactTestRuntime.getTree();
    clickButton(findButtons(tree, "Editar nombre")[0]);
    clickButton(findButtons(tree, "+ Agregar canciones")[0]);
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    const input = findHostNodes(tree, (node) => node.tag === "input" && node.props.id === "catalogSongQuery")[0];
    (input.props.onChange as (event: { target: { value: string } }) => void)({ target: { value: "Third" } });
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    const forms = findHostNodes(tree, (node) => node.tag === "form");
    const searchForm = forms.find((form) => findHostNodes(form, (node) => node.tag === "input" && node.props.id === "catalogSongQuery").length > 0)!;
    (searchForm.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    expect(findButtons(tree, "Agregar Third")[0].props.disabled).toBe(false);
    clickButton(findButtons(tree, "Bajar First")[0]);
    // Both events use the pre-render tree; a synchronous guard must reject the second.
    clickButton(findButtons(tree, "Agregar Third")[0]);
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    expect(findButtons(tree, "Agregar Third")[0].props.disabled).toBe(true);
    expect(findButtons(tree, "Guardar cambios")[0].props.disabled).toBe(true);
    expect(findButtons(tree, "Quitar First de la playlist")[0].props.disabled).toBe(true);
    expect(findButtons(tree, "Subir First")[0].props.disabled).toBe(true);
    expect(fetchMock.mock.calls.filter(([url, init]) => String(url).endsWith("/tracks") && init?.method === "POST")).toHaveLength(0);

    version = 2;
    tracks = [...tracks, { id: "track-c", playlistId: PLAYLIST_ID_1, recordingId: "recording-c", title: "Remote Third", artistName: "Artist", position: 2 }];
    await queryClient.invalidateQueries({ queryKey: ["playlist-tracks", "clerk_user_1", PLAYLIST_ID_1] });
    await queryClient.invalidateQueries({ queryKey: ["playlist-detail", "clerk_user_1", PLAYLIST_ID_1] });
    await reactTestRuntime.flush();
    pendingReorder.resolve(jsonResponse({ error: "Changed remotely", code: "VERSION_CONFLICT" }, 409));
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    expect(getTextContent(tree)).toContain("Remote Third");
    const snapshot = queryClient.getQueryData(["playlist-tracks", "clerk_user_1", PLAYLIST_ID_1]) as { version: number; items: Array<{ id: string }> } | undefined;
    expect(snapshot?.version).toBe(2);
    expect(snapshot?.items.map((item) => item.id)).toEqual(["track-a", "track-b", "track-c"]);
  });

  it.each([401, 404])("hides cached tracks when a refetch returns %s", async (status) => {
    let failRefetch = false;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/tracks?")) {
        if (failRefetch) return jsonResponse({ error: "Access denied" }, status);
        return jsonResponse({ playlistVersion: 1, items: [{ id: TRACK_ID_1, playlistId: PLAYLIST_ID_1, recordingId: RECORDING_ID_1, title: "Private cached track", artistName: "Artist", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      }
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Lista", description: null, version: 1 } });
    }));
    await mountApp(<PlaylistDetailPage />);
    expect(getTextContent(reactTestRuntime.getTree())).toContain("Private cached track");
    failRefetch = true;
    await queryClient.invalidateQueries({ queryKey: ["playlist-tracks", "clerk_user_1", PLAYLIST_ID_1] });
    await reactTestRuntime.flush();
    const text = getTextContent(reactTestRuntime.getTree());
    expect(text).not.toContain("Private cached track");
    expect(text).toContain(status === 401 ? "sesi\u00f3n expir\u00f3" : "No encontramos esta playlist");
  });


  it.each(["add", "remove", "edit"])("blocks other playlist mutations while %s is pending", async (operation) => {
    const pending = deferred<Response>();
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (method !== "GET") return pending.promise;
      if (url.startsWith("/api/music/search?")) return jsonResponse({ songs: [{ id: "recording-c", title: "Third", artist: "Artist", release: null, duration: null, comment: null }] });
      if (url.includes("/tracks?")) return jsonResponse({ playlistVersion: 1, items: [
        { id: "track-a", playlistId: PLAYLIST_ID_1, recordingId: "recording-a", title: "First", artistName: "Artist", position: 0 },
        { id: "track-b", playlistId: PLAYLIST_ID_1, recordingId: "recording-b", title: "Second", artistName: "Artist", position: 1 },
      ], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Lista", description: null, version: 1 } });
    });
    vi.stubGlobal("fetch", fetchMock);
    await mountApp(<PlaylistDetailPage />);
    let tree = reactTestRuntime.getTree();
    clickButton(findButtons(tree, "Editar nombre")[0]);
    clickButton(findButtons(tree, "+ Agregar canciones")[0]);
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    const input = findHostNodes(tree, (node) => node.tag === "input" && node.props.id === "catalogSongQuery")[0];
    (input.props.onChange as (event: { target: { value: string } }) => void)({ target: { value: "Third" } });
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    const forms = findHostNodes(tree, (node) => node.tag === "form");
    const search = forms.find((form) => findHostNodes(form, (node) => node.tag === "input" && node.props.id === "catalogSongQuery").length > 0)!;
    (search.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    if (operation === "add") clickButton(findButtons(tree, "Agregar Third")[0]);
    if (operation === "remove") clickButton(findButtons(tree, "Quitar First de la playlist")[0]);
    if (operation === "edit") {
      const editForm = findHostNodes(tree, (node) => node.tag === "form").find((form) => findHostNodes(form, (node) => node.tag === "input" && node.props.id === "editName").length > 0)!;
      (editForm.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
    }
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    expect(findButtons(tree, "Bajar First")[0].props.disabled).toBe(true);
    expect(findButtons(tree, "Quitar Second de la playlist")[0].props.disabled).toBe(true);
    const editForm = findHostNodes(tree, (node) => node.tag === "form").find((form) => findHostNodes(form, (node) => node.tag === "input" && node.props.id === "editName").length > 0)!;
    expect(findHostNodes(editForm, (node) => node.tag === "button" && node.props.type === "submit")[0].props.disabled).toBe(true);
    expect(findButtons(tree, "Agregar Third")[0].props.disabled).toBe(true);
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method && init.method !== "GET")).toHaveLength(1);
    pending.resolve(jsonResponse({ error: "Conflict", code: "VERSION_CONFLICT" }, 409));
    await reactTestRuntime.flush();
  });

});
