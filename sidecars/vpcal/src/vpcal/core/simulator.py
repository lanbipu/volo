"""Synthetic dataset generator (spec §8).

Implements the forward model of the §5.1.4 chain to produce ground-truth-known
data: camera poses, tracker SDK output, exact marker reprojections, optional
pixel noise/outliers, and (optionally) rendered camera images.  Used to verify
solver correctness end-to-end.

Coordinate convention for generated data: tracking is emitted in the internal
right-hand frame and the session declares ``coordinate_system = "vicon"`` (a
right-hand passthrough), so the pipeline's conversion is the identity and the
screen stays in its native UE frame.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from vpcal.core.coordinates import m_rh_from_source
from vpcal.core.observations import MarkerId, Observation
from vpcal.core.projection import CameraIntrinsics
from vpcal.core.screen_geometry import DEFAULT_MARKERS_PER_CABINET, ScreenMarker, enumerate_markers
from vpcal.core.transforms import (
    apply_transform,
    compose,
    invert_transform,
    make_transform,
    matrix_to_quat,
    quat_multiply,
    quat_to_matrix,
    stage_to_camera_transform,
)
from vpcal.models.lens import BrownConradyDistortion, LensProfile
from vpcal.models.screen import ScreenDefinition

Array = NDArray[np.float64]
_M_UE = m_rh_from_source("unreal")  # 4x4 diag(1,-1,1)


@dataclass
class GroundTruth:
    tracker_to_stage_q: list[float]
    tracker_to_stage_t: list[float]
    camera_from_tracker_q: list[float]
    camera_from_tracker_t: list[float]


@dataclass
class SimulatorConfig:
    """Bundled simulator parameters incl. the B1 error-source knobs.

    Field ④ (``bake_dot_screen_space``) and the tracking corruptions ①–③
    (``tracker_noise_*``, ``temporal_offset_frames``, ``handeye_perturbation``)
    are the error sources the sensitivity sweep walks (docs/error-budget.md).
    """

    num_poses: int = 10
    noise_px: float = 0.0
    outlier_ratio: float = 0.0
    seed: int = 0
    render_images: bool = False
    # ① tracker pose noise
    tracker_noise_mm: float = 0.0
    tracker_noise_deg: float = 0.0
    # ② image↔tracking timing mis-alignment (needs trajectory=True)
    temporal_offset_frames: float = 0.0
    # ③ reported-vs-true hand-eye offset (rotation_deg, translation_mm)
    handeye_perturbation: tuple[float, float] | None = None
    # ④ screen-space dot bake (vs the bias-free analytic splat)
    bake_dot_screen_space: bool = True
    # smooth camera sweep (required for a meaningful temporal offset)
    trajectory: bool = False
    # write a validation block so the pipeline reports an independent RMS
    holdout_ratio: float | None = None


def _look_at(eye: Array, target: Array, world_up: Array = np.array([0.0, 0.0, 1.0])) -> Array:
    """Camera-in-stage pose ``T_S_from_C`` (OpenCV cam: +Z fwd, +X right, +Y down)."""
    forward = target - eye
    forward = forward / (np.linalg.norm(forward) or 1.0)
    right = np.cross(world_up, forward)
    nr = np.linalg.norm(right)
    if nr < 1e-9:
        right = np.array([1.0, 0.0, 0.0])
    else:
        right = right / nr
    down = np.cross(forward, right)
    R = np.column_stack([right, down, forward])
    T = np.eye(4)
    T[:3, :3] = R
    T[:3, 3] = eye
    return T


def screen_center_rh(screen: ScreenDefinition) -> Array:
    """Centroid of the screen's markers in the right-hand internal frame."""
    pts = np.array([_M_UE[:3, :3] @ np.asarray(m.world) for m in enumerate_markers(screen)])
    return pts.mean(axis=0)


def _canonical_sign(v: Array, tol: float = 1e-9) -> Array:
    """Flip ``v`` so its largest-magnitude component is positive.

    SVD singular vectors are only defined up to sign, and the sign LAPACK
    returns depends on the kernel (e.g. AVX-512 vs. AVX2 OpenBLAS paths), so a
    fixed seed could otherwise yield mirrored poses on different hosts.  Ties
    within ``tol`` (far above float noise) resolve to the lowest axis index so
    a 45° direction cannot flip on noise either.
    """
    a = np.abs(v)
    i = int(np.flatnonzero(a >= a.max() - tol)[0])
    return -v if v[i] < 0 else v


def _screen_markers_and_facing(screen: ScreenDefinition) -> tuple[Array, Array]:
    """RH marker points plus the screen's summed outward (viewer-side) normal.

    Per marker the outward normal is ``∂P/∂u × ∂P/∂v`` in the right-hand frame
    (u → pattern right, v → pattern up), i.e. the side the VP-QSP pattern reads
    unmirrored from — the same right × up convention as :func:`_quad_normal`.
    """
    M = _M_UE[:3, :3]
    sections = {sec.name: sec for sec in screen.sections}
    pts, facing, e = [], np.zeros(3), 1e-4
    for m in enumerate_markers(screen, markers_per_cabinet=screen.markers_per_cabinet):
        pts.append(M @ np.asarray(m.world))
        sec = sections[m.section_name]
        du = M @ (np.asarray(sec.uv_to_world(m.u + e, m.v)) - np.asarray(sec.uv_to_world(m.u - e, m.v)))
        dv = M @ (np.asarray(sec.uv_to_world(m.u, m.v + e)) - np.asarray(sec.uv_to_world(m.u, m.v - e)))
        n = np.cross(du, dv)
        nn = np.linalg.norm(n)
        if nn > 0:
            facing += n / nn
    return np.array(pts), facing


