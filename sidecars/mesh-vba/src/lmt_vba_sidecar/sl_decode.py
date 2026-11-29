"""Structured-light decode: recorded capture -> provenance-stamped correspondences.

  1. load frames (video via VideoCapture, or a directory of images)
  2. segment the code region using the bright full-screen white sentinels
  3. index plateaus (each held frame = one plateau); plateau[0] = all-on anchor,
     plateau[1..] = the total_bits code frames
  4. seed every dot location from the anchor (so the all-off id=0 is found too)
  5. read each seeded dot's on/off across code plateaus -> binary+parity -> id
  6. write a CorrespondenceFile with provenance (screen_id, sl_meta_sha256, ...)
All identity decisions are black/white (gamma-immune); the anchor removes any
dependence on a dot being lit in some code frame, and on any screen corner.
"""
from __future__ import annotations

import hashlib
import json
import pathlib

import cv2
import numpy as np

from lmt_vba_sidecar.dpx import read_dpx_gray10
from lmt_vba_sidecar.io_utils import write_event
from lmt_vba_sidecar.ipc import DecodeStructuredLightInput, ErrorEvent
from lmt_vba_sidecar.sl_codec import decode_bits

_IMG_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff")
_DPX_EXT = ".dpx"


def _read_frame_file(f: pathlib.Path) -> np.ndarray:
    # cv2 cannot decode 10-bit DPX (returns None); route .dpx through our parser.
    if f.suffix.lower() == _DPX_EXT:
        return read_dpx_gray10(f)
    img = cv2.imread(str(f), cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise ValueError(f"unreadable frame: {f} (corrupt or unsupported format)")
    return img


def _is_self_produced(f: pathlib.Path) -> bool:
    return ".debug." in f.name or f.name.startswith(".")


def load_frames(input_path: str) -> list[np.ndarray]:
    p = pathlib.Path(input_path)
    if p.is_dir():
        candidates = sorted(
            f for f in p.iterdir()
            if not _is_self_produced(f)
            and (f.suffix.lower() in _IMG_EXTS or f.suffix.lower() == _DPX_EXT)
        )
        exts = {f.suffix.lower() for f in candidates}
        if len(exts) > 1:
            by_ext = {e: [f.name for f in candidates if f.suffix.lower() == e] for e in exts}
            raise ValueError(
                f"frame directory contains mixed extensions {sorted(exts)}; "
                f"use a single format per directory. Files: {by_ext}")
        return [_read_frame_file(f) for f in candidates]
    if p.suffix.lower() == _DPX_EXT:          # single .dpx = one frame (still format)
        return [read_dpx_gray10(p)]
    cap = cv2.VideoCapture(str(p))
    frames: list[np.ndarray] = []
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        frames.append(cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY))
    cap.release()
    return frames


def frames_full_scale(frames: list[np.ndarray]) -> float:
    """Full-scale intensity for a frame set: 255 for 8-bit sources, 1023 for the
    10-bit DPX path (FIX-14). Mixed bit depths in one sequence would silently
    skew every absolute threshold, so they are refused."""
    dtypes = {f.dtype for f in frames}
    if len(dtypes) != 1:
        raise ValueError(f"mixed frame bit depths in one sequence: {sorted(map(str, dtypes))}")
    dt = dtypes.pop()
    if dt == np.uint8:
        return 255.0
    if dt == np.uint16:
        return 1023.0
    raise ValueError(f"unsupported frame dtype {dt}")


