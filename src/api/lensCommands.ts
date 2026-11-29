/* Volo — Lens (vpcal) typed command bindings (Calibrate LED「镜头校正」单页).
   One wrapper per `#[tauri::command]` in src-tauri/src/commands/vpcal_runs.rs.
   Tracker-free / stills 走通用 spawn_sidecar(_streaming)，在此做 argv 封装。 */
import { call } from "./invoke";
import { spawnSidecar, spawnSidecarStreaming, sidecarStdinWrite, type SidecarOutput } from "./sidecarStream";

// ✅ wired: calLens「从已有 session 求解」弹窗 · 最近会话列表 →
// listLensSessions(sessionsRoot)（扫描目录下 session.json / fixed_run.json）
export interface LensSessionSummary {
  /** 会话标识 = session.json / fixed_run.json 所在目录名 */
  id: string;
  session_dir: string;
  session_json_path: string;
  /** "tracked" | "fixed" */
  mode: string;
  /** 具备求解条件（有 capture-time lens/intrinsics），不等于已求解 */
  lens_ready: boolean;
  /** 固定机位 Stage pose 已落盘（stage_pose.json 或 meta） */
  stage_pose_ready: boolean;
  /** `missing`, `invalid`, or `formal`; only formal may feed AR/export. */
  stage_pose_status: string;
  /** 求解结果（RMS / inliers / camera_from_stage …）；未求解为 null */
  stage_pose?: TrackerFreeStagePoseResult | Record<string, unknown> | null;
  /** 从 tracking/poses.jsonl 或 captures/normal 统计；无法读取时为 null */
  poses_captured: number | null;
  modified_at: string | null;
  output_dir: string | null;
  /** fixed_run.json 损坏等：仍列出目录，供 UI 标错而非静默消失 */
  error?: string | null;
  camera_id?: string | null;
  lens_json?: string | null;
  intrinsics?: FixedPixelIntrinsics | null;
  intrinsics_error?: string | null;
  targets?: Array<{
    id?: string;
    screenJson?: string;
    path?: string;
    code?: number;
    screen_id?: number;
    offset?: number;
    cab_col_offset?: number;
  }> | null;
  /** 完整 fixed_observation_result.v1（detection / observability / preflight / validation …）
   *  —— QSP 结果五分区 report 的数据源；未求解 / 旧 run 为空 */
  fixed_observation?: FixedObservationResult | null;
  /** 采集时 framing 评分（fixed_run.json meta `framing`）；与 Geometry RMS 物理分隔 */
  framing?: {
    score: number;
    per_screen?: Record<string, number>;
    observed_markers?: number | null;
    bbox_frac?: number[] | null;
    source?: string;
  } | null;
}
export const listLensSessions = (sessionsRoot: string) =>
  call<LensSessionSummary[]>("list_lens_sessions", { sessionsRoot });

/** Delete one session directory that lives under `sessionsRoot` (path-validated in Rust). */
export const deleteLensSession = (sessionsRoot: string, sessionDir: string) =>
  call<void>("delete_lens_session", { sessionsRoot, sessionDir });

/** Persist fixed-pose metadata and optionally snapshot an external lens file into the run. */
export const writeFixedRunMeta = (
  sessionDir: string,
  meta: Record<string, unknown>,
  lensSourcePath?: string | null,
) => call<void>("write_fixed_run_meta", { sessionDir, meta, lensSourcePath: lensSourcePath ?? null });

// ✅ wired: calArVerify.tsx「验证叠加」标注帧查看器 → readImageAsDataUrl(path)
export const readImageAsDataUrl = (path: string) =>
  call<string>("read_image_as_data_url", { path });

export interface LensQaPose {
  frame_id: number;
  rms_px: number;
  num_observations: number;
  quality: string;
}
export interface LensQaOutlier {
  frame_id: number;
  marker_id: Record<string, unknown> | null;
  error_px: number;
  pixel_detected: [number, number];
}
export interface LensQaReport {
  global_rms_px: number;
  global_mean_px: number;
  global_max_px: number;
  per_pose: LensQaPose[];
  outliers_top10: LensQaOutlier[];
  lens_residual_check: {
    radial_pattern_detected: boolean;
    description: string;
  };
}

export const readLensQaReport = (runDir: string) =>
  call<LensQaReport>("read_lens_qa_report", { runDir });