def _standoff_frame(
    points: Array, facing: Array | None = None
) -> tuple[Array, float, float, Array, Array, Array]:
    """Host-independent PCA standoff frame of a marker point cloud.

    Returns ``(center, in_plane_extent, radius, tangent_u, tangent_v, normal)``:
    ``tangent_u``/``tangent_v`` span the cloud, ``normal`` is the camera
    standoff direction and ``(u, v, n)`` is right-handed (``u × v = n``).

    SVD singular vectors are sign-ambiguous and the sign differs between LAPACK
    kernels, so every axis is pinned here rather than taken from ``vt``:
    ``tangent_u`` by :func:`_canonical_sign`; ``normal`` toward ``facing`` (the
    side the markers face) when given, else toward the side with more markers
    in front, with ties kept at the canonical sign; ``tangent_v = n × u``.
    full_matrices=True guarantees a complete 3D basis even when the cloud is
    rank-deficient (e.g. a single planar cabinet).
    """
    center = points.mean(axis=0)
    _u, s, vt = np.linalg.svd(points - center, full_matrices=True)
    tangent_u = _canonical_sign(vt[0])
    normal = _canonical_sign(vt[2])
    in_plane_extent = float(2.0 * s[0] / np.sqrt(max(len(points) - 1, 1)))
    radius = max(in_plane_extent * 0.9, 1500.0)
    f = 0.0 if facing is None else float(np.asarray(facing) @ normal)
    if facing is not None and abs(f) > 1e-6 * (np.linalg.norm(facing) or 1.0):
        if f < 0:
            normal = -normal
    elif _front_count(points, center + radius * normal, center) < _front_count(
        points, center - radius * normal, center
    ):
        normal = -normal
    tangent_v = np.cross(normal, tangent_u)
    return center, in_plane_extent, radius, tangent_u, tangent_v, normal


def generate_camera_poses(
    screen: ScreenDefinition, num_poses: int, rng: np.random.Generator
) -> list[Array]:
    """Generate ``num_poses`` camera-in-stage poses looking at the screen."""
    markers, facing = _screen_markers_and_facing(screen)
    # PCA: tangent_u/_v span the screen, normal is the standoff direction.
    center, in_plane_extent, radius, tangent_u, tangent_v, normal = _standoff_frame(markers, facing)

    poses = []
    for _ in range(num_poses):
        depth = radius * (1.0 + rng.uniform(-0.1, 0.1))
        lateral = rng.uniform(-0.35, 0.35) * in_plane_extent
        vertical = rng.uniform(-0.25, 0.25) * in_plane_extent
        eye = center + depth * normal + lateral * tangent_u + vertical * tangent_v
        target = center + rng.uniform(-0.1, 0.1, size=3) * in_plane_extent
        poses.append(_look_at(eye, target))
    return poses


def _front_count(markers: Array, eye: Array, target: Array) -> int:
    """Count markers in front of a camera at ``eye`` looking at ``target``."""
    fwd = target - eye
    fwd = fwd / (np.linalg.norm(fwd) or 1.0)
    return int(np.sum((markers - eye) @ fwd > 0))


def generate_trajectory_poses(
    screen: ScreenDefinition, num_poses: int, rng: np.random.Generator
) -> list[Array]:
    """A *smooth, temporally-ordered* camera sweep across the screen front.

    Unlike :func:`generate_camera_poses` (independent random standpoints), these
    poses lie on a continuous path so that a fractional temporal offset between
    image and tracking can be interpolated meaningfully — the basis for the
    moving-capture timing study (error-budget B3).
    """
    markers, facing = _screen_markers_and_facing(screen)
    center, in_plane_extent, radius, tangent_u, tangent_v, normal = _standoff_frame(markers, facing)

    phase0 = float(rng.uniform(0.0, 2.0 * np.pi))
    poses = []
    for k in range(num_poses):
        u = (k / max(num_poses - 1, 1)) - 0.5  # -0.5 → +0.5 sweep
        lateral = 0.6 * u * in_plane_extent
        vertical = 0.12 * np.sin(phase0 + 2.0 * np.pi * u) * in_plane_extent
        depth = radius * (1.0 + 0.05 * np.cos(phase0 + np.pi * u))
        eye = center + depth * normal + lateral * tangent_u + vertical * tangent_v
        target = center + 0.05 * u * in_plane_extent * tangent_u
        poses.append(_look_at(eye, target))
    return poses


def _slerp(q0: Array, q1: Array, frac: float) -> Array:
    """Spherical-linear interpolation between unit quaternions (w,x,y,z)."""
    q0 = q0 / np.linalg.norm(q0)
    q1 = q1 / np.linalg.norm(q1)
    dot = float(np.dot(q0, q1))
    if dot < 0.0:  # take the shorter arc
        q1 = -q1
        dot = -dot
    if dot > 0.9995:  # nearly parallel → linear blend
        q = q0 + frac * (q1 - q0)
        return q / np.linalg.norm(q)
    theta = np.arccos(np.clip(dot, -1.0, 1.0))
    s0 = np.sin((1.0 - frac) * theta) / np.sin(theta)
    s1 = np.sin(frac * theta) / np.sin(theta)
    return s0 * q0 + s1 * q1


def _interp_camera_pose(camera_poses: list[Array], idx: float) -> Array:
    """Interpolate the camera-in-stage pose ``T_S_from_C`` at fractional ``idx``.

    The index is clamped to ``[0, n-1]``, so the last ``ceil(offset)`` frames of a
    forward temporal offset clamp to the final pose and contribute zero timing
    error — the reported per-cell mean is therefore a (slightly conservative) mix
    of offset-corrupted interior frames and uncorrupted clamped edge frames.
    """
    n = len(camera_poses)
    idx = float(np.clip(idx, 0.0, n - 1))
    i0 = int(np.floor(idx))
    i1 = min(i0 + 1, n - 1)
    frac = idx - i0
    if i0 == i1 or frac == 0.0:
        return camera_poses[i0]
    q = _slerp(matrix_to_quat(camera_poses[i0][:3, :3]), matrix_to_quat(camera_poses[i1][:3, :3]), frac)
    t = (1.0 - frac) * camera_poses[i0][:3, 3] + frac * camera_poses[i1][:3, 3]
    T = np.eye(4)
    T[:3, :3] = quat_to_matrix(q)
    T[:3, 3] = t
    return T


def _perturb_tracker_pose(
    q: Array, t: Array, noise_mm: float, noise_deg: float, rng: np.random.Generator
) -> tuple[Array, Array]:
    """Add Gaussian translation/rotation noise to a reported tracker pose."""
    t_noisy = np.asarray(t, dtype=np.float64).copy()
    if noise_mm > 0.0:
        t_noisy = t_noisy + rng.normal(0.0, noise_mm, size=3)
    q_noisy = np.asarray(q, dtype=np.float64)
    if noise_deg > 0.0:
        axis = rng.normal(size=3)
        axis /= np.linalg.norm(axis) or 1.0
        angle = np.radians(rng.normal(0.0, noise_deg))
        dq = np.array([np.cos(angle / 2.0), *(np.sin(angle / 2.0) * axis)])
        q_noisy = quat_multiply(dq, q_noisy)
        q_noisy = q_noisy / np.linalg.norm(q_noisy)
    return q_noisy, t_noisy


