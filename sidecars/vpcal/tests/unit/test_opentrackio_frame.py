"""OpenTrackIO spec-frame export: axis conventions (remediation A1.1).

The spec frame is right-hand, Z-up, Y = camera-forward, X = camera-right.
Internal is X-forward / Y-left / Z-up.
"""

from __future__ import annotations

import json

import numpy as np

from vpcal.core.coordinates import (
    M3_RH_FROM_OPENCV,
    m_rh_from_source,
    to_opentrackio_transform,
)
from vpcal.core.simulator import default_lens
from vpcal.core.transforms import matrix_to_quat
from vpcal.io.export.opentrackio import export_opentrackio
from vpcal.models.lens import BrownConradyDistortion
from vpcal.models.tracking import extract_opentrackio_lens_fields

IDENT = (np.array([1.0, 0, 0, 0]), np.zeros(3))


def test_spec_frame_y_is_camera_forward(tmp_path):
    """Level forward-facing OpenCV camera (+Z_cv along +X_rh, -Y_cv along +Z_rh)
    must export to OpenTrackIO pan=tilt=roll=0 (+Y_otio forward, +Z_otio up)."""
    out = tmp_path / "otio.jsonl"
    q_level_fwd = matrix_to_quat(M3_RH_FROM_OPENCV)
    tp = [(0, 0.0, q_level_fwd, np.array([2000.0, 300.0, 1500.0]))]
    export_opentrackio(tp, IDENT, IDENT, default_lens(), out)
    s = json.loads(out.read_text().splitlines()[0])
    tr = s["transforms"][0]
    # Zero euler ⇔ camera forward is +Y in the OpenTrackIO frame.
    assert abs(tr["rotation"]["pan"]) < 1e-9
    assert abs(tr["rotation"]["tilt"]) < 1e-9
    assert abs(tr["rotation"]["roll"]) < 1e-9
    # Position permutes (x,y,z)_internal → (-y, x, z)_otio, mm → m.
    assert abs(tr["translation"]["x"] - (-0.3)) < 1e-12
    assert abs(tr["translation"]["y"] - 2.0) < 1e-12
    assert abs(tr["translation"]["z"] - 1.5) < 1e-12


def test_tangential_distortion_scaled_by_focal_length(tmp_path):
    """OpenLensIO tangential coeffs have units mm^-1 (p_i / F, NOT p_i / F^2)."""
    out = tmp_path / "otio_tan.jsonl"
    lens = default_lens().model_copy(
        update={
            "focal_length_mm": 35.0,
            "distortion": BrownConradyDistortion(k1=-0.06, k2=0.01, k3=-0.002, p1=0.0021, p2=-0.0014),
        }
    )
    q_level_fwd = matrix_to_quat(M3_RH_FROM_OPENCV)
    tp = [(0, 0.0, q_level_fwd, np.zeros(3))]
    export_opentrackio(tp, IDENT, IDENT, lens, out)
    s = json.loads(out.read_text().splitlines()[0])
    dist = s["lens"]["distortion"][0]
    np.testing.assert_allclose(dist["tangential"], [0.0021 / 35.0, -0.0014 / 35.0], atol=1e-12)
    extracted = extract_opentrackio_lens_fields(s)
    assert abs(extracted["distortion_p1"] - 0.0021) < 1e-12
    assert abs(extracted["distortion_p2"] - (-0.0014)) < 1e-12


def test_to_opentrackio_transform_roundtrip():
    """to_opentrackio_transform inverts via the m_rh_from_source('opentrackio') map."""
    rng = np.random.default_rng(3)
    # Random proper rotation + translation.
    A = rng.normal(size=(3, 3))
    Q, _ = np.linalg.qr(A)
    if np.linalg.det(Q) < 0:
        Q[:, 0] *= -1
    T_rh = np.eye(4)
    T_rh[:3, :3] = Q
    T_rh[:3, 3] = rng.normal(size=3) * 1000
    T_otio = to_opentrackio_transform(T_rh)
    M = m_rh_from_source("opentrackio")
    back = M @ T_otio @ np.linalg.inv(M)
    assert np.allclose(back, T_rh, atol=1e-12)