def derive_screen_roi(frames: list[np.ndarray]) -> tuple[int, int, int, int]:
    """Pass 1: per-pixel temporal range (max-min) over the whole clip -> screen ROI.

    The screen rectangle is swept by the white sentinel + blinking dots, so it is
    a SOLID high-activity region. Off-screen movers (person/car) are thin, sparse,
    non-solid blobs. We threshold the activity map at a fixed fraction of its peak,
    keep the largest solid (well-filled) component, and return its bounding box.
    Brightness never enters the decision.

    Known limitation: the threshold is a fraction of the GLOBAL peak temporal
    range, so a DIM/oblique screen filmed alongside a BRIGHTER off-screen MOVING
    object (whose motion dominates the peak) can fall below the cut and be missed.
    For that case pass an explicit --screen-roi X,Y,W,H (manual override)."""
    stack = np.stack(frames).astype(np.int32)
    # Keep native depth (FIX-14: 10-bit activity can exceed 255 — a uint8 cast
    # here would wrap); all downstream thresholds are relative to a_max.
    activity = stack.max(axis=0) - stack.min(axis=0)
    a_max = int(activity.max())
    if a_max == 0:
        raise ValueError("no temporal activity; nothing blinks (static clip?)")
    # Threshold at a fixed fraction of peak activity, NOT Otsu: when the screen
    # fills the camera frame (the canonical case), the whole activity map is
    # uniformly high (unimodal), and Otsu carves that uniform region into specks.
    # "Changed by > half the peak range" cleanly marks the swept screen region.
    mask = (activity > max(1, a_max // 2)).astype(np.uint8) * 255  # mask is binary, depth-free
    n, _lbl, stats, _cent = cv2.connectedComponentsWithStats(mask, connectivity=8)
    # A screen ROI is BOTH solid (bbox well-filled) AND large; off-screen movers
    # are tiny specks that are individually "100% filled" but cover a negligible
    # fraction of the frame. Keep the largest-area solid component and reject if
    # it is still too small to be a screen.
    frame_area = float(activity.shape[0] * activity.shape[1])
    best: tuple[int, int, int, int] | None = None
    best_area = 0
    for i in range(1, n):
        x, y, w, h, area = (int(stats[i][c]) for c in range(5))
        if w < 4 or h < 4:
            continue
        fill = area / float(w * h)        # how solidly the bbox is filled
        if fill < 0.5:                    # not a solid rectangle
            continue
        if area > best_area:
            best_area, best = area, (x, y, w, h)
    if best is None or best_area < 0.01 * frame_area:   # only thin/small movers
        raise ValueError(
            "could not auto-derive a solid screen ROI from temporal activity; "
            "pass --screen-roi X,Y,W,H to specify it manually")
    return best


def segment_code_region(frames: list[np.ndarray], *, sentinel_threshold: float,
                        roi: tuple[int, int, int, int] | None = None) -> tuple[int, int]:
    """Code region = ONE cycle: the frames between the first white-sentinel RUN
    and the NEXT one. Robust to three real-world capture shapes:
      - single playthrough: [sentinel, code, sentinel] -> the region between them.
      - LOOPED capture: [sentinel, cycle, sentinel, cycle, ...] (e.g. disguise
        looping the .seq); we take the FIRST complete inter-sentinel cycle rather
        than spanning every loop (which would make index_plateaus see N*cycles).
      - a recording that STARTS mid-cycle (missed the opening sentinel): as long
        as it contains >= 2 sentinel runs, the first complete cycle is recovered.
    Each sentinel spans a CONTIGUOUS bright run (held frames, or two adjacent
    loop-boundary whites), so we work in runs, not single bright frames."""
    def _crop(f: np.ndarray) -> np.ndarray:
        if roi is None:
            return f
        x, y, w, h = roi
        return f[y:y + h, x:x + w]
    mb = np.array([float(_crop(f).mean()) for f in frames])

    def _bright_runs(cut: float) -> list[tuple[int, int]]:
        bright = mb > cut
        found: list[tuple[int, int]] = []     # contiguous bright runs = sentinels
        i, n = 0, len(frames)
        while i < n:
            if bright[i]:
                j = i
                while j < n and bright[j]:
                    j += 1
                found.append((i, j))
                i = j
            else:
                i += 1
        return found

    full_scale = frames_full_scale(frames)
    runs = _bright_runs(sentinel_threshold * full_scale)
    if len(runs) < 2:
        # Oblique screens: the ROI is the projected quad's BOUNDING BOX, whose
        # corners are off-screen black — a white sentinel then fills only the
        # quad (ROI mean ≈ fill_ratio × full scale) and can miss the absolute
        # cut. Retry relative to the clip's brightest frame (the sentinel
        # itself): anchor/code frames are sparse dots, far dimmer.
        # Absolute floor on the brightest frame: a real sentinel filling even a
        # modest fraction of the bbox clears 0.3×full scale, while a clip with
        # NO sentinel at all (recording started late / clipped) has only sparse
        # dot frames — without the floor, 0.75×max would then latch onto anchor
        # plateaus or AE pumping and silently mis-segment instead of raising.
        rel_cut = 0.75 * float(mb.max())
        if rel_cut > 0.0 and float(mb.max()) >= 0.3 * full_scale:
            runs = _bright_runs(rel_cut)
    if len(runs) < 2:
        raise ValueError("could not find two white sentinel frames")
    s = runs[0][1]      # first frame after the first sentinel run
    e = runs[1][0]      # first frame of the next sentinel run (exclusive end)
    if s >= e:
        raise ValueError("no code region between white sentinels")
    return s, e


def index_plateau_segments(region: list[np.ndarray], *, expected: int,
                           roi: tuple[int, int, int, int] | None = None,
                           full_scale: float | None = None,
                           ) -> list[tuple[int, int]]:
    """Split into `expected` plateaus; return each plateau's (start, end) span
    (end exclusive) within `region`. Raises if the count != expected.
    `expected` == total_bits + 1 (anchor + code frames).

    Two input shapes:
      - canonical frames dir (1:1, no playback holds): len(region) == expected,
        so each frame is its own one-frame plateau.
      - recorded video (each logical frame held over many camera frames): group
        by CHANGED-PIXEL COUNT, not global mean — a sparse dot pattern barely
        moves the global mean, but a transition flips many dot pixels at once.
        Pixel-change threshold scales with `full_scale` (255 for 8-bit, 1023 for
        10-bit DPX) with a dim-scene fallback."""
    if not region:
        raise ValueError("empty code region")
    if len(region) == expected:
        return [(i, i + 1) for i in range(len(region))]
    fs = float(full_scale) if full_scale is not None else frames_full_scale(region)

    def _crop(f: np.ndarray) -> np.ndarray:
        if roi is None:
            return f
        x, y, w, h = roi
        return f[y:y + h, x:x + w]

    # Stream in a single O(W*H) pass (holding only prev + cur int32 crops rather
    # than materializing the whole code region twice) so 4K captures stay <100 MB.
    hi_thr = max(16.0, 0.20 * fs)
    lo_thr = max(4.0, 0.05 * fs)
    hi_changed = np.zeros(len(region), dtype=np.int64)
    lo_changed = np.zeros(len(region), dtype=np.int64)
    prev = _crop(region[0]).astype(np.int32)
    for i in range(1, len(region)):
        cur = _crop(region[i]).astype(np.int32)
        d = np.abs(cur - prev)
        hi_changed[i] = int(np.count_nonzero(d > hi_thr))
        lo_changed[i] = int(np.count_nonzero(d > lo_thr))
        prev = cur

    changed = hi_changed
    if int(changed.max()) <= 1:
        # Dim/oblique capture where lit dots differ by < 20% of full scale (also
        # catches single-pixel noise since `changed > max(1, 1 // 4)` never fires).
        changed = lo_changed
    thr = max(1, int(changed.max()) // 4)
    bounds = [0] + [i for i in range(1, len(region)) if changed[i] > thr] + [len(region)]
    segs = [(bounds[k], bounds[k + 1]) for k in range(len(bounds) - 1) if bounds[k + 1] > bounds[k]]
    if len(segs) != expected:
        raise ValueError(f"expected {expected} plateaus (anchor + code), found {len(segs)}")
    return segs


def index_plateaus(region: list[np.ndarray], *, expected: int,
                   roi: tuple[int, int, int, int] | None = None,
                   full_scale: float | None = None) -> list[int]:
    """Middle frame index of each plateau (see index_plateau_segments)."""
    return [(a + b) // 2
            for (a, b) in index_plateau_segments(
                region, expected=expected, roi=roi, full_scale=full_scale)]


def _weighted_dot_center(crop: np.ndarray, labels: np.ndarray, label_id: int,
                         bx: int, by: int, cw: int, ch: int, pad: int,
                         kernel: np.ndarray,
                         *, fallback: tuple[float, float]) -> tuple[float, float]:
    """Intensity-weighted (Gaussian) centroid of one dot, in CROP coordinates.

    The binary Otsu mask throws away brightness; its geometric centroid lands
    wherever the threshold happened to cut the lit blob (flooding / anti-aliasing
    / oblique view move that cut, biasing & jittering the center). Instead, weight
    the GRAYSCALE crop by intensity over the blob's bbox grown by `pad` so the
    soft skirt Otsu cut away is included. A local background -- the median of the
    window's border ring -- is subtracted and negatives clamped, so a DC pedestal
    or veiling glare cannot pull the centroid.

    The weighting SUPPORT is this dot's own Otsu core dilated by `kernel` (a few
    px -- ~half the dot radius, capped), NOT the whole window: that keeps this
    dot's near skirt but excludes a NEIGHBOUR's skirt, which lives further out
    toward the neighbour.
    Zeroing only neighbour CORES would leave their sub-threshold skirts (label 0,
    which is indistinguishable from this dot's own skirt) in the window; once dots
    get close, or a heavy PSF fattens the skirt, that neighbour skirt drags the
    centroid toward the neighbour -- a regression vs the binary centroid in the
    dense / defocused regime. A tight support keeps the soft-skirt accuracy gain
    for isolated dots while staying at least as good as the binary centroid down
    to the generation floor spacing under a PSF as wide as the dot radius.

    Falls back to the binary centroid if the weighted mass degenerates (e.g. an
    all-background window)."""
    rh, rw = crop.shape
    wx0, wy0 = max(0, bx - pad), max(0, by - pad)
    wx1, wy1 = min(rw, bx + cw + pad), min(rh, by + ch + pad)
    win = crop[wy0:wy1, wx0:wx1]
    if win.size == 0:
        return fallback
    border = np.concatenate([win[0, :], win[-1, :], win[:, 0], win[:, -1]])
    weight = win - float(np.median(border))     # local background subtraction
    np.clip(weight, 0.0, None, out=weight)
    lab = labels[wy0:wy1, wx0:wx1]
    support = cv2.dilate((lab == label_id).astype(np.uint8), kernel)
    weight[support == 0] = 0.0                  # this dot's own core+skirt only
    total = float(weight.sum())
    if total <= 1e-6:
        return fallback
    ys, xs = np.mgrid[wy0:wy1, wx0:wx1]
    return (float((weight * xs).sum() / total),
            float((weight * ys).sum() / total))


def _seed_dots_meta(anchor: np.ndarray, *, roi: tuple[int, int, int, int],
                    dot_radius_px: int,
                    screen_resolution: tuple[int, int] | None = None) -> list[dict]:
    """Pass 3.1-3.2: Otsu-threshold the all-on anchor WITHIN the ROI (so id=0 is
    seeded too), keep round components sized like a dot. Returns frame-coords
    sub-pixel centers with per-seed metadata records
    ``{"x", "y", "r_obs", "roi_clipped"}`` (observed blob radius from its area;
    whether the blob sat against the ROI boundary and used the binary-centroid
    fallback). Adaptive threshold (not global 128) catches dim/oblique
    dots; the ROI excludes off-screen bright clutter.

    Detection (threshold + components + shape filters) decides WHICH dots and HOW
    MANY; the per-dot center is then an intensity-weighted centroid of the
    grayscale crop (see _weighted_dot_center), which is steadier and more accurate
    under flooding / defocus / oblique view than the binary mask's geometric
    centroid. The weighting never adds or drops a dot, so decoded ids are
    unchanged (and _read_bits_relative rounds the seed to a whole pixel anyway)."""
    x, y, w, h = roi
    crop = anchor[y:y + h, x:x + w]
    # Scale-aware expected blob size: the pattern's dot radius is in SCREEN
    # pixels, but the blobs being filtered live in CAMERA pixels. The ROI is
    # the screen's camera-space bounding box, so roi/screen_resolution gives a
    # scale estimate (the min of the two axes leans toward the foreshortened
    # far side of an oblique screen; the 9x area ceiling absorbs the near
    # side). screen_resolution=None keeps the historical scale=1 behavior for
    # captures whose camera frame IS the pattern canvas (unit fixtures).
    if screen_resolution is not None:
        dot_radius_cam = max(1.5, float(dot_radius_px)
                             * _screen_scale_estimate(roi, screen_resolution))
    else:
        dot_radius_cam = float(dot_radius_px)
    # Otsu (cv2) only takes 8-bit input: build the DETECTION mask from an 8-bit
    # rescale, but keep the weighted-centroid crop at native depth — that is
    # where the 10-bit precision pays (FIX-14). Detection only decides WHICH
    # blobs are dots, so the rescale quantisation is irrelevant to accuracy.
    if crop.dtype == np.uint8:
        crop8 = crop
    else:
        scale = frames_full_scale([anchor])
        crop8 = np.clip(np.round(crop.astype(np.float64) * (255.0 / scale)), 0, 255).astype(np.uint8)
    _t, bw = cv2.threshold(crop8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    n, labels, stats, cent = cv2.connectedComponentsWithStats(bw, connectivity=8)
    cropf = crop.astype(np.float64)
    r = dot_radius_cam
    area_lo, area_hi = 0.25 * np.pi * r * r, 9.0 * np.pi * r * r
    side_hi = 6.0 * r
    pad = max(1, int(round(r)))
    # Support = core dilated by min(round(r/2), 3) (not the full window `pad`): a
    # tight support hugs the dot so a neighbour's overlapping sub-threshold skirt
    # cannot dominate the weighting under dense spacing / heavy defocus, while the
    # wider `pad` window still gives a clean background ring. The skirt band that
    # actually corrects the sub-pixel quantization is PSF-set (a few px), NOT
    # proportional to the dot radius -- so the dilation is CAPPED at 3px: an
    # uncapped r/2 grows with the dot and regressed below the binary baseline for
    # large dots (r >= 8) at the floor spacing (4*r+2) once the PSF sigma approached
    # the dot radius. The cap keeps the no-regression guarantee across dot sizes.
    sd = max(1, min(int(round(r / 2)), 3))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * sd + 1, 2 * sd + 1))
    crop_h, crop_w = crop.shape
    out: list[dict] = []
    for i in range(1, n):
        bx, by = int(stats[i][0]), int(stats[i][1])
        cw, ch, area = int(stats[i][2]), int(stats[i][3]), int(stats[i][4])
        if not (area_lo <= area <= area_hi):
            continue
        if cw > side_hi or ch > side_hi:        # reject big/elongated blobs
            continue
        r_obs = float(np.sqrt(area / np.pi))
        binary_center = (float(cent[i][0]), float(cent[i][1]))
        if bx < sd or by < sd or bx + cw + sd > crop_w or by + ch + sd > crop_h:
            # Core within the support radius of the ROI/crop edge: the weighting
            # window clamps at the boundary, truncating this dot's skirt on the
            # clipped side only, which biases the weighted centroid inward (it can
            # fall BELOW the binary baseline on the ROI-boundary ring). The binary
            # centroid is unbiased there, so use it for the perimeter dots.
            # NOT a hard reject: perimeter dots carry the edge coverage the
            # formal gates need; the slight quality discount lives in confidence.
            out.append({"x": binary_center[0] + x, "y": binary_center[1] + y,
                        "r_obs": r_obs, "roi_clipped": True})
            continue
        cx, cy = _weighted_dot_center(
            cropf, labels, i, bx, by, cw, ch, pad, kernel, fallback=binary_center)
        out.append({"x": cx + x, "y": cy + y, "r_obs": r_obs, "roi_clipped": False})
    return out


def _seed_dots(anchor: np.ndarray, *, roi: tuple[int, int, int, int],
               dot_radius_px: int) -> list[tuple[float, float]]:
    """Positions-only view of _seed_dots_meta (kept for tests/back-compat)."""
    return [(sd["x"], sd["y"])
            for sd in _seed_dots_meta(anchor, roi=roi, dot_radius_px=dot_radius_px)]


def _screen_scale_estimate(roi: tuple[int, int, int, int],
                           screen_resolution: tuple[int, int]) -> float:
    """Camera px per screen px, from the ROI vs the pattern canvas."""
    _x, _y, w, h = roi
    sw, sh = int(screen_resolution[0]), int(screen_resolution[1])
    return min(w / max(sw, 1), h / max(sh, 1))


def _read_bits_with_margin(code_frames: list[np.ndarray], x: float, y: float,
                           anchor: np.ndarray) -> tuple[list[int], float]:
    """Pass 3.3: read each code frame's on/off for the dot at (x,y) RELATIVE to
    that dot's own min/max across the code frames (not a global 128). Robustly
    handles dim/oblique dots whose lit level sits below the background.

    The all-on `anchor` supplies this dot's per-dot LIT reference level. When a
    dot's samples are CONSTANT across the code region the code frames alone can't
    tell on from off, so we compare the constant level against the anchor-lit
    level: a dot still ~as bright as in the anchor is constant-LIT (all ones), a
    dark one is constant-OFF (all zeros). This keeps an all-ones codeword (the max
    id when data_bits is odd — lit in every code frame) decoding to its true id
    instead of silently collapsing to a duplicate id=0; id=0 (off every code
    frame) still reads all zeros."""
    ix, iy = int(round(x)), int(round(y))

    def _patch(f: np.ndarray) -> float:
        y0, y1 = max(0, iy - 1), min(f.shape[0], iy + 2)
        x0, x1 = max(0, ix - 1), min(f.shape[1], ix + 2)
        return float(f[y0:y1, x0:x1].mean())

    samples = [_patch(f) for f in code_frames]
    lo, hi = min(samples), max(samples)
    if hi - lo < 1e-6:
        on_level = _patch(anchor)
        # Margin of the constant-level decision: how far the constant sits
        # from the half-anchor threshold, relative to that threshold.
        denom = max(on_level * 0.5, 1e-6)
        margin = min(1.0, abs(lo - on_level * 0.5) / denom)
        return [1 if lo > on_level * 0.5 else 0] * len(samples), margin
    mid = (lo + hi) / 2.0
    half = (hi - lo) / 2.0
    # Worst per-bit decision margin: the sample closest to the threshold,
    # normalized by the dot's own modulation half-range (1.0 = clean rail).
    margin = min(abs(s - mid) for s in samples) / half
    return [1 if s > mid else 0 for s in samples], margin


def _read_bits_relative(code_frames: list[np.ndarray], x: float, y: float,
                        anchor: np.ndarray) -> list[int]:
    """Bits-only view of _read_bits_with_margin (kept for tests/back-compat)."""
    return _read_bits_with_margin(code_frames, x, y, anchor)[0]


#: Hard ceiling for centroid temporal jitter (px): a dot whose anchor-plateau
#: centroid wanders beyond this is unusable for sub-pixel calibration.
_SIGMA_REJECT_PX = 1.0


def _local_weighted_centroid(frame: np.ndarray, x: float, y: float,
                             r: float) -> tuple[float, float] | None:
    """Lightweight per-frame centroid around a KNOWN seed (no component
    labelling): window = seed ± max(3, 2r), border-median background
    subtraction, negatives clamped, intensity-weighted mean. Used only for the
    TEMPORAL STABILITY measurement (sigma_px) — the canonical dot position
    stays _seed_dots_meta's support-masked centroid. A consistent neighbour
    bias inside the window cancels in the frame-to-frame deviation."""
    half = max(3, int(round(2 * r)))
    ix, iy = int(round(x)), int(round(y))
    y0, y1 = max(0, iy - half), min(frame.shape[0], iy + half + 1)
    x0, x1 = max(0, ix - half), min(frame.shape[1], ix + half + 1)
    win = frame[y0:y1, x0:x1].astype(np.float64)
    if win.size < 9:
        return None
    border = np.concatenate([win[0, :], win[-1, :], win[:, 0], win[:, -1]])
    weight = win - float(np.median(border))
    np.clip(weight, 0.0, None, out=weight)
    total = float(weight.sum())
    if total <= 1e-6:
        return None
    ys, xs = np.mgrid[y0:y1, x0:x1]
    return (float((weight * xs).sum() / total), float((weight * ys).sum() / total))


def _anchor_sigma_px(anchor_frames: list[np.ndarray], seeds: list[dict],
                     dot_radius_px: float) -> list[float | None] | None:
    """Per-seed centroid temporal jitter across the anchor plateau.

    ``dot_radius_px`` must be in CAMERA pixels (the seeds' space) — it sizes
    the per-frame measurement window.

    RMS deviation of the per-frame local centroid from its mean position, in
    px. Needs >= 2 sampled anchor frames (a video capture holding the anchor);
    the canonical 1-frame-per-plateau frames-dir path returns None (unknown,
    NOT zero — the solver must treat missing sigma as neutral, not perfect)."""
    if len(anchor_frames) < 2:
        return None
    r = float(dot_radius_px)
    per_frame = [
        [_local_weighted_centroid(f, sd["x"], sd["y"], r) for sd in seeds]
        for f in anchor_frames
    ]
    out: list[float | None] = []
    for j in range(len(seeds)):
        pts = np.asarray([pf[j] for pf in per_frame if pf[j] is not None])
        if len(pts) < 2:
            out.append(None)
            continue
        dev = pts - pts.mean(axis=0)
        out.append(float(np.sqrt(np.mean(np.sum(dev * dev, axis=1)))))
    return out


def run_decode_structured_light(cmd: DecodeStructuredLightInput) -> int:
    meta_path = pathlib.Path(cmd.sl_meta_path)
    meta = json.loads(meta_path.read_text())
    sl_meta_sha256 = hashlib.sha256(meta_path.read_bytes()).hexdigest()
    data_bits = int(meta["code"]["data_bits"])
    total_bits = int(meta["code"]["total_bits"])
    dot_radius_px = int(meta["dot_radius_px"])
    uv_by_id = {int(d["id"]): (float(d["u"]), float(d["v"])) for d in meta["dots"]}

    try:
        frames = load_frames(cmd.input_path)
    except (ValueError, OSError) as exc:
        # ValueError = unsupported/corrupt DPX variant (read_dpx_gray8 guards);
        # OSError/FileNotFoundError = a missing single .dpx path hits read_bytes()
        # before any ValueError. Both must surface as a clean fatal decode_failed,
        # never escape to __main__.py's internal_error+traceback fallback.
        write_event(ErrorEvent(event="error", code="decode_failed",
            message=f"failed to read frames: {exc}", fatal=True))
        return 1
    if not frames:
        write_event(ErrorEvent(event="error", code="decode_failed",
            message="no frames loaded from input", fatal=True))
        return 1
    if len(frames) < total_bits + 3:
        write_event(ErrorEvent(event="error", code="decode_failed",
            message=f"only {len(frames)} frames; need >= {total_bits + 3}", fatal=True))
        return 1
    cam_h, cam_w = frames[0].shape[:2]

    # Pass 1: ROI (manual override wins; else auto from temporal activity).
    try:
        if cmd.screen_roi is not None:
            roi = tuple(int(v) for v in cmd.screen_roi)
        else:
            roi = derive_screen_roi(frames)
    except ValueError as exc:
        write_event(ErrorEvent(event="error", code="detection_failed",
            message=str(exc), fatal=True))
        return 1

    # Pass 2: sentinel segmentation + plateau indexing, restricted to the ROI.
    try:
        full_scale = frames_full_scale(frames)
        s, e = segment_code_region(frames, sentinel_threshold=cmd.sentinel_threshold, roi=roi)
        segments = index_plateau_segments(
            frames[s:e], expected=total_bits + 1, roi=roi, full_scale=full_scale)
    except ValueError as exc:
        write_event(ErrorEvent(event="error", code="decode_failed", message=str(exc), fatal=True))
        return 1

    reps = [(a + b) // 2 for (a, b) in segments]
    anchor = frames[s + reps[0]]
    code_frames = [frames[s + r] for r in reps[1:]]      # total_bits frames

    # Pass 3: seed in ROI (Otsu), filter by shape, read per-dot relative, decode.
    seeds = _seed_dots_meta(anchor, roi=roi, dot_radius_px=dot_radius_px,
                            screen_resolution=tuple(meta["screen_resolution"]))
    # meta["dot_radius_px"] is in SCREEN pixels; everything downstream of the
    # seeds (sigma window, debug circles) lives in CAMERA pixels — convert via
    # the same ROI/canvas scale _seed_dots_meta uses, or a distant screen with
    # a planner-grown radius (e.g. 8-20 screen px at scale 0.1) would get a
    # jitter window spanning several neighbouring dots, making sigma measure a
    # stable multi-dot blend and silently defeating the §7.3 sigma gates.
    dot_radius_cam = max(1.5, float(dot_radius_px)
                         * _screen_scale_estimate(roi, tuple(meta["screen_resolution"])))
    if cmd.emit_debug_image:
        dbg = np.zeros((cam_h, cam_w), dtype=np.uint8)
        for sd in seeds:
            cv2.circle(dbg, (int(round(sd["x"])), int(round(sd["y"]))),
                       max(1, int(round(dot_radius_cam))), 255, -1)
        cv2.imwrite(f"{cmd.output_path}.debug.png", dbg)

    # Temporal jitter (sigma) from the anchor plateau's interior frames: a
    # recorded video holds the anchor over several camera frames, so the
    # centroid's frame-to-frame wander IS measurable; the canonical 1:1
    # frames-dir path has one anchor frame -> sigma stays None (unknown).
    a0, b0 = segments[0]
    span = list(range(s + a0, s + b0))
    if len(span) >= 4:
        span = span[1:-1]        # drop transition-adjacent frames
    if len(span) > 5:
        pick = np.linspace(0, len(span) - 1, 5).round().astype(int)
        span = [span[int(i)] for i in pick]
    sigma_list = _anchor_sigma_px([frames[i] for i in span], seeds, dot_radius_cam)

    # Nearest-neighbour overlap risk per seed: (r_i + r_nn) / distance —
    # approaches 1 as the lit blobs touch (PSF skirts collide well before).
    positions = np.asarray([[sd["x"], sd["y"]] for sd in seeds], dtype=np.float64)
    overlaps: list[float | None] = [None] * len(seeds)
    if len(seeds) >= 2:
        diff = positions[:, None, :] - positions[None, :, :]
        dist = np.sqrt(np.sum(diff * diff, axis=2))
        np.fill_diagonal(dist, np.inf)
        nn = dist.argmin(axis=1)
        for j, sd in enumerate(seeds):
            d = float(dist[j, nn[j]])
            overlaps[j] = float((sd["r_obs"] + seeds[int(nn[j])]["r_obs"]) / max(d, 1e-6))

    def _saturation(x: float, y: float) -> float:
        ix, iy = int(round(x)), int(round(y))
        y0, y1 = max(0, iy - 1), min(anchor.shape[0], iy + 2)
        x0, x1 = max(0, ix - 1), min(anchor.shape[1], ix + 2)
        patch = anchor[y0:y1, x0:x1].astype(np.float64)
        if patch.size == 0:
            return 0.0
        return float(np.mean(patch >= 0.98 * full_scale))

    decoded: list[dict] = []
    rejected = {"parity": 0, "unknown_id": 0, "duplicate_id": 0, "jitter": 0}
    for j, sd in enumerate(seeds):
        x, y = sd["x"], sd["y"]
        bits, margin = _read_bits_with_margin(code_frames, x, y, anchor)
        dot_id = decode_bits(bits, data_bits)
        if dot_id is None:
            rejected["parity"] += 1
            continue
        if dot_id not in uv_by_id:
            rejected["unknown_id"] += 1
            continue
        sigma = sigma_list[j] if sigma_list is not None else None
        if sigma is not None and sigma > _SIGMA_REJECT_PX:
            rejected["jitter"] += 1
            continue
        sat = _saturation(x, y)
        overlap = overlaps[j]
        # Heuristic quality discounts (documented, not learned): each flags a
        # localization risk the solver should down-weight, none alone kills.
        conf = 1.0
        if margin < 0.25:
            conf *= 0.6
        if sat > 0.3:
            conf *= 0.8
        if overlap is not None and overlap > 0.6:
            conf *= 0.8
        if sd["roi_clipped"]:
            conf *= 0.8
        if sigma is not None and sigma > 0.5:
            conf *= 0.6
        conf = max(conf, 0.1)
        u, v = uv_by_id[dot_id]
        decoded.append({
            "id": dot_id, "u": u, "v": v, "x": x, "y": y,
            "sigma_px": None if sigma is None else round(sigma, 4),
            "confidence": round(conf, 3),
            "plateau_margin": round(float(margin), 3),
            "saturation": round(sat, 3),
            "neighbor_overlap": None if overlap is None else round(overlap, 3),
        })

    # Duplicate ids = an unresolved blob merge / identity ambiguity: keeping
    # either copy risks pairing one world point with the wrong camera pixel,
    # so ALL instances are dropped (hard reject).
    counts: dict[int, int] = {}
    for p in decoded:
        counts[p["id"]] = counts.get(p["id"], 0) + 1
    dup_ids = {i for i, c in counts.items() if c > 1}
    rejected["duplicate_id"] = sum(c for i, c in counts.items() if i in dup_ids)
    points = [p for p in decoded if p["id"] not in dup_ids]

    if len(points) < max(4, len(uv_by_id) // 10):
        write_event(ErrorEvent(event="error", code="detection_failed",
            message=f"decoded only {len(points)} of {len(uv_by_id)} dots", fatal=True))
        return 1

    sig_vals = [p["sigma_px"] for p in points if p["sigma_px"] is not None]
    corr = {
        "schema_version": 2,
        "screen_id": meta["screen_id"],
        "sl_meta_sha256": sl_meta_sha256,
        "screen_resolution": meta["screen_resolution"],
        "camera_image_size": [int(cam_w), int(cam_h)],
        "source_input": cmd.input_path,
        "screen_roi": [int(v) for v in roi],
        "quality": {
            "n_seeds": len(seeds),
            "n_decoded": len(points),
            "rejected": rejected,
            "sigma_source": "anchor_plateau_temporal" if sigma_list is not None else None,
            "sigma_median_px": float(np.median(sig_vals)) if sig_vals else None,
            "sigma_p95_px": float(np.percentile(sig_vals, 95)) if sig_vals else None,
        },
        "points": points,
    }
    pathlib.Path(cmd.output_path).write_text(json.dumps(corr, indent=2))

    from lmt_vba_sidecar.ipc import BaStats, ResultData, ResultEvent
    write_event(ResultEvent(event="result", data=ResultData(
        measured_points=[], ba_stats=BaStats(rms_reprojection_px=0.0, iterations=0, converged=True),
        frame_strategy_used="nominal_anchoring", procrustes_align_rms_m=0.0)))
    return 0