def forward_observations(
    screen: ScreenDefinition,
    intr: CameraIntrinsics,
    gt: GroundTruth,
    camera_poses: list[Array],
    *,
    markers_per_cabinet: int = DEFAULT_MARKERS_PER_CABINET,
    noise_px: float = 0.0,
    outlier_ratio: float = 0.0,
    rng: np.random.Generator | None = None,
    ground_truth_intr: CameraIntrinsics | None = None,
    tracker_noise_mm: float = 0.0,
    tracker_noise_deg: float = 0.0,
    temporal_offset_frames: float = 0.0,
) -> tuple[list[Observation], list[tuple[Array, Array]], dict]:
    """Project all markers for each pose into exact (+ optional noisy) pixels.

    Returns ``(observations, tracker_poses, visibility)`` where ``tracker_poses``
    are the per-frame SDK outputs ``(q, t)`` (internal RH frame) and
    ``visibility`` maps frame_id → list of (MarkerId, [u, v]) for rendering.

    When ``ground_truth_intr`` is given, pixels are projected with *that* lens
    (a lens differing from the nominal ``intr`` the solver will be handed) so
    Quick Lens Estimate recovery can be tested (QLE spec §9).

    Error-budget knobs (B1) corrupt only the *reported* tracker pose, never the
    pixels (which always reflect the true geometry):
      * ``tracker_noise_mm`` / ``tracker_noise_deg`` — Gaussian noise on T_sdk;
      * ``temporal_offset_frames`` — the tracker reports the pose sampled at
        ``frame_id + offset`` along the (interpolated) camera path, modelling
        image↔tracking mis-synchronisation.  Meaningful only for a smooth
        trajectory; for independent static standpoints leave it at 0.
    """
    rng = rng or np.random.default_rng(0)
    proj_intr = ground_truth_intr or intr
    T_S_from_O = make_transform(gt.tracker_to_stage_q, gt.tracker_to_stage_t)
    T_C_from_B = make_transform(gt.camera_from_tracker_q, gt.camera_from_tracker_t)

    markers: list[ScreenMarker] = enumerate_markers(screen, markers_per_cabinet=markers_per_cabinet)
    world_rh = np.array([_M_UE[:3, :3] @ np.asarray(m.world) for m in markers])

    observations: list[Observation] = []
    tracker_poses: list[tuple[Array, Array]] = []
    visibility: dict[int, list] = {}

    w, h = _intr_image_size(proj_intr)
    inv_T_S_from_O = invert_transform(T_S_from_O)
    for frame_id, T_S_from_C in enumerate(camera_poses):
        # TRUE tracker pose for this camera placement (spec §5.1.4) — drives the
        # pixels: T_sdk = inv(T_S_from_O) · T_S_from_C · T_C_from_B
        T_sdk = compose(inv_T_S_from_O, T_S_from_C, T_C_from_B)

        # REPORTED tracker pose — what the solver is handed.  A temporal offset
        # samples the camera path elsewhere; tracker noise perturbs the result.
        if temporal_offset_frames != 0.0:
            sampled = _interp_camera_pose(camera_poses, frame_id + temporal_offset_frames)
            T_sdk_report = compose(inv_T_S_from_O, sampled, T_C_from_B)
        else:
            T_sdk_report = T_sdk
        q_rep = matrix_to_quat(T_sdk_report[:3, :3])
        t_rep = T_sdk_report[:3, 3].copy()
        if tracker_noise_mm > 0.0 or tracker_noise_deg > 0.0:
            q_rep, t_rep = _perturb_tracker_pose(q_rep, t_rep, tracker_noise_mm, tracker_noise_deg, rng)
        q_sdk, t_sdk = q_rep, t_rep
        tracker_poses.append((q_sdk, t_sdk))

        T_C_from_S = stage_to_camera_transform(T_S_from_O, T_sdk, T_C_from_B)
        cam_pts = apply_transform(T_C_from_S, world_rh)
        vis_list = []
        for i, marker in enumerate(markers):
            pc = cam_pts[i]
            if pc[2] <= 1.0:  # behind camera
                continue
            uv = _project_one(pc, proj_intr)
            if not (0 <= uv[0] < w and 0 <= uv[1] < h):
                continue
            noisy = uv.copy()
            if noise_px > 0:
                noisy = uv + rng.normal(0.0, noise_px, size=2)
            if outlier_ratio > 0 and rng.random() < outlier_ratio:
                noisy = np.array([rng.uniform(0, w), rng.uniform(0, h)])
            observations.append(
                Observation(
                    pixel_u=float(noisy[0]),
                    pixel_v=float(noisy[1]),
                    world_rh=tuple(world_rh[i]),
                    track_q=tuple(q_sdk),
                    track_t=tuple(t_sdk),
                    frame_id=frame_id,
                    marker_id=marker.marker_id,
                )
            )
            vis_list.append((marker.marker_id, uv))
        visibility[frame_id] = vis_list
    return observations, tracker_poses, visibility


def _intr_image_size(intr: CameraIntrinsics) -> tuple[float, float]:
    return intr.image_size


def _project_one(pc: Array, intr: CameraIntrinsics) -> Array:
    from vpcal.core.projection import project_point

    return project_point(pc, intr)


def random_ground_truth(rng: np.random.Generator, *, identity: bool = False) -> GroundTruth:
    """A random (or identity) ground-truth transform pair."""
    if identity:
        return GroundTruth([1, 0, 0, 0], [0, 0, 0], [1, 0, 0, 0], [0, 0, 0])
    axis = rng.normal(size=3)
    axis /= np.linalg.norm(axis)
    angle = rng.uniform(-0.5, 0.5)
    q = [np.cos(angle / 2), *(np.sin(angle / 2) * axis)]
    t = rng.uniform(-500, 500, size=3).tolist()
    return GroundTruth(list(q), list(t), [1, 0, 0, 0], [0, 0, 0])