export interface NetInterface {
  name: string;
  ipv4: string;
}
export const listNetInterfaces = () =>
  call<NetInterface[]>("list_net_interfaces");

/* ---------- tracker-free / stills（通用 sidecar 透传） ---------- */

function parseEnvelope(out: SidecarOutput): { status?: string; data?: any; error?: any } {
  const raw = (out.stdout || "").trim();
  if (!raw) throw new Error(out.stderr || `sidecar exit ${out.exit_code}`);
  try {
    return JSON.parse(raw);
  } catch (e) {
    /* NDJSON 时取最后一行 */
    const lines = raw.split(/\n/).map((l) => l.trim()).filter(Boolean);
    for (let i = lines.length - 1; i >= 0; i--) {
      try { return JSON.parse(lines[i]); } catch (_) { /* continue */ }
    }
    throw new Error(out.stderr || raw.slice(0, 400));
  }
}

export interface VpcalSidecarError extends Error {
  code?: string;
  details?: Record<string, unknown>;
}

function envelopeError(env: { error?: any }, fallback: string): VpcalSidecarError {
  const payload = env.error || {};
  return Object.assign(new Error(payload.message || fallback), {
    code: typeof payload.code === "string" ? payload.code : undefined,
    details: payload.details && typeof payload.details === "object" ? payload.details : undefined,
  });
}

export interface TrackerFreeLensCalResult {
  fx: number; fy: number; cx: number; cy: number;
  dist_coeffs: number[];
  rms: number;
  num_images: number;
  num_points: number;
  image_size: number[];
  lens_json: string;
}

export interface TrackerFreeLensInfo {
  path: string;
  qualified_master: boolean;
  reasons: string[];
  calibration_kind: string | null;
  is_master: boolean;
  session_coupled: boolean;
  num_images: number;
  num_points: number;
  rms: number;
  image_size: [number, number];
  fx: number; fy: number; cx: number; cy: number;
  dist_coeffs: number[];
}

/** Validate provenance/coverage before a lens may unlock formal fixed-pose solve. */
export async function trackerFreeLensInfo(lensPath: string): Promise<TrackerFreeLensInfo> {
  const out = await spawnSidecar("vpcal", [
    "tracker-free", "lens-info", "--lens", forSidecarFsPath(lensPath), "--output", "json",
  ]);
  const env = parseEnvelope(out);
  if (env.status && env.status !== "ok") {
    throw envelopeError(env, `tracker-free lens-info failed (exit ${out.exit_code})`);
  }
  return env.data as TrackerFreeLensInfo;
}

/** `vpcal tracker-free lens-cal` → 写 lens.json，返回内参 + RMS。 */
export async function trackerFreeLensCal(opts: {
  imagesDir: string;
  screenPath: string;
  outLensJson: string;
  cabColOffset?: number;
  screenId?: number;
}): Promise<TrackerFreeLensCalResult> {
  const args = [
    "tracker-free", "lens-cal",
    "--images", opts.imagesDir,
    "--screen", opts.screenPath,
    "--cab-col-offset", String(opts.cabColOffset ?? 0),
    "--screen-id", String(opts.screenId ?? 0),
    "--out", opts.outLensJson,
    "--output", "json",
  ];
  const out = await spawnSidecar("vpcal", args);
  const env = parseEnvelope(out);
  if (env.status && env.status !== "ok") {
    throw envelopeError(env, `tracker-free lens-cal failed (exit ${out.exit_code})`);
  }
  return Object.assign({}, env.data || {}, { lens_json: opts.outLensJson });
}

export interface TrackerFreeVerifyPose {
  position_mm: number[];
  euler_deg: { rx: number; ry: number; rz: number };
  distance_mm: number;
}

export interface TrackerFreeVerifyResult {
  image: string;
  markers_a: number;
  markers_b: number;
  camera_from_a?: TrackerFreeVerifyPose;
  camera_from_b?: TrackerFreeVerifyPose;
}

