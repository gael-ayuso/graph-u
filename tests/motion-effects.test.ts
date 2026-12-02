import { afterEach, describe, expect, it, vi } from "vitest";

import { scrambleText } from "@/components/shared/text-scramble";
import {
  asciiConstellation,
  asciiVinyl,
  asciiWave,
  parallaxOffset,
  wrapBackdropOffset,
} from "@/components/shared/parallax";

describe("parallaxOffset", () => {
  it("is zero at the viewport center and smoothly bounds displacement within ±maxShift", () => {
    expect(parallaxOffset(400, 200, 1000, 0.5, 0)).toBe(0);
    expect(parallaxOffset(900, 200, 1000, 0.5, 0)).toBe(250);
    const positiveClamped = parallaxOffset(2400, 200, 1000, 0.5, 0, 28);
    const negativeClamped = parallaxOffset(2400, 200, 1000, -0.5, 0, 28);
    expect(positiveClamped).toBeGreaterThan(27.9);
    expect(positiveClamped).toBeLessThanOrEqual(28);
    expect(negativeClamped).toBeLessThan(-27.9);
    expect(negativeClamped).toBeGreaterThanOrEqual(-28);
  });

  it("starts top-anchored hero layers at exact 0px and reaches bottom-of-page elements cleanly", () => {
    expect(parallaxOffset(340, 220, 640, -0.16, 0, 42, "top")).toBe(-0);
    expect(parallaxOffset(340, 220, 640, -0.16, 150, 42, "top")).toBeLessThan(-20);
    expect(parallaxOffset(340, 220, 640, -0.16, 2000, 42, "top")).toBeGreaterThanOrEqual(-42);
    // Element near bottom of document crosses 0 and reverses before maxScrollY
    const beforeBottom = parallaxOffset(3150, 180, 860, -0.36, 2100, 72, "center", 2680);
    const atBottom = parallaxOffset(3150, 180, 860, -0.36, 2680, 72, "center", 2680);
    expect(beforeBottom).toBeLessThan(0);
    expect(atBottom).toBeGreaterThan(0);
  });
});

describe("wrapBackdropOffset", () => {
  it("wraps fixed ASCII backdrop layers seamlessly within [-margin, span - margin)", () => {
    const first = wrapBackdropOffset(200, 0, -0.34, 1400, 280);
    const wrapped = wrapBackdropOffset(200, 4800, -0.34, 1400, 280);
    expect(first).toBe(200);
    expect(wrapped).toBeGreaterThanOrEqual(-280);
    expect(wrapped).toBeLessThan(1400 - 280);
  });
});

describe("scrambleText", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("scrambles letters but keeps spaces, then restores the original text", async () => {
    let now = 0;
    const frames: FrameRequestCallback[] = [];
    vi.stubGlobal("performance", { now: () => now });
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => frames.push(cb));

    const node = { textContent: "Crear cuenta " } as Text;
    const done = scrambleText(node, () => 0);

    now = 100;
    frames.shift()!(now);
    expect(node.textContent).not.toBe("Crear cuenta ");
    expect(node.textContent).toHaveLength("Crear cuenta ".length);
    expect(node.textContent![5]).toBe(" ");

    now = 450;
    frames.shift()!(now);
    await done;
    expect(node.textContent).toBe("Crear cuenta ");
    expect(frames).toHaveLength(0);
  });

  it("stops and keeps the new text when React changes it mid-scramble", async () => {
    let now = 0;
    const frames: FrameRequestCallback[] = [];
    vi.stubGlobal("performance", { now: () => now });
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => frames.push(cb));

    const node = { textContent: " Pausar" } as Text;
    const done = scrambleText(node, () => 0);
    now = 100;
    frames.shift()!(now);

    node.textContent = " Reanudar";
    now = 200;
    frames.shift()!(now);
    await done;
    expect(node.textContent).toBe(" Reanudar");
    expect(frames).toHaveLength(0);
  });
});

describe("asciiVinyl", () => {
  it("draws a round record with a rim and an empty center hole", () => {
    const rows = asciiVinyl(80, 48).split("\n");
    expect(rows).toHaveLength(48);
    expect(rows[0]).toMatch(/^ {20,}@+$/);
    expect(rows[24]).toContain("@");
    expect(rows[24][40]).toBe(" ");
  });
});

describe("asciiWave", () => {
  it("draws symmetric bars over a center line and changes over time", () => {
    const rows = asciiWave(0, 110, 15).split("\n");
    expect(rows).toHaveLength(15);
    expect(rows[7]).toMatch(/^[#-]+$/);
    expect(rows[0]).toBe(rows[14]);
    expect(asciiWave(0.5)).not.toBe(asciiWave(0));
  });
});

describe("asciiConstellation", () => {
  it("draws connected graph nodes and similarity edges", () => {
    const art = asciiConstellation();
    expect(art).toContain("SEED_01");
    expect(art).toContain("BRIDGE");
  });
});