def default_lens(image_width: int = 1920, image_height: int = 1080) -> LensProfile:
    """A reasonable default lens for synthetic datasets."""
    return LensProfile(
        focal_length_mm=24.0,
        sensor_width_mm=36.0,
        sensor_height_mm=24.0,
        principal_point_offset_mm=(0.0, 0.0),
        image_width_px=image_width,
        image_height_px=image_height,
        distortion=BrownConradyDistortion(),
    )


def marker_size_mm(screen: ScreenDefinition, markers_per_cabinet: int) -> float:
    """Physical marker edge length: a fraction of the per-marker sub-cell.

    With markers_per_cabinet == 1 (cell-centred layout), use 90% fill to
    maximise screen utilisation while keeping a 10% dark gap between
    adjacent markers (ported from LED Mesh Toolkit DEFAULT_MARKER_FILL).

    With >1 marker per cabinet the cabinet is split 2×2, so markers shrink
    to avoid overlapping their neighbours.
    """
    if markers_per_cabinet <= 1:
        return 0.9 * min(screen.cabinet_size)
    import math

    side = max(2, math.ceil(math.sqrt(markers_per_cabinet)))
    return 0.55 * min(screen.cabinet_size) / side


def _marker_corner_uv(
    screen: ScreenDefinition, marker: ScreenMarker, markers_per_cabinet: int
) -> list[tuple[float, float]]:
    """Marker quad corners in section UV (TL, TR, BR, BL), preserving handedness."""
    section = screen.section_by_name(marker.section_name)
    size = marker_size_mm(screen, markers_per_cabinet)
    hu = 0.5 * size / section.u_extent_mm()
    hv = 0.5 * size / section.v_extent_mm()
    u, v = marker.u, marker.v
    return [(u - hu, v + hv), (u + hu, v + hv), (u + hu, v - hv), (u - hu, v - hv)]


def render_frame(
    screen: ScreenDefinition,
    intr: CameraIntrinsics,
    gt: GroundTruth,
    tracker_pose: tuple[Array, Array],
    *,
    markers_per_cabinet: int = DEFAULT_MARKERS_PER_CABINET,
    template_px: int = 96,
    bake_dot_screen_space: bool = True,
) -> NDArray[np.uint8]:
    """Render one synthetic camera image of the marker field (spec §8.3).

    With ``bake_dot_screen_space`` (default, B1④) the locator dot is baked into
    the screen-space marker template and pushed through the full perspective
    warp, so the detected centroid carries the true screen-space dot's
    perspective bias.  Setting it False restores the legacy shortcut (an
    analytic Gaussian splatted at the projected centre), which is bias-free and
    therefore *unrealistically* clean.
    """
    import cv2

    from vpcal.core.pattern import build_marker_template, encode_marker, splat_gaussian_dot

    iw, ih = intr.image_size
    w, h = int(round(iw)), int(round(ih))
    image = np.zeros((h, w), dtype=np.uint8)
    T_S_from_O = make_transform(gt.tracker_to_stage_q, gt.tracker_to_stage_t)
    T_C_from_B = make_transform(gt.camera_from_tracker_q, gt.camera_from_tracker_t)
    T_sdk = make_transform(tracker_pose[0], tracker_pose[1])
    T_C_from_S = stage_to_camera_transform(T_S_from_O, T_sdk, T_C_from_B)

    src = np.array([[0, 0], [template_px - 1, 0], [template_px - 1, template_px - 1], [0, template_px - 1]], np.float32)
    for marker in enumerate_markers(screen, markers_per_cabinet=markers_per_cabinet):
        section = screen.section_by_name(marker.section_name)
        corners_uv = _marker_corner_uv(screen, marker, markers_per_cabinet)
        world = np.array([_M_UE[:3, :3] @ section.uv_to_world(*uv) for uv in corners_uv])
        cam = apply_transform(T_C_from_S, world)
        if np.any(cam[:, 2] <= 1.0):
            continue
        px = np.array([_project_one(c, intr) for c in cam], dtype=np.float32)
        if px[:, 0].min() < -50 or px[:, 0].max() > w + 50 or px[:, 1].min() < -50 or px[:, 1].max() > h + 50:
            continue
        side = np.linalg.norm(px[0] - px[1]) + np.linalg.norm(px[1] - px[2])
        if side < 40:  # too small to be detectable
            continue
        tmpl = build_marker_template(
            encode_marker(marker.marker_id), template_px, bake_dot=bake_dot_screen_space
        )
        H = cv2.getPerspectiveTransform(src, px)
        warped = cv2.warpPerspective(tmpl, H, (w, h))
        mask = warped > 0
        image[mask] = warped[mask]
        if not bake_dot_screen_space:
            # Legacy shortcut: analytic dot at the projected centre (no bias).
            center_world = _M_UE[:3, :3] @ section.uv_to_world(marker.u, marker.v)
            cc = _project_one(apply_transform(T_C_from_S, center_world), intr)
            splat_gaussian_dot(image, float(cc[0]), float(cc[1]), sigma=max(2.0, side / 60.0))
    return image