export interface TrackerFreeStagePoseResult {
  schema_version: "volo_stage_pose.v2" | string;
  solve_kind: "fixed_extrinsics_only" | string;
  formal: boolean;
  image: string;
  image_size: [number, number];
  camera_from_stage: TrackerFreeVerifyPose & {
    ptr_deg: { pan: number; tilt: number; roll: number };
    matrix_4x4: number[][];
  };
  rms_reprojection_px: number;
  num_markers: number;
  num_inliers: number;
  markers_by_screen: Record<string, number>;
  inliers_by_screen: Record<string, number>;
  rms_by_screen: Record<string, number>;
  independent_rms_by_screen: Record<string, number>;
  screen_to_screen_consistency: {
    consistent: boolean;
    max_camera_translation_delta_mm: number;
    max_camera_rotation_delta_deg: number;
  };
  rejected_observations: {
    low_confidence: number;
    brightness_warning: number;
    localization_rejected: number;
  };
  preflight: {
    passed: boolean;
    homography_by_screen: Record<string, {
      decoded: number;
      trustworthy: number;
      brightness_warnings: number;
      localization_rejected: number;
      rms_px: number;
      inliers: number;
    }>;
    joint_projective: null | { rms_px: number; median_px: number; p95_px: number };
  };
  qualification: {
    passed: boolean;
    master_lens: boolean;
    fail_closed: boolean;
  };
  visible_screens: string[];
  selected_screens: string[];
  partial_visibility_allowed: boolean;
}

export interface FixedPixelIntrinsics {
  fx: number;
  fy: number;
  cx: number;
  cy: number;
  dist_coeffs: number[];
  image_size: [number, number];
  source?: string;
  physical_snapshot?: Record<string, number | string | null>;
}

/** Strip Windows `\\?\` verbatim prefix — click.Path(exists=True) rejects mixed
 *  separators under that prefix (e.g. `\\?\C:\...\captures/normal\000000.png`). */
function forSidecarFsPath(path: string): string {
  return String(path || "").replace(/^\\\\\?\\/, "");
}

/** One formal fixed-frame extrinsics solve. Every selected target must be visible. */
export async function trackerFreeStagePose(opts: {
  imagePath: string;
  targets: Array<{ screenJson: string; code: number; offset: number }>;
  intrinsics?: FixedPixelIntrinsics | null;
  focalMm?: number;
  sensorWidthMm?: number;
  sensorHeightMm?: number;
  principalXmm?: number | null;
  principalYmm?: number | null;
  k1?: number | null;
  k2?: number | null;
  k3?: number | null;
  lensPath?: string | null;
  outPath?: string | null;
  /** Explicit pixel/physical intrinsics are diagnostics only and never formal output. */
  debugUnqualified?: boolean;
}): Promise<TrackerFreeStagePoseResult> {
  if (!opts.targets.length) throw new Error("tracker-free pose requires at least one screen target");
  const args = ["tracker-free", "pose", "--image", forSidecarFsPath(opts.imagePath)];
  for (const target of opts.targets) {
    args.push(
      "--screen-target", forSidecarFsPath(target.screenJson),
      String(target.code), String(target.offset),
    );
  }
  if (opts.lensPath && opts.intrinsics) {
    throw new Error("tracker-free pose accepts one intrinsics source per run");
  }
  if (opts.lensPath) {
    args.push("--lens", forSidecarFsPath(opts.lensPath));
  } else if (opts.intrinsics) {
    const intr = opts.intrinsics;
    args.push(
      "--fx", String(intr.fx), "--fy", String(intr.fy),
      "--cx", String(intr.cx), "--cy", String(intr.cy),
      "--k1", String(intr.dist_coeffs[0] ?? 0),
      "--k2", String(intr.dist_coeffs[1] ?? 0),
      "--k3", String(intr.dist_coeffs[4] ?? 0),
    );
  } else {
    if (!opts.focalMm || !opts.sensorWidthMm || !opts.sensorHeightMm) {
      throw new Error("tracker-free pose requires capture-time pixel intrinsics or a lens snapshot");
    }
    args.push(
      "--focal-mm", String(opts.focalMm),
      "--sensor-width-mm", String(opts.sensorWidthMm),
      "--sensor-height-mm", String(opts.sensorHeightMm),
      "--principal-x-mm", String(opts.principalXmm ?? 0),
      "--principal-y-mm", String(opts.principalYmm ?? 0),
      "--k1", String(opts.k1 ?? 0),
      "--k2", String(opts.k2 ?? 0),
      "--k3", String(opts.k3 ?? 0),
    );
  }
  if (opts.debugUnqualified) args.push("--debug-unqualified");
  if (opts.outPath) args.push("--out", forSidecarFsPath(opts.outPath));
  args.push("--output", "json");
  const out = await spawnSidecar("vpcal", args);
  const env = parseEnvelope(out);
  if (env.status && env.status !== "ok") {
    throw envelopeError(env, `tracker-free pose failed (exit ${out.exit_code})`);
  }
  return env.data as TrackerFreeStagePoseResult;
}

