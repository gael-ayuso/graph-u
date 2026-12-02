import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { MutationObserver, QueryClient, QueryObserver, type MutationObserverOptions } from "@tanstack/query-core";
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
    useMutation: <TData, TError extends Error, TVariables, TContext>(options: MutationObserverOptions<TData, TError, TVariables, TContext>) => {
      const observerRef = useRef<MutationObserver<TData, TError, TVariables, TContext> | null>(null);
      if (!observerRef.current) observerRef.current = new MutationObserver(queryClient, options);
      const observer = observerRef.current;
      observer.setOptions(options);
      const [, setTick] = useState(0);
      useEffect(() => observer.subscribe(() => setTick((tick) => tick + 1)), [observer]);
      return { ...observer.getCurrentResult(), mutate: (variables: TVariables) => { void observer.mutate(variables).catch(() => {}); } };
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


describe("shared playlist access with real MutationObserver", () => {
  beforeEach(() => {
    queryClient.clear();
    usePathnameMock.mockReturnValue(`/playlists/${PLAYLIST_ID_1}`);
    useParamsMock.mockReturnValue({ id: PLAYLIST_ID_1 });
    useUserMock.mockReturnValue({ isLoaded: true, isSignedIn: true, user: { id: "clerk_user_1" } });
  });
  afterEach(() => { reactTestRuntime.unmount(); queryClient.clear(); vi.unstubAllGlobals(); vi.clearAllMocks(); });

  it.each([
    ["patch", 401], ["patch", 404], ["reorder", 401], ["reorder", 404],
  ] as const)("hides a remounted playlist when an earlier %s rejects with %s, and recovers on authorized reload", async (operation, status) => {
    const pending = deferred<Response>();
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === "PATCH" || init?.method === "PUT") return pending.promise;
      if (url.includes("/tracks?")) return jsonResponse({ playlistVersion: 1, items: [
        { id: "track-a", playlistId: PLAYLIST_ID_1, recordingId: "recording-a", title: "Private First", artistName: "Artist", position: 0 },
        { id: "track-b", playlistId: PLAYLIST_ID_1, recordingId: "recording-b", title: "Private Second", artistName: "Artist", position: 1 },
      ], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "Private list", description: null, version: 1 } });
    });
    vi.stubGlobal("fetch", fetchMock);
    await mountApp(<PlaylistDetailPage />);
    let tree = reactTestRuntime.getTree();
    if (operation === "patch") {
      clickButton(findButtons(tree, "Editar nombre")[0]);
      await reactTestRuntime.flush();
      const form = findHostNodes(reactTestRuntime.getTree(), (node) => node.tag === "form")[0];
      (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
    } else clickButton(findButtons(tree, "Bajar Private First")[0]);
    await reactTestRuntime.flush();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === (operation === "patch" ? "PATCH" : "PUT"))).toHaveLength(1);
    reactTestRuntime.unmount();
    await mountApp(<PlaylistDetailPage />);
    expect(getTextContent(reactTestRuntime.getTree())).toContain("Private First");
    pending.resolve(jsonResponse({ error: "Denied" }, status));
    await reactTestRuntime.flush();
    tree = reactTestRuntime.getTree();
    expect(getTextContent(tree)).not.toContain("Private First");
    expect(getTextContent(tree)).toContain(status === 404 ? "No encontramos esta playlist" : "Denied");
    const retry = findButtons(tree, status === 404 ? "Recargar lista" : "Reintentar")[0];
    expect(retry).toBeDefined();
    clickButton(retry);
    await reactTestRuntime.flush();
    expect(getTextContent(reactTestRuntime.getTree())).toContain("Private First");
  });

  it("keeps revocation scoped to the original user and playlist", async () => {
    const pending = deferred<Response>();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === "PATCH") return pending.promise;
      if (url.includes("/tracks?")) return jsonResponse({ playlistVersion: 1, items: [{ id: TRACK_ID_1, playlistId: PLAYLIST_ID_1, recordingId: RECORDING_ID_1, title: "Visible track", artistName: "Artist", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } });
      return jsonResponse({ playlist: { id: PLAYLIST_ID_1, name: "List", description: null, version: 1 } });
    }));
    await mountApp(<PlaylistDetailPage />);
    clickButton(findButtons(reactTestRuntime.getTree(), "Editar nombre")[0]);
    await reactTestRuntime.flush();
    const form = findHostNodes(reactTestRuntime.getTree(), (node) => node.tag === "form")[0];
    (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
    await reactTestRuntime.flush();
    reactTestRuntime.unmount();
    await mountApp(<PlaylistDetailPage />);
    pending.resolve(jsonResponse({ error: "Denied" }, 401));
    await reactTestRuntime.flush();
    expect(getTextContent(reactTestRuntime.getTree())).not.toContain("Visible track");
    reactTestRuntime.unmount();
    useParamsMock.mockReturnValue({ id: "22222222-2222-4333-8444-555555555555" });
    await mountApp(<PlaylistDetailPage />);
    expect(getTextContent(reactTestRuntime.getTree())).toContain("Visible track");
    reactTestRuntime.unmount();
    useParamsMock.mockReturnValue({ id: PLAYLIST_ID_1 });
    useUserMock.mockReturnValue({ isLoaded: true, isSignedIn: true, user: { id: "clerk_user_2" } });
    await mountApp(<PlaylistDetailPage />);
    expect(getTextContent(reactTestRuntime.getTree())).toContain("Visible track");
    reactTestRuntime.unmount();
    useUserMock.mockReturnValue({ isLoaded: true, isSignedIn: true, user: { id: "clerk_user_1" } });
    await mountApp(<PlaylistDetailPage />);
    expect(getTextContent(reactTestRuntime.getTree())).not.toContain("Visible track");
  });

  it("does not clear a newer denial when an earlier recovery GET completes", async () => {
    const firstPatch = deferred<Response>();
    const secondPatch = deferred<Response>();
    const recoveryDetail = deferred<Response>();
    const recoveryTracks = deferred<Response>();
    let patchCount = 0;
    let reloading = false;
    const detailBody = { playlist: { id: PLAYLIST_ID_1, name: "Private list", description: null, version: 1 } };
    const tracksBody = { playlistVersion: 1, items: [{ id: TRACK_ID_1, playlistId: PLAYLIST_ID_1, recordingId: RECORDING_ID_1, title: "Private track", artistName: "Artist", position: 0 }], pagination: { limit: 100, offset: 0, hasMore: false, nextOffset: null } };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "PATCH") return (++patchCount === 1 ? firstPatch : secondPatch).promise;
      if (String(input).includes("/tracks?")) return reloading ? recoveryTracks.promise : jsonResponse(tracksBody);
      return reloading ? recoveryDetail.promise : jsonResponse(detailBody);
    }));
    const startPatch = async () => {
      clickButton(findButtons(reactTestRuntime.getTree(), "Editar nombre")[0]);
      await reactTestRuntime.flush();
      const form = findHostNodes(reactTestRuntime.getTree(), (node) => node.tag === "form")[0];
      (form.props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: () => {} });
      await reactTestRuntime.flush();
    };
    await mountApp(<PlaylistDetailPage />);
    await startPatch();
    reactTestRuntime.unmount();
    await mountApp(<PlaylistDetailPage />);
    await startPatch();
    reactTestRuntime.unmount();
    await mountApp(<PlaylistDetailPage />);
    expect(patchCount).toBe(2);
    firstPatch.resolve(jsonResponse({ error: "First denial" }, 401));
    await reactTestRuntime.flush();
    reloading = true;
    clickButton(findButtons(reactTestRuntime.getTree(), "Reintentar")[0]);
    await reactTestRuntime.flush();
    secondPatch.resolve(jsonResponse({ error: "Second denial" }, 401));
    await reactTestRuntime.flush();
    recoveryDetail.resolve(jsonResponse(detailBody));
    recoveryTracks.resolve(jsonResponse(tracksBody));
    await reactTestRuntime.flush();
    const text = getTextContent(reactTestRuntime.getTree());
    expect(text).not.toContain("Private track");
    expect(text).toContain("Second denial");
  });

});