def simulate_dataset(
    screen: ScreenDefinition,
    out_dir: str | Path,
    *,
    num_poses: int = 10,
    noise_px: float = 0.0,
    outlier_ratio: float = 0.0,
    lens: LensProfile | None = None,
    markers_per_cabinet: int | None = None,
    seed: int = 0,
    render_images: bool = True,
    ground_truth_lens: LensProfile | None = None,
    handeye_perturbation: tuple[float, float] | None = None,
    tracker_noise_mm: float = 0.0,
    tracker_noise_deg: float = 0.0,
    temporal_offset_frames: float = 0.0,
    trajectory: bool = False,
    bake_dot_screen_space: bool = True,
    holdout_ratio: float | None = None,
) -> dict:
    """Generate a full synthetic session on disk (spec §8.3).

    Writes session.json, screen/wall.json, tracking/poses.jsonl, captures/normal
    PNGs, an exact ``observations.jsonl`` (ground-truth correspondences) and
    ``ground_truth.json``.  Returns a summary dict.

    ``handeye_perturbation`` = ``(rotation_deg, translation_mm)`` sets a
    non-identity ground-truth ``T_C_from_B`` while the session keeps the
    (identity) default prior — modelling a rig whose reported hand-eye differs
    from reality (error-budget item B1③; the A3 acceptance tests depend on it).

    Error-budget knobs (B1): ``tracker_noise_mm`` / ``tracker_noise_deg`` add
    Gaussian noise to the reported tracker poses; ``temporal_offset_frames``
    mis-aligns tracking vs image (only meaningful with ``trajectory=True``, a
    smooth camera sweep); ``bake_dot_screen_space`` renders the locator dot
    through the full projection chain (vs the legacy bias-free splat shortcut);
    ``holdout_ratio`` writes a ``validation`` block so the pipeline reports an
    independent validation RMS.
    """
    import cv2

    from vpcal.io.screen_io import save_screen
    from vpcal.io.tracking_io import write_tracking
    from vpcal.models.tracking import RotationData, RotationOrder, TrackingFrame

    out = Path(out_dir)
    (out / "captures" / "normal").mkdir(parents=True, exist_ok=True)
    (out / "tracking").mkdir(parents=True, exist_ok=True)
    (out / "screen").mkdir(parents=True, exist_ok=True)

    lens = lens or default_lens()
    # Marker layout comes from the screen (the shared artifact) so simulate,
    # pattern generation and the solve-stage lookup stay in lockstep.
    mpc = markers_per_cabinet if markers_per_cabinet is not None else screen.markers_per_cabinet
    intr = CameraIntrinsics.from_lens(lens)
    # When a ground-truth lens differs from the (nominal) session lens, pixels are
    # baked with it so Quick Lens Estimate recovery can be exercised end-to-end.
    gt_intr = CameraIntrinsics.from_lens(ground_truth_lens) if ground_truth_lens else None
    rng = np.random.default_rng(seed)
    gt = random_ground_truth(rng)
    if handeye_perturbation is not None:
        rot_deg, trans_mm = handeye_perturbation
        axis = rng.normal(size=3)
        axis /= np.linalg.norm(axis)
        half = np.radians(rot_deg) / 2.0
        gt.camera_from_tracker_q = [float(np.cos(half)), *(float(x) for x in np.sin(half) * axis)]
        t_dir = rng.normal(size=3)
        t_dir /= np.linalg.norm(t_dir)
        gt.camera_from_tracker_t = [float(x) for x in trans_mm * t_dir]
    poses = (
        generate_trajectory_poses(screen, num_poses, rng)
        if trajectory
        else generate_camera_poses(screen, num_poses, rng)
    )
    # A temporal offset is only physical on a smooth trajectory (moving capture).
    # For independent static holds the camera is stationary between the image and
    # tracker samples, so any offset induces no geometric error — model it as 0.
    eff_offset = temporal_offset_frames if trajectory else 0.0
    if temporal_offset_frames != 0.0 and not trajectory:
        import warnings
        warnings.warn(
            "temporal_offset_frames ignored without trajectory=True (static holds "
            "are timing-immune by construction)", stacklevel=2,
        )
    observations, tracker_poses, visibility = forward_observations(
        screen, intr, gt, poses, markers_per_cabinet=mpc,
        noise_px=noise_px, outlier_ratio=outlier_ratio, rng=rng,
        ground_truth_intr=gt_intr,
        tracker_noise_mm=tracker_noise_mm, tracker_noise_deg=tracker_noise_deg,
        temporal_offset_frames=eff_offset,
    )

    # tracking (internal RH frame → session declares coordinate_system "vicon")
    frames = []
    for fid, (q, t) in enumerate(tracker_poses):
        frames.append(
            TrackingFrame(
                frame_id=fid, timestamp_s=fid / 30.0, position=[float(x) for x in t],
                rotation=RotationData(order=RotationOrder.QUATERNION, values=[float(x) for x in q]),
                confidence=1.0,
            )
        )
    write_tracking(frames, out / "tracking" / "poses.jsonl")
    save_screen(screen, out / "screen" / "wall.json")

    # exact observations sidecar (used by quick run on synthetic data)
    with (out / "observations.jsonl").open("w") as fh:
        for o in observations:
            fh.write(json.dumps({
                "frame_id": o.frame_id,
                "marker_id": o.marker_id.to_dict(),
                "pixel_u": o.pixel_u,
                "pixel_v": o.pixel_v,
                "confidence": 1.0,
            }) + "\n")

    if render_images:
        # Render from the TRUE per-frame pose (recomputed from the camera path),
        # NOT the reported tracker pose written to poses.jsonl — otherwise tracker
        # noise / temporal offset would warp the rendered markers away from the
        # exact pixels in observations.jsonl (pixels must reflect true geometry).
        T_S_from_O = make_transform(gt.tracker_to_stage_q, gt.tracker_to_stage_t)
        T_C_from_B = make_transform(gt.camera_from_tracker_q, gt.camera_from_tracker_t)
        inv_T_S_from_O = invert_transform(T_S_from_O)
        for fid, T_S_from_C in enumerate(poses):
            T_sdk_true = compose(inv_T_S_from_O, T_S_from_C, T_C_from_B)
            tp_true = (matrix_to_quat(T_sdk_true[:3, :3]), T_sdk_true[:3, 3].copy())
            img = render_frame(
                screen, intr, gt, tp_true, markers_per_cabinet=mpc,
                bake_dot_screen_space=bake_dot_screen_space,
            )
            cv2.imwrite(str(out / "captures" / "normal" / f"{fid:04d}.png"), img)

    session = {
        "images": {"path": "./captures/", "format": "png"},
        "tracking": {"path": "./tracking/poses.jsonl", "coordinate_system": "vicon", "frame_matching": "frame_id"},
        "screen": {"path": "./screen/wall.json"},
        "lens": lens.model_dump(mode="json", exclude={"fx", "fy", "cx", "cy"}),
        "solver": {"refine_tracker_to_camera": False, "robust_loss": "huber", "robust_loss_scale": 1.0,
                   "max_iterations": 200, "timeout_seconds": 300},
        "capture_mode": "legacy",
        # Provenance marker: synthetic dataset where observations.jsonl and
        # rendered captures legitimately coexist (the pipeline rejects that
        # combination for real captures, D5).
        "_simulator": {
            "render_images": render_images, "noise_px": noise_px,
            "tracker_noise_mm": tracker_noise_mm, "tracker_noise_deg": tracker_noise_deg,
            "temporal_offset_frames": temporal_offset_frames, "trajectory": trajectory,
        },
    }
    if holdout_ratio is not None:
        if not (0.0 < holdout_ratio < 1.0):
            raise ValueError(f"holdout_ratio must be in (0, 1), got {holdout_ratio}")
        session["validation"] = {"holdout_ratio": holdout_ratio}
    (out / "session.json").write_text(json.dumps(session, indent=2))

    gt_doc = {
        "tracker_to_stage": {"rotation": gt.tracker_to_stage_q, "translation": gt.tracker_to_stage_t},
        "camera_from_tracker": {"rotation": gt.camera_from_tracker_q, "translation": gt.camera_from_tracker_t},
        "num_poses": num_poses,
        "num_observations": len(observations),
        "noise_px": noise_px,
        "outlier_ratio": outlier_ratio,
    }
    if ground_truth_lens is not None:
        gt_doc["ground_truth_lens"] = ground_truth_lens.model_dump(
            mode="json", exclude={"fx", "fy", "cx", "cy"}
        )
    (out / "ground_truth.json").write_text(json.dumps(gt_doc, indent=2))

    return {
        "output_dir": str(out),
        "num_poses": num_poses,
        "num_observations": len(observations),
        "ground_truth": gt_doc["tracker_to_stage"],
    }


