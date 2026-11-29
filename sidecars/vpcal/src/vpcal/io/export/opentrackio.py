"""OpenTrackIO export of calibrated tracking (spec §11).

For each raw tracking frame, the calibrated camera pose in the stage frame is:

    T_S_from_C = T_S_from_O · T_sdk · inv(T_C_from_B)         (right-hand)

By default the pose is written in the OpenTrackIO spec frame (right-hand,
Z-up, Y = camera-forward) as the ``transforms.camera_to_world`` compound
(translation in metres, rotation as intrinsic-ZXY pan/tilt/roll degrees).
``frame="ue"`` instead writes the Unreal left-hand frame — explicitly
non-spec, flagged in ``tracker.notes`` of every sample.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from vpcal.core.coordinates import (
    camera_pose_rh_opencv_to_opentrackio,
    camera_pose_rh_opencv_to_ue,
    matrix_to_opentrackio_euler,
    matrix_to_ue_euler,
)
from vpcal.core.errors import ArgumentError, PreconditionError
from vpcal.core.transforms import camera_in_stage_transform, make_transform
from vpcal.models.lens import LensProfile

Array = NDArray[np.float64]
_MM_TO_M = 1e-3

# OpenTrackIO protocol version (JSON schema: 3-element integer array).
_PROTOCOL_VERSION = [1, 0, 0]

_UE_FRAME_NOTE = (
    "coordinateSystem: Unreal Engine left-hand (X-fwd/Y-right/Z-up) — "
    "NON-SPEC frame, exported with vpcal --frame ue"
)
_SESSION_ESTIMATE_NOTE = (
    "session-coupled quick lens estimate (non-master); "
    "calibrationHistory: vpcal Quick Lens Estimate v1.0"
)


def _delay_note(delay_ms: float) -> str:
    """Anti-double-compensation flag (plan C3): the timestamps are already shifted."""
    return (
        f"delayCompensated: vpcal shifted sample timestamps by {delay_ms:+.1f} ms "
        "(tracking-leads-video); do NOT apply a tracking delay again downstream"
    )


def _sample_id(frame_id: int) -> str:
    """Deterministic spec-conformant ``urn:uuid:`` sample id for a frame."""
    return f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'vpcal:sample:{frame_id}')}"


def _lens_block(lens: LensProfile) -> dict:
    """OpenTrackIO/OpenLensIO lens block from a vpcal LensProfile (QLE spec §7.1).

    Brown-Conrady coefficients are normalised from vpcal dimensionless OpenCV
    coordinates to the mm-based OpenLensIO/OpenTrackIO form ``l_i = k_i / F^(2i)``,
    ``q_i = p_i / F`` (units mm^-1, matching UE ``ConvertBrownConradyOTRKToOpenCV``).
    The principal point becomes a mm projection offset
    ``∆P = w·(cx/wshader − 0.5)`` (= principal_point_offset_mm; 0 when centred).

    The coefficients are the OpenCV forward model (undistorted → distorted),
    hence the "Brown-Conrady U-D" model label (../docs/OpenCV_to_OpenTrackIO.md).
    """
    F = lens.focal_length_mm
    f2, f4, f6 = F * F, F**4, F**6
    d = lens.distortion
    w, h = lens.sensor_width_mm, lens.sensor_height_mm
    ws, hs = lens.image_width_px, lens.image_height_px
    block: dict = {
        "pinholeFocalLength": F,
        "distortion": [
            {
                "model": "Brown-Conrady U-D",
                "radial": [d.k1 / f2, d.k2 / f4, d.k3 / f6],
                "tangential": [d.p1 / F, d.p2 / F],
            }
        ],
        "projectionOffset": {
            "x": w * (lens.cx / ws - 0.5),
            "y": h * (lens.cy / hs - 0.5),
        },
    }
    if lens.entrance_pupil_offset_mm is not None:
        # OpenTrackIO/camdkit lens.entrancePupilOffset is metres (architecture §4.3).
        block["entrancePupilOffset"] = lens.entrance_pupil_offset_mm * _MM_TO_M
    return block


def _camera_to_world_sample(
    frame_id: int,
    timestamp_s: float,
    T_S_from_C_out: Array,
    lens: LensProfile,
    session_estimate: bool,
    frame_note: str | None,
    *,
    frame: str = "spec",
) -> dict:
    # OpenTrackIO sampleTimestamp seconds/nanoseconds are both unsigned; a
    # delay shift on a take whose tracking clock starts near 0 can push the
    # first samples negative — refuse rather than emit a non-conformant file.
    total_ns = round(timestamp_s * 1e9)
    if total_ns < 0:
        raise PreconditionError(
            f"sample timestamp {timestamp_s:.6f} s (frame {frame_id}) is negative "
            "after the delay shift — OpenTrackIO sampleTimestamp is unsigned; "
            "rebase the tracking timestamps (start >= |delay|) or export "
            "without --apply-delay",
            details={"frame_id": frame_id, "timestamp_s": timestamp_s},
        )
    seconds, nanoseconds = divmod(total_ns, 1_000_000_000)
    t = T_S_from_C_out[:3, 3]
    if frame == "ue":
        pan, tilt, roll = matrix_to_ue_euler(T_S_from_C_out[:3, :3])
    else:
        pan, tilt, roll = matrix_to_opentrackio_euler(T_S_from_C_out[:3, :3])
    tracker: dict = {"status": "calibrated", "recording": False}
    # Discipline §7 #1: a session-coupled quick estimate is NEVER a master lens;
    # the schema forbids custom lens keys, so the flag lives in tracker.notes.
    domain_note = (
        f"lensImageDomain: {lens.image_domain}"
        if lens.image_domain != "unknown" else None
    )
    notes = "; ".join(
        n for n in (
            _SESSION_ESTIMATE_NOTE if session_estimate else None,
            domain_note,
            frame_note,
        ) if n
    )
    if notes:
        tracker["notes"] = notes
    return {
        "protocol": {"name": "OpenTrackIO", "version": _PROTOCOL_VERSION},
        "sampleId": _sample_id(frame_id),
        "timing": {
            "sequenceNumber": frame_id,
            "sampleTimestamp": {
                "seconds": seconds,
                "nanoseconds": nanoseconds,
            },
        },
        "tracker": tracker,
        "lens": _lens_block(lens),
        "transforms": [
            {
                "translation": {"x": float(t[0]) * _MM_TO_M, "y": float(t[1]) * _MM_TO_M, "z": float(t[2]) * _MM_TO_M},
                "rotation": {"pan": pan, "tilt": tilt, "roll": roll},
                "id": "camera_to_world",
            }
        ],
    }


def export_opentrackio(
    tracker_poses: list[tuple[int, float, Array, Array]],
    tracker_to_stage: tuple[Array, Array],
    camera_from_tracker: tuple[Array, Array],
    lens: LensProfile,
    out_path: str | Path,
    *,
    session_estimate: bool = False,
    frame: str = "spec",
    applied_delay_ms: float | None = None,
) -> int:
    """Export calibrated camera poses to OpenTrackIO JSONL.

    ``tracker_poses`` is a list of ``(frame_id, timestamp_s, q_internal,
    t_internal)`` SDK outputs (right-hand frame).  When ``session_estimate`` is
    True the sample is tagged (in ``tracker.notes``) as a non-master
    session-coupled estimate (QLE spec §7.2).  ``frame`` selects the output
    pose frame: ``"spec"`` (default, OpenTrackIO RH Z-up Y-forward) or ``"ue"``
    (Unreal left-hand, non-spec, flagged in notes).

    ``applied_delay_ms`` (plan C3): re-timestamp each sample by the measured
    video↔tracking delay — a pose recorded at t describes the camera at video
    time ``t + delay`` (tracking-leads-video convention), so the delay is
    ADDED to every timestamp and each sample is flagged as already
    compensated (anti-double-compensation).  Returns the sample count.
    """
    if frame not in ("spec", "ue"):
        raise ArgumentError(f"unsupported export frame: {frame!r} (expected 'spec' or 'ue')")
    to_out = camera_pose_rh_opencv_to_opentrackio if frame == "spec" else camera_pose_rh_opencv_to_ue
    notes = [n for n in (_UE_FRAME_NOTE if frame == "ue" else None,
                         _delay_note(applied_delay_ms) if applied_delay_ms is not None else None) if n]
    frame_note = "; ".join(notes) if notes else None
    shift_s = (applied_delay_ms or 0.0) * 1e-3
    T_S_from_O = make_transform(np.asarray(tracker_to_stage[0]), np.asarray(tracker_to_stage[1]))
    T_C_from_B = make_transform(np.asarray(camera_from_tracker[0]), np.asarray(camera_from_tracker[1]))
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with out.open("w") as fh:
        for frame_id, ts, q, t in tracker_poses:
            T_sdk = make_transform(np.asarray(q), np.asarray(t))
            T_S_from_C = camera_in_stage_transform(T_S_from_O, T_sdk, T_C_from_B)
            sample = _camera_to_world_sample(
                frame_id, ts + shift_s, to_out(T_S_from_C), lens, session_estimate, frame_note, frame=frame
            )
            fh.write(json.dumps(sample, ensure_ascii=False) + "\n")
            n += 1
    return n