/** `fixed_observation_result.v1` — joint or known-lens fixed single observation. */
export interface FixedObservationResult {
  schema_version: string;
  solve_kind: "joint_single_observation" | "fixed_extrinsics_only" | string;
  mode_requested: "auto" | "known-lens" | "joint-session-lens" | string;
  mode_resolved: "known-lens" | "joint-session-lens" | string;
  formal: boolean;
  model_level?: string | null;
  camera_from_stage?: Record<string, unknown> | null;
  session_lens?: {
    is_master: boolean;
    session_coupled: boolean;
    K: number[][];
    dist_coeffs: number[];
    image_size: number[];
    model: string;
  } | null;
  camera_state_fingerprint?: {
    machine_readable_hash: string;
    components: Record<string, unknown>;
    focus_zoom_attested: boolean;
    attest_timestamp?: string | null;
  } | null;
  stage_geometry_fingerprint?: string;
  detection?: Record<string, unknown>;
  observability?: Record<string, unknown>;
  preflight?: Record<string, unknown>;
  validation?: Record<string, unknown>;
  qualification?: {
    passed: boolean;
    fail_closed: boolean;
    scope?: string;
    formal?: boolean;
  };
  rms_reprojection_px?: number;
  num_correspondences?: number;
  num_inliers?: number;
}

/** `vpcal tracker-free fixed-observation` — joint session lens or known-lens extrinsics. */
export async function trackerFreeFixedObservation(opts: {
  imagePath: string;
  targets: Array<{ screenJson: string; code: number; offset: number }>;
  mode?: "auto" | "known-lens" | "joint-session-lens";
  lensPath?: string | null;
  outPath: string;
  stagePoseOut?: string | null;
  cameraId?: string;
  transferPath?: string;
  attestFocusZoom?: boolean;
  stageGeometryFingerprint?: string;
  weakFocalPx?: number | null;
}): Promise<FixedObservationResult> {
  if (!opts.targets.length) {
    throw new Error("tracker-free fixed-observation requires at least one screen target");
  }
  const args = [
    "tracker-free", "fixed-observation",
    "--image", forSidecarFsPath(opts.imagePath),
    "--mode", opts.mode ?? "auto",
    "--out", forSidecarFsPath(opts.outPath),
  ];
  for (const target of opts.targets) {
    args.push(
      "--screen-target", forSidecarFsPath(target.screenJson),
      String(target.code), String(target.offset),
    );
  }
  if (opts.lensPath) args.push("--lens", forSidecarFsPath(opts.lensPath));
  if (opts.stagePoseOut) args.push("--stage-pose-out", forSidecarFsPath(opts.stagePoseOut));
  if (opts.cameraId) args.push("--camera-id", opts.cameraId);
  if (opts.transferPath) args.push("--transfer-path", opts.transferPath);
  if (opts.attestFocusZoom) args.push("--attest-focus-zoom");
  if (opts.stageGeometryFingerprint) {
    args.push("--stage-geometry-fingerprint", opts.stageGeometryFingerprint);
  }
  if (opts.weakFocalPx != null && Number.isFinite(opts.weakFocalPx)) {
    args.push("--weak-focal-px", String(opts.weakFocalPx));
  }
  args.push("--output", "json");
  const out = await spawnSidecar("vpcal", args);
  const env = parseEnvelope(out);
  if (env.status && env.status !== "ok") {
    throw envelopeError(env, `tracker-free fixed-observation failed (exit ${out.exit_code})`);
  }
  return env.data as FixedObservationResult;
}

/** `vpcal tracker-free fixed-observation-sl` — same solver as `fixed-observation`,
 *  fed by mesh-vba structured-light dot correspondences instead of VP-QSP marker
 *  detection. One entry per screen played/decoded (camera fixed throughout). */