# ── Marker-map (AR path) synthesis — plan Phase A4 ───────────────────
#
# The marker map's coordinates ARE the right-hand stage frame (no UE
# conversion); tracking is emitted in the internal frame and the session
# declares coordinate_system = "vicon" (passthrough), mirroring the screen
# path's convention above.


def _quad_normal(corners: Array) -> Array:
    """Outward normal of a marker quad (TL, TR, BR, BL) — points at the viewer.

    With (right, up, normal) right-handed: (TR−TL) ∝ right, (TL−BL) ∝ up,
    so normal = (TR−TL) × (TL−BL).
    """
    n = np.cross(corners[1] - corners[0], corners[0] - corners[3])
    norm = np.linalg.norm(n)
    return n / norm if norm > 0 else np.array([0.0, 0.0, 1.0])


def _marker_map_items(marker_map) -> list[tuple[object, Array, Array | None]]:
    """(PhysicalMarkerId, world_rh, outward normal|None) per correspondence point."""
    from vpcal.core.observations import PhysicalMarkerId

    items: list[tuple[object, Array, Array | None]] = []
    for m in marker_map.markers:
        corners = m.resolved_corners()
        if corners is not None:
            n = _quad_normal(corners)
            for k in range(4):
                items.append((PhysicalMarkerId(m.marker_id, k), corners[k], n))
        else:
            items.append((PhysicalMarkerId(m.marker_id, -1), m.resolved_center(), None))
    return items


def generate_poses_for_points(
    points: Array, num_poses: int, rng: np.random.Generator,
    *, trajectory: bool = False, preferred_normal: Array | None = None,
) -> list[Array]:
    """Camera-in-stage poses looking at an arbitrary marker point cloud.

    Mirrors :func:`generate_camera_poses` / :func:`generate_trajectory_poses`
    but takes raw points (the marker map has no screen sections).
    ``preferred_normal`` picks the standoff side (e.g. the mean marker facing
    direction); otherwise the side facing more points is chosen.
    """
    center, in_plane_extent, radius, tangent_u, tangent_v, normal = _standoff_frame(
        points, preferred_normal
    )
    poses = []
    if trajectory:
        phase0 = float(rng.uniform(0.0, 2.0 * np.pi))
        for k in range(num_poses):
            u = (k / max(num_poses - 1, 1)) - 0.5
            lateral = 0.6 * u * in_plane_extent
            vertical = 0.12 * np.sin(phase0 + 2.0 * np.pi * u) * in_plane_extent
            depth = radius * (1.0 + 0.05 * np.cos(phase0 + np.pi * u))
            eye = center + depth * normal + lateral * tangent_u + vertical * tangent_v
            target = center + 0.05 * u * in_plane_extent * tangent_u
            poses.append(_look_at(eye, target))
        return poses
    for _ in range(num_poses):
        depth = radius * (1.0 + rng.uniform(-0.1, 0.1))
        lateral = rng.uniform(-0.35, 0.35) * in_plane_extent
        vertical = rng.uniform(-0.25, 0.25) * in_plane_extent
        eye = center + depth * normal + lateral * tangent_u + vertical * tangent_v
        target = center + rng.uniform(-0.1, 0.1, size=3) * in_plane_extent
        poses.append(_look_at(eye, target))
    return poses


def forward_observations_marker_map(
    marker_map,
    intr: CameraIntrinsics,
    gt: GroundTruth,
    camera_poses: list[Array],
    *,
    noise_px: float = 0.0,
    outlier_ratio: float = 0.0,
    rng: np.random.Generator | None = None,
    tracker_noise_mm: float = 0.0,
    tracker_noise_deg: float = 0.0,
    temporal_offset_frames: float = 0.0,
) -> tuple[list[Observation], list[tuple[Array, Array]]]:
    """Project the marker map's correspondence points for each camera pose.

    Same error-budget contract as :func:`forward_observations`: the corruption
    knobs touch only the *reported* tracker pose, never the pixels.  Quad
    markers facing away from the camera are culled (no occlusion model beyond
    back-face culling — sufficient for boards and calibration cubes).
    """
    rng = rng or np.random.default_rng(0)
    T_S_from_O = make_transform(gt.tracker_to_stage_q, gt.tracker_to_stage_t)
    T_C_from_B = make_transform(gt.camera_from_tracker_q, gt.camera_from_tracker_t)
    inv_T_S_from_O = invert_transform(T_S_from_O)

    items = _marker_map_items(marker_map)
    w, h = _intr_image_size(intr)
    observations: list[Observation] = []
    tracker_poses: list[tuple[Array, Array]] = []
    for frame_id, T_S_from_C in enumerate(camera_poses):
        T_sdk = compose(inv_T_S_from_O, T_S_from_C, T_C_from_B)
        if temporal_offset_frames != 0.0:
            sampled = _interp_camera_pose(camera_poses, frame_id + temporal_offset_frames)
            T_sdk_report = compose(inv_T_S_from_O, sampled, T_C_from_B)
        else:
            T_sdk_report = T_sdk
        q_rep = matrix_to_quat(T_sdk_report[:3, :3])
        t_rep = T_sdk_report[:3, 3].copy()
        if tracker_noise_mm > 0.0 or tracker_noise_deg > 0.0:
            q_rep, t_rep = _perturb_tracker_pose(q_rep, t_rep, tracker_noise_mm, tracker_noise_deg, rng)
        tracker_poses.append((q_rep, t_rep))

        T_C_from_S = stage_to_camera_transform(T_S_from_O, T_sdk, T_C_from_B)
        eye = T_S_from_C[:3, 3]
        for mid, world, normal in items:
            if normal is not None and float(normal @ (eye - world)) <= 0.0:
                continue  # back-facing quad
            pc = apply_transform(T_C_from_S, world)
            if pc[2] <= 1.0:
                continue
            uv = _project_one(pc, intr)
            if not (0 <= uv[0] < w and 0 <= uv[1] < h):
                continue
            noisy = uv.copy()
            if noise_px > 0:
                noisy = uv + rng.normal(0.0, noise_px, size=2)
            if outlier_ratio > 0 and rng.random() < outlier_ratio:
                noisy = np.array([rng.uniform(0, w), rng.uniform(0, h)])
            observations.append(
                Observation(
                    pixel_u=float(noisy[0]), pixel_v=float(noisy[1]),
                    world_rh=tuple(world), track_q=tuple(q_rep), track_t=tuple(t_rep),
                    frame_id=frame_id, marker_id=mid,
                )
            )
    return observations, tracker_poses


