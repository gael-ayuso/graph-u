"use client";

import { useEffect, useRef } from "react";
import styles from "./parallax.module.css";

/**
 * Desplazamiento parallax suavemente acotado en `(-maxShift, +maxShift)`.
 * - Con `anchor = "top"`, empieza en 0px exactos en `scrollY = 0` para elementos del hero.
 * - Con `anchor = "center"`, pasa por 0px cuando el elemento cruza la zona de lectura del viewport
 *   (ajustada también al final del documento mediante `maxScrollY` para elementos cercanos al pie).
 * - `Math.tanh` evita topes bruscos a mitad de recorrido sin superar jamás `±maxShift`.
 */
export function parallaxOffset(
  naturalTop: number,
  height: number,
  viewportHeight: number,
  speed: number,
  scrollY = 0,
  maxShift = Infinity,
  anchor: "center" | "top" = "center",
  maxScrollY = Infinity,
) {
  let raw: number;
  if (anchor === "top") {
    raw = scrollY * speed;
  } else {
    let targetCenter = Math.max(naturalTop + height / 2, viewportHeight / 2);
    if (Number.isFinite(maxScrollY) && maxScrollY >= 0) {
      const latestReadableCenter = Math.max(
        viewportHeight / 2,
        maxScrollY + viewportHeight * 0.3,
      );
      targetCenter = Math.min(targetCenter, latestReadableCenter);
    }
    raw = (targetCenter - scrollY - viewportHeight / 2) * speed;
  }

  if (Number.isFinite(maxShift) && maxShift > 0) {
    return maxShift * Math.tanh(raw / maxShift);
  }
  if (maxShift === 0) return 0;
  return raw;
}

/**
 * Envuelve suavemente una coordenada vertical de fondo fijo dentro de `[-margin, span - margin)`
 * para que las capas ASCII nunca desaparezcan de forma permanente en páginas largas.
 */
export function wrapBackdropOffset(
  baseY: number,
  scrollY: number,
  speed: number,
  span: number,
  margin = 280,
) {
  if (span <= 0) return baseY;
  const shifted = baseY + scrollY * speed + margin;
  return (((shifted % span) + span) % span) - margin;
}

/** Vinilo en texto ASCII: borde, surcos con un brillo diagonal, etiqueta y agujero central. */
export function asciiVinyl(cols = 80, rows = 48) {
  const char = (r: number, angle: number) => {
    if (r > 1) return " ";
    if (r > 0.95) return "@";
    if (r > 0.38) {
      const groove = Math.floor(r * 30) % 3;
      if (groove === 0) return " ";
      if (Math.abs(Math.sin(angle * 2 + 0.6)) > 0.93) return "#";
      return groove === 1 ? "x" : ":";
    }
    if (r > 0.34) return "@";
    if (r > 0.1) return "=";
    if (r > 0.07) return "@";
    return " ";
  };
  return Array.from({ length: rows }, (_, y) =>
    Array.from({ length: cols }, (_, x) => {
      const dx = ((x + 0.5) / cols) * 2 - 1;
      const dy = ((y + 0.5) / rows) * 2 - 1;
      return char(Math.hypot(dx, dy), Math.atan2(dy, dx));
    })
      .join("")
      .trimEnd(),
  ).join("\n");
}

const VINYL = asciiVinyl();

/**
 * Onda de audio ASCII en el instante `t` (segundos): barras simétricas sobre una línea central,
 * más altas en el centro, que suben y bajan con dos ondas que se desplazan.
 */
export function asciiWave(t: number, cols = 110, rows = 15) {
  const mid = Math.floor(rows / 2);
  const heights = Array.from({ length: cols }, (_, x) => {
    if (x % 2) return -1;
    const envelope = Math.sin((Math.PI * (x + 1)) / (cols + 1));
    const pulse = 0.55 + 0.45 * Math.sin(x * 0.45 + t * 4) * Math.cos(x * 0.13 - t * 2.3);
    return Math.round(envelope * pulse * mid);
  });
  return Array.from({ length: rows }, (_, y) => {
    const d = Math.abs(y - mid);
    return heights
      .map((h) => {
        if (h >= d) return d === h && d > 0 ? "@" : "#";
        return d === 0 ? "-" : " ";
      })
      .join("")
      .trimEnd();
  }).join("\n");
}

