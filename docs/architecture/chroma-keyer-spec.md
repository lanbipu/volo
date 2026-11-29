# Chroma Keyer v2 算法规格（UE/HLSL 移植真相源）

> 实现：`src/features/tools/keyer/`（WGSL + strict TypeScript）。本档与代码同步维护。
> 定位：Clean-Plate-First 实时 keyer；重点验收发丝、半透明、快速运动和 image-based 动态 plate。

## ① 管线图（v2 实况）

```text
<video>/<img> ──copyExternalImageToTexture──▶ srcTex (rgba8unorm-srgb; sample -> scene-linear)
  P1 denoise_temporal : srcTex + hist[1-p] ─▶ hist[p] (rgba16f, a=relative-motion)
  P2 denoise_spatial  : hist[p] ─▶ dn (rgba16f, luma-guided YCoCg chroma bilateral)
  P0 dynamic plate    : dn ─▶ 1/2 mask/pull-push ─▶ plate EMA ping-pong ─▶ plateFull
  P3 key v2           : dn + plate ─▶ matteRaw (rg16f: r=linear-clipped soft, g=raw)
  P4 matte_post v2    : matteRaw + matte history + motion ─▶ matteTex + mHist[p] (r16f MRT)
  P6 despill v2       : dn + matteTex + plate ─▶ fgTex (rgba16f premultiplied)
  P7 composite        : fg/matte/dn/plate/raw ─▶ canvas
```

- 工作空间统一为 scene-linear；内部 foreground 为 premultiplied。
- v1 的 1/4-res `edge_pre/edge_extend` core 借色链被条件跳过：reference 评审未证明收益，且会破坏发丝颜色。
- 动态 plate 的所有纹理、pipeline 和 bind group 在尺寸变化时一次预分配；逐帧只编码 pass，不创建纹理。
- `plateMode=2` 每帧执行半分辨率 pull-push。最粗 1x1 alpha 是背景覆盖率；覆盖率 `<0.08` 时冻结 plate history。
- video 继续由 `requestVideoFrameCallback` 驱动；`resetHistory()` 用于 case/scene-cut 隔离。

## ② Params / cbuffer（固定 80B）

`packParams()` 顺序 = WGSL `Params` = UE/HLSL cbuffer；不得插队重排。

| index | field | range | default | semantics |
|---:|---|---:|---:|---|
| 0–2 | `keyColor` | — | `(0.15,0.6,0.15)` | scene-linear sampled screen color |
| 3 | `balance` | 0–1 | 0.5 | Vlahos R/B balance |
| 4 | `blackClip` | 0–0.5 | **0.03** | linear soft matte black clip |
| 5 | `whiteClip` | 0.5–1 | **0.95** | linear soft matte white clip |
| 6 | `softness` | 0.4–3 | 1 | gamma only; does not replace linear clip |
| 7 | `shrink` | -3–3 | 0 | matte erode/dilate mix |
| 8 | `feather` | 0–1.5 | **0** | fixed-1px Gaussian mix; motion adds up to 0.75 |
| 9 | `despillStrength` | 0–1 | 0.8 | residual spill suppression |
| 10 | `despillBalance` | 0–1 | 0.5 | residual spill R/B balance |
| 11 | `lumaRestore` | 0–1 | 0.5 | neutral premult luma restore |
| 12 | `denoise` | 0–1 | 0.4 | temporal/spatial denoise |
| 13 | `matteStab` | 0–1 | 0.5 | clamped-history weight |
| 14 | `plateMode` | 0/1/2 | 0 | keyColor / static-or-estimated / dynamic |
| 15 | `viewMode` | 0–5 | 0 | result / matte / source / wipe / plate / raw |
| 16 | `wipe` | 0–1 | 0.5 | wipe position |
| 17 (`_p0`) | `despot` | 0–1 | **0** | optional 3x3 median blend |
| 18 (`_p1`) | `conditionalStrength` | 0–1 | **0** | reserved refine/guard hook; both candidates rejected (see below) |
| 19 (`_p2`) | padding | — | 0 | 80B alignment |

Defaults come from the aligned v2 linear-light 12-case NumPy scan (`blackClip 0.03`, `whiteClip 0.95`). Both conditional candidates were **re-evaluated after fixing the refine core-color estimate** (the old `soft>0.92` mask collapsed to empty on `case08` → the refine branch was a silent no-op; now the estimate is a `min3(hardClip(raw))`-weighted spatial mean with an empty-weight no-op fallback) and rejected on real data:

- **refine (two-pass re-solve):** now genuinely fixes opaque-core cases (`case08_blonde` mad 0.0050→0.0021, coreLeak 0.0044→0.000023; `case12_greenish` mad 0.0373→0.0147, coreLeak 0.253→0.097) — but **catastrophically breaks genuinely transparent foregrounds** (`case03_bottle`, `case09_glass` ~5–8× worse mad/edge), because re-solving alpha from an estimated opaque foreground color destroys real partial-alpha gradients. Fails per-case non-regression.
- **guard (same-color residual):** at every scanned threshold (`0.035/0.10`, `0.05/0.15`, `0.07/0.2`) it fixes only `case12_greenish` while regressing 10–11 of the other cases 2–20× (edge/flicker especially). The same-color guard cannot separate `case12`'s greenish subject from legitimate green content without per-case tuning.

Both stay disabled (`conditionalStrength=0`); `_p1` remains a reserved slot for a future per-region (not global) gate.

## ③ Pass 数学定义

### P1 relative-motion temporal denoise

```text
Y = dot(cur, Rec.709)
relative = distance(cur, hist) / (Y + 0.05)
motion = smoothstep(0.04, 0.22, relative)
blend = max(1 - denoise*0.9, motion)
out = mix(hist, cur, blend)
```

The alpha channel carries `motion` into P4. Relative distance avoids the v1 fixed-linear threshold failing in dark pixels.

### P2 luma-guided chroma reconstruction

Y is preserved. Co/Cg use a 3x3 joint bilateral:

```text
w = chromaWeight(deltaCoCg, 0.08*denoise)
  * lumaWeight(deltaY, 0.025 + 0.08*denoise)
```

This is the deterministic 4:2:2/4:2:0 edge-reconstruction path; it does not claim to undo all codec loss.

### P3 Clean-Plate-First linear key

`d(c)=c.g-mix(c.r,c.b,balance)`.

```text
dKey = d(keyColor)
dPlate = d(plate(uv))
plateConfidence = clamp((dPlate - 0.15*dKey)/(0.35*dKey), 0, 1)
dRef = mix(dKey, dPlate, plateConfidence)
raw = 1 - clamp(d(src)/max(dRef,1e-4), 0, 1)
soft = clamp((raw-blackClip)/(whiteClip-blackClip), 0, 1)^softness
```

`plateConfidence` provides per-pixel Color Key fallback when a plate pixel is invalid/suspicious. `smoothstep` is deliberately absent so mixed-pixel alpha remains linear.

### P4 soft/core + TAA-clamped matte

- soft base is the untouched P3 `soft`; median enters only through `despot` (`_p0`, default 0).
- taps are fixed at 1px and independent from feather; the 3x3 neighborhood of `matteRaw` (`r=soft`, `g=raw`) is fetched once (9 taps) and shared across erode/dilate, core, feather, and TAA clamp.
- core is an eroded hard clip of `raw`, attenuated by `(1-motion)` so it cannot fill fast-motion soft coverage.
- `final=max(soft,core)`; core fills opaque interiors but cannot replace trustworthy soft edges.
- `shrink < 0` dilates using `max(mx, a)` (never shrinking core-filled interiors); `shrink > 0` erodes soft fringes via `max(mn, core)` so positive shrink never punches holes inside solid core-filled interiors.
- feather is a fixed 3x3 Gaussian mix, `clamp(feather + 0.75*motion,0,1.5)`.
- history is clamped to `[mn, max(mx, a)]` before EMA; disoccluded/moving structure cannot leave an unconstrained trail, and static frames are strictly idempotent (core-filled pixels are not pulled down by pre-core `soft` maxima).

### P6 plate un-mix despill

```text
B = confident plate pixel, otherwise keyColor
t = min(1-a, C.g/max(B.g,epsilon))
fgPre = max(C - t*B, 0)
fgPre *= step(epsilon,a)
```

Residual green above the R/B limit is then suppressed in premultiplied space and neutral luma is restored. The alpha-zero gate is mandatory: without it, plate mismatch leaks colored residue into transparent background.

### P7 composite (display encoding)

- Scene-linear color outputs (`viewMode` 0 result / 2 source / 3 wipe / 4 plate) apply the exact piecewise IEC 61966-2-1 Linear → sRGB OETF before writing to the `bgra8unorm` canvas; the backdrop checkerboard is authored in scene-linear (`0.0395 / 0.0844`) so OETF encodes it to dark sRGB (`~0.22 / 0.32`).
- Diagnostic matte views (`viewMode` 1 matte / 5 raw matte) remain linear so alpha values read proportionally to coverage.

### P0 dynamic plate