_TAG_RENDER_PX = 120
_QUIET_ZONE_SCALE = 1.4  # white quiet-zone quad, scaled about the tag centre


def render_marker_map_frame(
    marker_map,
    intr: CameraIntrinsics,
    gt: GroundTruth,
    tracker_pose: tuple[Array, Array],
    *,
    background: int = 64,
) -> NDArray[np.uint8]:
    """Render one synthetic camera image of the physical marker field.

    Each detectable tag is drawn as its cv2.aruco bit pattern warped onto the
    projected quad, inside a white quiet-zone quad (printed-tag look).
    """
    import cv2

    from vpcal.core.detector_physical import resolve_dictionary

    iw, ih = intr.image_size
    w, h = int(round(iw)), int(round(ih))
    image = np.full((h, w), background, dtype=np.uint8)
    T_S_from_O = make_transform(gt.tracker_to_stage_q, gt.tracker_to_stage_t)
    T_C_from_B = make_transform(gt.camera_from_tracker_q, gt.camera_from_tracker_t)
    T_sdk = make_transform(tracker_pose[0], tracker_pose[1])
    T_C_from_S = stage_to_camera_transform(T_S_from_O, T_sdk, T_C_from_B)
    eye = camera_in_stage_pose_eye(T_S_from_O, T_sdk, T_C_from_B)

    n_px = _TAG_RENDER_PX
    src = np.array([[0, 0], [n_px - 1, 0], [n_px - 1, n_px - 1], [0, n_px - 1]], np.float32)
    for m in marker_map.detectable_markers():
        tag = m.resolved_tag_id()
        if m.dictionary is None or tag is None:
            continue
        corners = m.resolved_corners()
        if float(_quad_normal(corners) @ (eye - corners.mean(axis=0))) <= 0.0:
            continue
        cam = apply_transform(T_C_from_S, corners)
        if np.any(cam[:, 2] <= 1.0):
            continue
        px = np.array([_project_one(c, intr) for c in cam], dtype=np.float32)
        if px[:, 0].min() < -50 or px[:, 0].max() > w + 50 or px[:, 1].min() < -50 or px[:, 1].max() > h + 50:
            continue
        side = np.linalg.norm(px[0] - px[1]) + np.linalg.norm(px[1] - px[2])
        if side < 40:
            continue
        centre = corners.mean(axis=0)
        quiet = centre + (corners - centre) * _QUIET_ZONE_SCALE
        quiet_px = np.array(
            [_project_one(apply_transform(T_C_from_S, qc), intr) for qc in quiet], dtype=np.int32
        )
        cv2.fillConvexPoly(image, quiet_px, 255)
        tmpl = cv2.aruco.generateImageMarker(resolve_dictionary(m.dictionary), tag, n_px)
        H = cv2.getPerspectiveTransform(src, px)
        warped = cv2.warpPerspective(
            tmpl, H, (w, h), flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_TRANSPARENT, dst=image,
        )
        image = warped
    return image


def camera_in_stage_pose_eye(T_S_from_O: Array, T_sdk: Array, T_C_from_B: Array) -> Array:
    """Camera position in the stage frame (for back-face culling)."""
    from vpcal.core.transforms import camera_in_stage_transform

    return camera_in_stage_transform(T_S_from_O, T_sdk, T_C_from_B)[:3, 3]