/** Constelación ASCII de nodos y aristas inspirada en el grafo musical de GraphU. */
export function asciiConstellation() {
  return [
    "  [○ SEED_01]───────────[◇ TAG:ART_ROCK]",
    "       │                     │",
    "       │  sim:0.89           │  deg:03",
    "       ▼                     ▼",
    "  [◎ BRIDGE]════════════[○ REC_04]",
    "      ╱  ╲                   │",
    "     ╱    ╲                  │",
    "[○ N_07]  [◇ SYNTH]─────[○ NEXT_12]",
  ].join("\n");
}

const CONSTELLATION = asciiConstellation();

const RAIL_LEFT = [
  "┌─ GRAPHU // DEPTH_00",
  "│  + · · ·",
  "│",
  "│  [SEED_IN]",
  "│  : 44.1kHz",
  "│",
  "├─ EDGE // 01",
  "│  + · · ·",
  "│",
  "│  [MBID_MAP]",
  "│  : TAG_REL",
  "│",
  "├─ SYNC // 02",
  "│  + · · ·",
  "│",
  "└─ EOF // _",
].join("\n");

const RAIL_RIGHT = [
  "00 // INPUT ─┐",
  "· · · +  │",
  "         │",
  "[DEG:02]  │",
  "SIM:0.87  │",
  "         │",
  "01 // GRAPH ─┤",
  "· · · +  │",
  "         │",
  "[CLUSTER] │",
  "RANK:PR   │",
  "         │",
  "02 // SAVED ─┤",
  "· · · +  │",
  "         │",
  "_ // END ─┘",
].join("\n");

const WAVE_FRAME_MS = 90;

interface AsciiBackdropProps {
  /** En la portada el vinilo arranca bajo el hero para no competir con el video 3D de audífonos. */
  variant?: "landing" | "app";
}

interface ForegroundLayer {
  el: HTMLElement;
  speedY: number;
  speedX: number;
  clampY: number;
  clampX: number;
  anchor: "center" | "top";
  minWidth: number;
  naturalTop: number;
  height: number;
  appliedX: number;
  appliedY: number;
}

/**
 * Fondo decorativo ASCII fijo multicapa + motor parallax sin lecturas de layout durante el scroll.
 * El contenedor padre debe tener `relative isolate` (o equivalente).
 */