export async function trackerFreeFixedObservationSl(opts: {
  screenTargets: Array<{ screenJson: string; slMeta: string; corr: string }>;
  mode?: "auto" | "known-lens" | "joint-session-lens";
  lensPath?: string | null;
  outPath: string;
  stagePoseOut?: string | null;
  /** 静帧验证叠加图 PNG 输出路径（实测点位 vs 重投影）。 */
  staticOverlayOut?: string | null;
  /** 叠加图背景采集帧；尺寸须等于 camera_image_size，不符自动退黑底。 */
  overlayImage?: string | null;
  cameraId?: string;
  transferPath?: string;
  attestFocusZoom?: boolean;
  stageGeometryFingerprint?: string;
  weakFocalPx?: number | null;
}): Promise<FixedObservationResult> {
  if (!opts.screenTargets.length) {
    throw new Error("tracker-free fixed-observation-sl requires at least one screen target");
  }
  const args = [
    "tracker-free", "fixed-observation-sl",
    "--mode", opts.mode ?? "auto",
    "--out", forSidecarFsPath(opts.outPath),
  ];
  for (const target of opts.screenTargets) {
    args.push(
      "--screen-target",
      forSidecarFsPath(target.screenJson),
      forSidecarFsPath(target.slMeta),
      forSidecarFsPath(target.corr),
    );
  }
  if (opts.lensPath) args.push("--lens", forSidecarFsPath(opts.lensPath));
  if (opts.stagePoseOut) args.push("--stage-pose-out", forSidecarFsPath(opts.stagePoseOut));
  if (opts.staticOverlayOut) args.push("--static-overlay-out", forSidecarFsPath(opts.staticOverlayOut));
  if (opts.overlayImage) args.push("--overlay-image", forSidecarFsPath(opts.overlayImage));
  if (opts.cameraId) args.push("--camera-id", opts.cameraId);
  if (opts.transferPath) args.push("--transfer-path", opts.transferPath);
  if (opts.attestFocusZoom) args.push("--attest-focus-zoom");
  if (opts.stageGeometryFingerprint) {
    args.push("--stage-geometry-fingerprint", opts.stageGeometryFingerprint);
  }
  if (opts.weakFocalPx != null && Number.isFinite(opts.weakFocalPx)) {
    args.push("--weak-focal-px", String(opts.weakFocalPx));
  }
  args.push("--output", "json");
  const out = await spawnSidecar("vpcal", args);
  const env = parseEnvelope(out);
  if (env.status && env.status !== "ok") {
    throw envelopeError(env, `tracker-free fixed-observation-sl failed (exit ${out.exit_code})`);
  }
  return env.data as FixedObservationResult;
}

export interface GridOverlayScreen {
  label: string;
  /** Normalised segments `[x1,y1,x2,y2]` in 0–1 image space. */
  segments: Array<[number, number, number, number] | number[]>;
  /** True projected screen perimeter; never an axis-aligned image-space box. */
  perimeter: Array<[number, number, number, number] | number[]>;
  /** Normalised marker points `[x,y]`. */
  markers: Array<[number, number] | number[]>;
}

export interface TrackerFreeGridResult {
  screens: GridOverlayScreen[];
  image_size: [number, number] | number[];
}

/** `vpcal tracker-free grid` — project cabinet wireframes through a Stage pose. */
export async function trackerFreeGrid(opts: {
  targets: Array<{ screenJson: string; code: number; offset: number }>;
  posePath: string;
  intrinsics?: FixedPixelIntrinsics | null;
  lensPath?: string | null;
  includeMarkers?: boolean;
}): Promise<TrackerFreeGridResult> {
  if (!opts.targets.length) throw new Error("tracker-free grid requires at least one screen target");
  const args = ["tracker-free", "grid", "--pose", forSidecarFsPath(opts.posePath)];
  for (const target of opts.targets) {
    args.push(
      "--screen-target", forSidecarFsPath(target.screenJson),
      String(target.code), String(target.offset),
    );
  }
  if (opts.lensPath && opts.intrinsics) {
    throw new Error("tracker-free grid accepts one intrinsics source per run");
  }
  if (opts.lensPath) {
    args.push("--lens", forSidecarFsPath(opts.lensPath));
  } else if (opts.intrinsics) {
    const intr = opts.intrinsics;
    args.push(
      "--fx", String(intr.fx), "--fy", String(intr.fy),
      "--cx", String(intr.cx), "--cy", String(intr.cy),
      "--k1", String(intr.dist_coeffs[0] ?? 0),
      "--k2", String(intr.dist_coeffs[1] ?? 0),
      "--k3", String(intr.dist_coeffs[4] ?? 0),
      "--image-width", String(intr.image_size[0]),
      "--image-height", String(intr.image_size[1]),
    );
    args.push("--debug-unqualified");
  } else {
    throw new Error("tracker-free grid requires --lens or capture-time pixel intrinsics");
  }
  if (opts.includeMarkers === false) args.push("--no-markers");
  args.push("--output", "json");
  const out = await spawnSidecar("vpcal", args);
  const env = parseEnvelope(out);
  if (env.status && env.status !== "ok") {
    throw envelopeError(env, `tracker-free grid failed (exit ${out.exit_code})`);
  }
  return env.data as TrackerFreeGridResult;
}

