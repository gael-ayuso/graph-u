export function observeRecommendationImpression(element: Element, requestId: string, resultId: string): () => void {
  if (typeof IntersectionObserver === "undefined") return () => {};
  const controller = new AbortController();
  let visible = false;
  let finished = false;
  let pending = false;
  let attempts = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const send = () => {
    if (!visible || document.visibilityState === "hidden" || finished || pending || attempts >= 3 || controller.signal.aborted) return;
    pending = true;
    attempts += 1;
    void fetch(`/api/me/recommendations/${encodeURIComponent(requestId)}/impressions`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ resultId }), signal: controller.signal,
    }).then((response) => { finished = response.ok || (response.status !== 408 && response.status !== 429 && response.status < 500); }).catch(() => {}).finally(() => {
      pending = false;
      if (!finished && attempts < 3 && !controller.signal.aborted && visible) timer = setTimeout(send, 5000 * attempts);
    });
  };
  const observer = new IntersectionObserver(([entry]) => { visible = !!entry?.isIntersecting; if (visible) send(); }, { threshold: 0.01 });
  observer.observe(element);
  document.addEventListener("visibilitychange", send);
  return () => { controller.abort(); observer.disconnect(); document.removeEventListener("visibilitychange", send); if (timer) clearTimeout(timer); };
}