export function AsciiBackdrop({ variant = "app" }: AsciiBackdropProps) {
  const railLeftRef = useRef<HTMLPreElement>(null);
  const railRightRef = useRef<HTMLPreElement>(null);
  const vinylWrapRef = useRef<HTMLDivElement>(null);
  const waveRef = useRef<HTMLPreElement>(null);
  const constellationRef = useRef<HTMLPreElement>(null);
  const constellationAltRef = useRef<HTMLPreElement>(null);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const reducedMedia = window.matchMedia?.("(prefers-reduced-motion: reduce)");

    let waveTimer: ReturnType<typeof setInterval> | null = null;
    const startWave = () => {
      if (waveTimer || reducedMedia?.matches) return;
      const start = performance.now();
      waveTimer = setInterval(() => {
        if (document.hidden || !waveRef.current) return;
        waveRef.current.textContent = asciiWave((performance.now() - start) / 1000);
      }, WAVE_FRAME_MS);
    };
    const stopWave = () => {
      if (waveTimer) {
        clearInterval(waveTimer);
        waveTimer = null;
      }
    };

    let layers: ForegroundLayer[] = [];
    let maxScrollY = 0;

    const collectLayers = () => {
      const nodes = document.querySelectorAll<HTMLElement>("[data-parallax], [data-parallax-x]");
      const prevMap = new Map(layers.map((item) => [item.el, item]));
      layers = Array.from(nodes)
        .filter((el) => !el.closest(".graph-canvas"))
        .map((el) => {
          const prev = prevMap.get(el);
          const minWidth =
            el.dataset.parallaxDesktop === "true"
              ? 1021
              : el.dataset.parallaxTablet === "true"
                ? 761
                : 0;
          const clampYAttr = Number(el.dataset.parallaxClamp);
          const clampXAttr = Number(el.dataset.parallaxClampX);
          const baseClampY = Number.isFinite(clampYAttr) && clampYAttr > 0 ? clampYAttr : 36;
          const baseClampX = Number.isFinite(clampXAttr) && clampXAttr > 0 ? clampXAttr : baseClampY;
          return {
            el,
            speedY: Number(el.dataset.parallax ?? 0),
            speedX: Number(el.dataset.parallaxX ?? 0),
            clampY: baseClampY,
            clampX: baseClampX,
            anchor: el.dataset.parallaxAnchor === "top" ? "top" : "center",
            minWidth,
            naturalTop: prev?.naturalTop ?? 0,
            height: prev?.height ?? 0,
            appliedX: prev?.appliedX ?? 0,
            appliedY: prev?.appliedY ?? 0,
          };
        });
    };

    const measure = () => {
      collectLayers();
      const scrollY = window.scrollY;
      const vh = window.innerHeight || 800;
      maxScrollY = Math.max(0, document.documentElement.scrollHeight - vh);
      for (const layer of layers) {
        const rect = layer.el.getBoundingClientRect();
        layer.naturalTop = rect.top + scrollY - layer.appliedY;
        layer.height = rect.height;
      }
    };

    const resetTransforms = () => {
      for (const layer of layers) {
        layer.el.style.transform = "";
        layer.appliedX = 0;
        layer.appliedY = 0;
      }
      for (const ref of [
        railLeftRef,
        railRightRef,
        vinylWrapRef,
        waveRef,
        constellationRef,
        constellationAltRef,
      ]) {
        if (ref.current) ref.current.style.transform = "";
      }
    };

    // Sin lecturas de DOM: solo aritmética sobre métricas cacheadas y escrituras GPU en el mismo frame que Lenis.
    const render = () => {
      if (reducedMedia?.matches) {
        resetTransforms();
        return;
      }

      const scrollY = window.scrollY;
      const vh = window.innerHeight || 800;
      const vw = window.innerWidth || 1280;
      const cycleSpan = Math.max(vh + 560, 1320);

      // Plano 1 (lejano): rieles de coordenadas estilo Ratatui
      const railSpan = Math.max(vh + 420, 1100);
      const railLeftY = wrapBackdropOffset(vh * 0.14, scrollY, -0.09, railSpan, 240);
      const railRightY = wrapBackdropOffset(vh * 0.48, scrollY, -0.12, railSpan, 240);
      if (railLeftRef.current) {
        railLeftRef.current.style.transform = `translate3d(0, ${railLeftY.toFixed(1)}px, 0)`;
      }
      if (railRightRef.current) {
        railRightRef.current.style.transform = `translate3d(0, ${railRightY.toFixed(1)}px, 0)`;
      }

      // Plano 2 (cercano): vinilo ASCII con rotación acoplada al scroll
      const vinylBase = variant === "landing" ? vh * 0.68 : vh * 0.12;
      const vinylY = wrapBackdropOffset(vinylBase, scrollY, -0.34, cycleSpan, 340);
      const vinylX = Math.sin(scrollY / 520) * 14;
      const vinylScrubDeg = (scrollY * 0.085) % 360;
      if (vinylWrapRef.current) {
        vinylWrapRef.current.style.transform = `translate3d(${vinylX.toFixed(1)}px, ${vinylY.toFixed(1)}px, 0) rotate(${vinylScrubDeg.toFixed(1)}deg)`;
      }

      // Plano 3 (medio): onda de audio ASCII con deriva diagonal suave
      const waveBase = variant === "landing" ? vh * 0.56 : vh * 0.58;
      const waveY = wrapBackdropOffset(waveBase, scrollY, -0.22, cycleSpan, 260);
      const waveX = Math.cos(scrollY / 620) * 18;
      if (waveRef.current) {
        waveRef.current.style.transform = `translate3d(${waveX.toFixed(1)}px, ${waveY.toFixed(1)}px, 0)`;
      }

      // Plano 4 (medio-profundo): constelaciones de nodos de grafo desfasadas medio ciclo
      const constY = wrapBackdropOffset(
        variant === "landing" ? vh * 1.08 : vh * 0.76,
        scrollY,
        -0.26,
        cycleSpan,
        240,
      );
      const constAltY = wrapBackdropOffset(
        variant === "landing" ? vh * 1.42 : vh * 0.34,
        scrollY,
        -0.17,
        cycleSpan,
        240,
      );
      if (constellationRef.current) {
        constellationRef.current.style.transform = `translate3d(${(-waveX * 0.6).toFixed(1)}px, ${constY.toFixed(1)}px, 0)`;
      }
      if (constellationAltRef.current) {
        constellationAltRef.current.style.transform = `translate3d(${(waveX * 0.5).toFixed(1)}px, ${constAltY.toFixed(1)}px, 0)`;
      }

      // Planos de primer plano acotados ([data-parallax] / [data-parallax-x])
      for (const layer of layers) {
        if (vw < layer.minWidth) {
          if (layer.appliedX !== 0 || layer.appliedY !== 0) {
            layer.el.style.transform = "";
            layer.appliedX = 0;
            layer.appliedY = 0;
          }
          continue;
        }
        const y = layer.speedY
          ? parallaxOffset(
              layer.naturalTop,
              layer.height,
              vh,
              layer.speedY,
              scrollY,
              layer.clampY,
              layer.anchor,
              maxScrollY,
            )
          : 0;
        const x = layer.speedX
          ? parallaxOffset(
              layer.naturalTop,
              layer.height,
              vh,
              layer.speedX,
              scrollY,
              layer.clampX,
              layer.anchor,
              maxScrollY,
            )
          : 0;
        layer.appliedX = x;
        layer.appliedY = y;
        layer.el.style.transform = `translate3d(${x.toFixed(1)}px, ${y.toFixed(1)}px, 0)`;
      }
    };

    const handleResize = () => {
      measure();
      render();
    };

    const handleMotionPreference = () => {
      if (reducedMedia?.matches) {
        stopWave();
        resetTransforms();
      } else {
        startWave();
        measure();
        render();
      }
    };

    measure();
    render();
    startWave();

    window.addEventListener("scroll", render, { passive: true });
    window.addEventListener("resize", handleResize, { passive: true });
    reducedMedia?.addEventListener?.("change", handleMotionPreference);

    let resizeObserver: ResizeObserver | null = null;
    if (typeof ResizeObserver !== "undefined" && document.body) {
      let lastBodyHeight = document.body.offsetHeight;
      resizeObserver = new ResizeObserver(() => {
        const nextHeight = document.body.offsetHeight;
        if (Math.abs(nextHeight - lastBodyHeight) > 2) {
          lastBodyHeight = nextHeight;
          measure();
          render();
        }
      });
      resizeObserver.observe(document.body);
    }

    return () => {
      stopWave();
      window.removeEventListener("scroll", render);
      window.removeEventListener("resize", handleResize);
      reducedMedia?.removeEventListener?.("change", handleMotionPreference);
      resizeObserver?.disconnect();
      resetTransforms();
    };
  }, [variant]);

  return (
    <div aria-hidden="true" className={styles.backdrop}>
      <pre ref={railLeftRef} className={`${styles.layer} ${styles.railLeft}`}>
        {RAIL_LEFT}
      </pre>
      <pre ref={railRightRef} className={`${styles.layer} ${styles.railRight}`}>
        {RAIL_RIGHT}
      </pre>
      <div ref={vinylWrapRef} className={`${styles.layer} ${styles.vinylWrap}`}>
        <pre className={`${styles.vinylPre} ${styles.vinylSpin}`}>{VINYL}</pre>
      </div>
      <pre ref={waveRef} className={`${styles.layer} ${styles.wavePre}`}>
        {asciiWave(0)}
      </pre>
      <pre ref={constellationRef} className={`${styles.layer} ${styles.constellationPre}`}>
        {CONSTELLATION}
      </pre>
      <pre
        ref={constellationAltRef}
        className={`${styles.layer} ${styles.constellationPre} ${styles.constellationSecondary}`}
      >
        {CONSTELLATION}
      </pre>
    </div>
  );
}