/** `vpcal tracker-free verify` — 单屏时可把 screenA/B 指同一 screen.json。 */
export async function trackerFreeVerify(opts: {
  imagePath: string;
  screenA: string;
  screenB: string;
  lensJson: string;
  offsetA?: number;
  offsetB?: number | null;
  screenId?: number;
}): Promise<TrackerFreeVerifyResult> {
  const args = [
    "tracker-free", "verify",
    "--image", opts.imagePath,
    "--screen-a", opts.screenA,
    "--screen-b", opts.screenB,
    "--lens", opts.lensJson,
    "--offset-a", String(opts.offsetA ?? 0),
    "--screen-id", String(opts.screenId ?? 0),
    "--output", "json",
  ];
  if (opts.offsetB != null) args.push("--offset-b", String(opts.offsetB));
  const out = await spawnSidecar("vpcal", args);
  const env = parseEnvelope(out);
  if (env.status && env.status !== "ok") {
    throw new Error((env.error && env.error.message) || `tracker-free verify failed (exit ${out.exit_code})`);
  }
  return env.data as TrackerFreeVerifyResult;
}

/** 启动 `vpcal capture stills` 流式会话（固定机位）。 */
export function startCaptureStills(opts: {
  backend: string;
  device: string;
  outDir: string;
  width?: number | null;
  height?: number | null;
  fps?: number | null;
  transferFunction?: string;
  auto?: boolean;
  minMarkers?: number;
  previewPort?: number;
  taskId?: string;
}) {
  const args = [
    "capture", "stills",
    "--backend", opts.backend,
    "--device", String(opts.device),
    "--preview-port", String(opts.previewPort ?? 0),
    "--out", opts.outDir,
    "--min-markers", String(opts.minMarkers ?? 4),
    "--output", "ndjson",
  ];
  if (opts.auto === false) args.push("--no-auto");
  else args.push("--auto");
  if (opts.width) args.push("--width", String(opts.width));
  if (opts.height) args.push("--height", String(opts.height));
  if (opts.fps) args.push("--fps", String(opts.fps));
  if (opts.transferFunction) args.push("--transfer-function", opts.transferFunction);
  return spawnSidecarStreaming("vpcal", args, opts.taskId);
}

export const stillsFinish = (taskId: string) =>
  sidecarStdinWrite(taskId, JSON.stringify({ cmd: "finish" }));

/** px RMS 阈值：[ok 上限, warn 上限)，与 `calibrate.tsx` `RMS_THRESHOLDS.px` 同源。 */
export const RMS_PX_THRESHOLDS = Object.freeze([1, 2] as const);

/** 质量灯：RMS → ok / warn / fail（与 handoff CAL_QUALITY_LIGHT 对齐）。 */
export function qualityFromRms(rms: number | null | undefined): "ok" | "warn" | "fail" {
  if (rms == null || Number.isNaN(rms)) return "fail";
  if (rms < RMS_PX_THRESHOLDS[0]) return "ok";
  if (rms < RMS_PX_THRESHOLDS[1]) return "warn";
  return "fail";
}

/** 未知 / 空标签返回 null，调用方用 `qualityFromLabel(q) || qualityFromRms(rms)` 回退。 */
export function qualityFromLabel(q: string | null | undefined): "ok" | "warn" | "fail" | null {
  const s = String(q || "").toLowerCase();
  if (!s) return null;
  if (s === "good" || s === "ok" || s === "high") return "ok";
  if (s === "fair" || s === "warn" || s === "medium") return "warn";
  if (s === "poor" || s === "fail" || s === "bad") return "fail";
  return null;
}
