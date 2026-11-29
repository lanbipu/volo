import { describe, expect, it } from "vitest";
import {
  backgroundResidue,
  coreLeakage,
  edgeBandSad,
  gradErr,
  mad,
} from "./metrics";

describe("keyer metrics Float32 quantization boundaries", () => {
  it("does not misclassify Float32(1/255) pure-background pixels as edge band", () => {
    const w = 16;
    const h = 16;
    const n = w * h;
    // IEEE-754 Float32(1/255) = 0.003921568859368563 > Float64(1/255) = 0.00392156862745098.
    // Previously `gt[i] > 1/255` flagged EVERY 1/255 pixel as fractional foreground/edge.
    const gt = new Float32Array(n).fill(1 / 255);
    const pred = new Float32Array(n).fill(0);
    // Add a tiny 2x2 opaque core in the center so only the true border is edge band.
    for (let y = 7; y <= 8; y++) {
      for (let x = 7; x <= 8; x++) {
        gt[y * w + x] = 1;
        pred[y * w + x] = 0.5;
      }
    }
    const edge = edgeBandSad(pred, gt, w, h);
    // True 3x3-dilated edge around the 2x2 square has 16 pixels (4 core @ 0.5 err + 12 ring @ 1/255 err):
    // average ~ 0.128. With the old bug, all 196 interior pixels were included, diluting edge to ~0.013!
    expect(edge).toBeGreaterThan(0.1);
    expect(backgroundResidue(new Float32Array(n).fill(0.25), new Float32Array(n).fill(1 / 255))).toBeCloseTo(
      0.25,
      5,
    );
    expect(coreLeakage(new Float32Array(n).fill(0.8), new Float32Array(n).fill(254 / 255))).toBeCloseTo(
      0.2,
      5,
    );
    // Uniform Float32(254/255) foreground and 0 vs 1/255 neighbor noise must NOT form edge-band pixels.
    expect(edgeBandSad(new Float32Array(n).fill(0.5), new Float32Array(n).fill(254 / 255), w, h)).toBe(0);
    const jitterBg = new Float32Array(n);
    for (let i = 0; i < n; i++) jitterBg[i] = i % 2 === 0 ? 0 : 1 / 255;
    expect(edgeBandSad(new Float32Array(n).fill(0.5), jitterBg, w, h)).toBe(0);
  });

  it("computes exact zero error on identical alpha maps", () => {
    const w = 8;
    const h = 8;
    const a = new Float32Array(w * h);
    for (let i = 0; i < a.length; i++) a[i] = i / (a.length - 1);
    expect(mad(a, a)).toBe(0);
    expect(gradErr(a, a, w, h)).toBe(0);
    expect(edgeBandSad(a, a, w, h)).toBe(0);
  });
});