1. half-resolution green-dominant mask, premultiplied by validity (`platePyr[0]`);
2. downsample to 1x1 coverage, then continuous Gortler pull-push fill back to half resolution (`coarseColor = coarse.rgb / max(coarse.a, 1e-4)`, blended as `fine.rgb + (1 - w) * coarseColor` with `w = clamp(fine.a, 0, 1)` to eliminate binary seam steps at 0.05);
3. ping-pong EMA at half resolution: coverage `<0.08` freezes (and keeps `initialized = 0` on frame 0 so a black uninitialized texture can never be latched as valid); only background-valid pixels (`platePyr[0].a >= 0.5`) update history (or initialize on the first valid frame when `history.a < 0.5`) so foreground pull-push bleed cannot contaminate the plate; update rate is a smooth **per-pixel** ramp combining `baseRate = clamp(0.08 + relativeChange*4, 0.08, 0.25)` with `smoothstep(0.01, 0.08, relativeChange)` toward `1.0` (ref and WGSL share this exact formula);
4. bilinear upsample to `plateFull`, consumed by P3/P6/P7 in the same command encoder. Calling `estimatePlate()` or `clearPlate()` zeroes both `plateHistory` ping-pong textures so re-entering dynamic mode starts cleanly from an uninitialized state.

## ④ WGSL → HLSL / UE notes

- `matteRaw` is `rg16float` (`r=soft`, `g=raw`); preserve both channels in RDG.
- sRGB input sampling must decode to linear; do not composite or solve alpha in encoded RGB.
- `Params` remains an 80-byte cbuffer. `_p0` and `_p1` are real data slots, not new fields appended after the buffer.
- dynamic plate histories map to persistent external RDG textures. Rebind key/despill/composite whenever the active static texture changes.
- alpha-zero un-mix gating and neighborhood history clamp are correctness requirements, not optional optimizations.
- UV origin is top-left in this implementation; preserve orientation when porting the fullscreen triangle.

## ⑤ Diagnostics and verification

`viewMode`: `0 result`, `1 matte`, `2 source`, `3 wipe`, `4 plate`, `5 raw matte`.

Objective files:

- generator: `scripts/keyer/gen_testset.py` (12 cases, scene-linear compositing, `fgpre` GT);
- reference: `scripts/keyer/ref_pipeline.py`;
- gate: `scripts/keyer/check_report.py` (per-case × per-metric);
- current baseline: `scripts/keyer/baseline.json`.

Metrics are MAD, gradient error, Edge-band SAD, premult scene-linear `fgErr`, Background Residue, Core Leakage, and motion-compensated alpha flicker.

## ⑥ Known boundaries / backlog

- `baseline.json` holds the previous M3 Max WKWebView WebGPU bench captured before the P0/P4/P7 shader & `metrics.ts` Float32 boundary fixes (`EPS_BG = 1.5/255`, `EPS_FG = 253.5/255`). Earlier `Float32(1/255) > Float64(1/255)` (and `Float32(254/255) < Float64(254/255)`) misclassified quantized `1/255` and `254/255` edge-adjacent pixels into the JS `edge` band, and stale pre-core TAA clamping hid `hardClip` over-boost on translucent objects (restoring static TAA idempotence reveals `case03_bottle.edge` `0.0498 → 0.0721` while cutting overall `AGG.mad` by 10% and `AGG.coreLeak` by 28.5% without re-tuning `hardClip`). `report-v2-ref.json` has been updated from the fixed `ref_pipeline.py`; `baseline.json` should be re-captured in the native App on M3 Max to reflect the fixed `metrics.ts` and post-core TAA clamp.
- Dynamic plate is image-based. Long-lived occlusion is inferred/frozen, not ground truth; tracked 3D Cyclorama projection remains phase two.
- `case12_greenish` remains a documented weakness: the same-color guard was re-scanned across three thresholds and rejected each time (fixes only `case12`, regresses 10–11 other cases). A global guard cannot solve it; a per-region gate is the open path.
- Transparent foregrounds (`case03_bottle`, `case09_glass`) are a documented refine boundary: the two-pass re-solve that fixes opaque-core cases destroys their partial-alpha gradients, so refine is not globally safe and stays disabled.
- AI uncertain-band refinement, Shadow Matte, OCIO, SDI/NDI, 4K60 and 8h soak remain backlog.
- 8-bit PNG introduces an approximately 0.001–0.002 metric floor; tiny-alpha straight RGB is inherently noisy, so validation uses premult `fgErr`.
- HEVC/ProRes fixture files remain v1-physics artifacts; only H.264 is regenerated for v2.
