import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { observeRecommendationImpression } from "@/lib/recommendation-impression-client";

describe("impresiones visibles", () => {
  let notify: (entries: { isIntersecting: boolean }[]) => void;
  let fetchMock: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal("IntersectionObserver", class {
      constructor(callback: typeof notify) { notify = callback; }
      observe() {}
      disconnect() {}
    });
    vi.stubGlobal("document", { visibilityState: "visible", addEventListener: vi.fn(), removeEventListener: vi.fn() });
    fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

  it.each([401, 404])("does not retry permanent HTTP %s errors", async (status) => {
    fetchMock.mockResolvedValue(new Response(null, { status }));
    const dispose = observeRecommendationImpression({} as Element, "request", "result");
    await vi.advanceTimersByTimeAsync(60000);
    expect(fetchMock).not.toHaveBeenCalled();
    notify([{ isIntersecting: true }]);
    await vi.advanceTimersByTimeAsync(60000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    dispose();
  });

  it("retries transient failures at most twice and cancels on unmount", async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 503 }));
    const dispose = observeRecommendationImpression({} as Element, "request", "result");
    notify([{ isIntersecting: true }]);
    await vi.advanceTimersByTimeAsync(60000);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    dispose();
    await vi.advanceTimersByTimeAsync(60000);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });
});