def test_m_rh_from_opentrackio_axes():
    """Built-in 'opentrackio' source maps spec axes onto internal axes."""
    M3 = m_rh_from_source("opentrackio")[:3, :3]
    assert np.allclose(M3 @ [0, 1, 0], [1, 0, 0])   # spec Y (fwd) → internal X (fwd)
    assert np.allclose(M3 @ [1, 0, 0], [0, -1, 0])  # spec X (right) → internal -Y
    assert np.allclose(M3 @ [0, 0, 1], [0, 0, 1])   # Z-up preserved
    assert np.isclose(np.linalg.det(M3), 1.0)       # proper rotation (no flip)


def test_sample_timestamp_is_unsigned_with_correct_carry(tmp_path):
    """seconds/nanoseconds must both be unsigned and in range (spec-conformant).

    ts=1.9999999996 rounds to 2.0 s exactly — a naive frac*1e9 would emit
    nanoseconds=1000000000 (out of range) next to seconds=1.
    """
    out = tmp_path / "otio.jsonl"
    q, t = np.array([1.0, 0, 0, 0]), np.zeros(3)
    tp = [(0, 1.9999999996, q, t), (1, 0.25, q, t)]
    export_opentrackio(tp, IDENT, IDENT, default_lens(), out)
    samples = [json.loads(line) for line in out.read_text().splitlines()]
    st0 = samples[0]["timing"]["sampleTimestamp"]
    assert (st0["seconds"], st0["nanoseconds"]) == (2, 0)
    st1 = samples[1]["timing"]["sampleTimestamp"]
    assert (st1["seconds"], st1["nanoseconds"]) == (0, 250_000_000)
    for st in (st0, st1):
        assert st["seconds"] >= 0 and 0 <= st["nanoseconds"] <= 999_999_999


def test_negative_shifted_timestamp_is_rejected(tmp_path):
    """A delay shift pushing a 0-based clock negative must not silently emit
    a non-conformant unsigned-field underflow."""
    import pytest

    from vpcal.core.errors import PreconditionError

    out = tmp_path / "otio.jsonl"
    tp = [(0, 0.0, np.array([1.0, 0, 0, 0]), np.zeros(3))]
    with pytest.raises(PreconditionError, match="unsigned"):
        export_opentrackio(tp, IDENT, IDENT, default_lens(), out, applied_delay_ms=-40.0)


def test_ue_frame_optin_flagged(tmp_path):
    """--frame ue keeps the legacy UE path, flags NON-SPEC, and uses UE X-forward Euler axes."""
    out = tmp_path / "otio_ue.jsonl"
    # Pure +30 deg nose-up camera pitch in RH (+X fwd, +Y left, +Z up) = Ry(-30 deg).
    ang = np.radians(-30.0)
    R_pitch_up = np.array([
        [np.cos(ang), 0.0, np.sin(ang)],
        [0.0, 1.0, 0.0],
        [-np.sin(ang), 0.0, np.cos(ang)],
    ])
    # Express the OpenCV camera axes (+Z optical fwd, +X right, +Y down) under R_pitch_up.
    q_cam_cv = matrix_to_quat(R_pitch_up @ M3_RH_FROM_OPENCV)
    tp = [(0, 0.0, q_cam_cv, np.array([2000.0, 300.0, 1500.0]))]
    export_opentrackio(tp, IDENT, IDENT, default_lens(), out, frame="ue")
    s = json.loads(out.read_text().splitlines()[0])
    assert "NON-SPEC" in s["tracker"]["notes"]
    tr = s["transforms"][0]
    # UE frame: Y flips relative to internal, no axis permutation.
    assert abs(tr["translation"]["x"] - 2.0) < 1e-12
    assert abs(tr["translation"]["y"] - (-0.3)) < 1e-12
    assert abs(tr["translation"]["z"] - 1.5) < 1e-12
    # Pure +30 deg pitch must land on tilt (NOT swapped onto roll).
    assert abs(tr["rotation"]["pan"]) < 1e-6
    assert abs(tr["rotation"]["tilt"] - 30.0) < 1e-6
    assert abs(tr["rotation"]["roll"]) < 1e-6