def simulate_marker_map_dataset(
    marker_map,
    out_dir: str | Path,
    *,
    num_poses: int = 10,
    noise_px: float = 0.0,
    outlier_ratio: float = 0.0,
    lens: LensProfile | None = None,
    seed: int = 0,
    render_images: bool = True,
    trajectory: bool = False,
    temporal_offset_frames: float = 0.0,
    tracker_noise_mm: float = 0.0,
    tracker_noise_deg: float = 0.0,
    handeye_perturbation: tuple[float, float] | None = None,
    holdout_ratio: float | None = None,
    fps: float = 30.0,
) -> dict:
    """Generate a full synthetic AR session on disk (marker-map path).

    Writes session.json (with ``marker_map`` instead of ``screen``),
    marker_map.json, tracking/poses.jsonl, captures/ PNGs (rendered tags),
    exact observations.jsonl and ground_truth.json — the marker-map analogue
    of :func:`simulate_dataset`.
    """
    import cv2

    from vpcal.io.marker_map_io import save_marker_map
    from vpcal.io.tracking_io import write_tracking
    from vpcal.models.tracking import RotationData, RotationOrder, TrackingFrame

    out = Path(out_dir)
    (out / "captures" / "normal").mkdir(parents=True, exist_ok=True)
    (out / "tracking").mkdir(parents=True, exist_ok=True)

    lens = lens or default_lens()
    intr = CameraIntrinsics.from_lens(lens)
    rng = np.random.default_rng(seed)
    gt = random_ground_truth(rng)
    if handeye_perturbation is not None:
        rot_deg, trans_mm = handeye_perturbation
        axis = rng.normal(size=3)
        axis /= np.linalg.norm(axis)
        half = np.radians(rot_deg) / 2.0
        gt.camera_from_tracker_q = [float(np.cos(half)), *(float(x) for x in np.sin(half) * axis)]
        t_dir = rng.normal(size=3)
        t_dir /= np.linalg.norm(t_dir)
        gt.camera_from_tracker_t = [float(x) for x in trans_mm * t_dir]

    items = _marker_map_items(marker_map)
    points = np.array([w for _mid, w, _n in items])
    normals = [n for _mid, _w, n in items if n is not None]
    preferred = None
    if normals:
        mean_n = np.mean(normals, axis=0)
        if np.linalg.norm(mean_n) > 1e-6:
            preferred = mean_n / np.linalg.norm(mean_n)
    poses = generate_poses_for_points(
        points, num_poses, rng, trajectory=trajectory, preferred_normal=preferred
    )

    eff_offset = temporal_offset_frames if trajectory else 0.0
    if temporal_offset_frames != 0.0 and not trajectory:
        import warnings
        warnings.warn(
            "temporal_offset_frames ignored without trajectory=True (static holds "
            "are timing-immune by construction)", stacklevel=2,
        )
    observations, tracker_poses = forward_observations_marker_map(
        marker_map, intr, gt, poses,
        noise_px=noise_px, outlier_ratio=outlier_ratio, rng=rng,
        tracker_noise_mm=tracker_noise_mm, tracker_noise_deg=tracker_noise_deg,
        temporal_offset_frames=eff_offset,
    )

    frames = []
    for fid, (q, t) in enumerate(tracker_poses):
        frames.append(
            TrackingFrame(
                frame_id=fid, timestamp_s=fid / fps, position=[float(x) for x in t],
                rotation=RotationData(order=RotationOrder.QUATERNION, values=[float(x) for x in q]),
                confidence=1.0,
            )
        )
    write_tracking(frames, out / "tracking" / "poses.jsonl")
    save_marker_map(marker_map, out / "marker_map.json")

    with (out / "observations.jsonl").open("w") as fh:
        for o in observations:
            fh.write(json.dumps({
                "frame_id": o.frame_id,
                "marker_id": o.marker_id.to_dict(),
                "pixel_u": o.pixel_u,
                "pixel_v": o.pixel_v,
                "confidence": 1.0,
            }) + "\n")

    if render_images:
        # Render from the TRUE per-frame pose (same rationale as the screen path:
        # pixels must reflect true geometry, not the corrupted reported pose).
        T_S_from_O = make_transform(gt.tracker_to_stage_q, gt.tracker_to_stage_t)
        T_C_from_B = make_transform(gt.camera_from_tracker_q, gt.camera_from_tracker_t)
        inv_T_S_from_O = invert_transform(T_S_from_O)
        for fid, T_S_from_C in enumerate(poses):
            T_sdk_true = compose(inv_T_S_from_O, T_S_from_C, T_C_from_B)
            tp_true = (matrix_to_quat(T_sdk_true[:3, :3]), T_sdk_true[:3, 3].copy())
            img = render_marker_map_frame(marker_map, intr, gt, tp_true)
            cv2.imwrite(str(out / "captures" / "normal" / f"{fid:04d}.png"), img)

    session = {
        "images": {"path": "./captures/", "format": "png"},
        "tracking": {"path": "./tracking/poses.jsonl", "coordinate_system": "vicon", "frame_matching": "frame_id"},
        "marker_map": {"path": "./marker_map.json"},
        "lens": lens.model_dump(mode="json", exclude={"fx", "fy", "cx", "cy"}),
        "solver": {"refine_tracker_to_camera": False, "robust_loss": "huber", "robust_loss_scale": 1.0,
                   "max_iterations": 200, "timeout_seconds": 300},
        "capture_mode": "legacy",
        "_simulator": {
            "render_images": render_images, "noise_px": noise_px,
            "tracker_noise_mm": tracker_noise_mm, "tracker_noise_deg": tracker_noise_deg,
            "temporal_offset_frames": temporal_offset_frames, "trajectory": trajectory,
            "fps": fps, "marker_map": True,
        },
    }
    if holdout_ratio is not None:
        if not (0.0 < holdout_ratio < 1.0):
            raise ValueError(f"holdout_ratio must be in (0, 1), got {holdout_ratio}")
        session["validation"] = {"holdout_ratio": holdout_ratio}
    (out / "session.json").write_text(json.dumps(session, indent=2))

    gt_doc = {
        "tracker_to_stage": {"rotation": gt.tracker_to_stage_q, "translation": gt.tracker_to_stage_t},
        "camera_from_tracker": {"rotation": gt.camera_from_tracker_q, "translation": gt.camera_from_tracker_t},
        "num_poses": num_poses,
        "num_observations": len(observations),
        "noise_px": noise_px,
        "outlier_ratio": outlier_ratio,
        "temporal_offset_frames": temporal_offset_frames,
        "fps": fps,
    }
    (out / "ground_truth.json").write_text(json.dumps(gt_doc, indent=2))

    return {
        "output_dir": str(out),
        "num_poses": num_poses,
        "num_observations": len(observations),
        "ground_truth": gt_doc["tracker_to_stage"],
    }


def simulate_from_config(
    screen: ScreenDefinition,
    out_dir: str | Path,
    config: SimulatorConfig,
    *,
    lens: LensProfile | None = None,
    markers_per_cabinet: int | None = None,
    ground_truth_lens: LensProfile | None = None,
) -> dict:
    """Run :func:`simulate_dataset` from a :class:`SimulatorConfig` bundle."""
    return simulate_dataset(
        screen, out_dir,
        num_poses=config.num_poses, noise_px=config.noise_px,
        outlier_ratio=config.outlier_ratio, lens=lens,
        markers_per_cabinet=markers_per_cabinet, seed=config.seed,
        render_images=config.render_images, ground_truth_lens=ground_truth_lens,
        handeye_perturbation=config.handeye_perturbation,
        tracker_noise_mm=config.tracker_noise_mm, tracker_noise_deg=config.tracker_noise_deg,
        temporal_offset_frames=config.temporal_offset_frames,
        trajectory=config.trajectory, bake_dot_screen_space=config.bake_dot_screen_space,
        holdout_ratio=config.holdout_ratio,
    )
