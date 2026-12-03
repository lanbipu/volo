# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`vpcal` is a **Virtual Production spatial calibration toolkit** — it solves the rigid transform between a camera tracking system and the LED stage coordinate system (tracker-to-stage), so the render engine can accurately composite CG content onto the physical LED wall.

**Phase 1 (QuickSpatialCal MVP)** is complete: an offline pipeline that takes captured images of VP-QSP calibration markers displayed on an LED screen, paired with synchronous camera tracking data, and solves the 6-DoF tracker-to-stage transform via bundle adjustment (Ceres Solver, with scipy fallback).

**Quick Lens Estimate (Level 2)** adds optional joint lens estimation when no master lens is available: `vpcal quick run --estimate-lens` frees lens params (default `k1,k2,cx,cy`) alongside the spatial registration in one solve, gated by an observability module (`qa/observability.py`) that decides which params are observable and reverts confounded ones. The result is a **session-coupled, non-master** estimate carrying a mandatory identifiability warning. It runs on the **scipy backend** (the gates need full parameter covariance/correlation); the Ceres backend stays primary for the default lens-fixed path. See `../docs/vpcal_quick_lens_estimate_spec.md`.

The project follows the house CLI contract defined in `../docs/CLI_DESIGN_SPEC.md` — contract-first, CLI mandatory, JSON envelope output.

## Build, test, run

Python **>=3.11**. The build uses scikit-build-core to compile the C++ Ceres solver module; if no C++ toolchain is available, the pure-Python scipy backend activates transparently at runtime.

```bash
cd vpcal
pip install -e ".[dev]"          # editable install with dev deps (pytest, pytest-cov)
pytest                           # full suite (321 tests; 3 skip without B2 real data), run from repo root
pytest tests/unit/               # unit tests only
pytest tests/integration/        # integration tests only
pytest -k "test_solver"          # by keyword
pytest --cov=vpcal --cov-report=term-missing   # with coverage (~88%)

vpcal --help                     # CLI entry point
vpcal quick run session.json     # full pipeline: validate → detect → solve → report
vpcal simulate --out-dir /tmp/sim  # generate synthetic dataset with known ground truth
vpcal pattern generate --screen screen.json --out-dir /tmp/patterns  # generate VP-QSP patterns
vpcal screen create --width 5000 --height 2700 -o screen.json  # create screen definition
vpcal report generate result.json  # generate QA report from calibration result
vpcal export opentrackio result.json tracking.csv  # export calibrated data as OpenTrackIO JSONL
# AR mode (no LED wall): the marker 3D truth comes from a surveyed marker map
vpcal marker-map create --from-csv survey.csv --frame-name "..." --out map.json  # survey CSV → map
vpcal marker-map board --dict DICT_APRILTAG_36h11 --ids 0-11 --out-dir boards/   # printable tags
vpcal marker-map cube --size-mm 300 --dict DICT_APRILTAG_36h11 --out-dir cube/   # DIY calibration cube
vpcal marker-map rebase map.json --to-ground --out map2.json  # explicit ground re-base (audited)
vpcal simulate --marker-map map.json --output-dir /tmp/ar     # synthetic AR session
vpcal verify overlay --config session.json --result result.json --out annotated/  # eyes-on check
vpcal capture delay-cal --config session.json --result result.json \
    --video frames/ --tracking poses.jsonl   # video↔tracking delay (swing test, offline)
AI_AGENT=1 vpcal quick run session.json  # agent mode: defaults to JSON output
```

## Architecture

### Pipeline (`core/pipeline.py`)

The calibration pipeline runs four stages: **validate → detect → solve → report**.

1. **Validate** (`core/validator.py`): parse `SessionConfig`, check file paths exist, verify lens model support
2. **Detect** (`core/detector.py`): find self-developed **VP-QSP** markers (32-bit Grid-Position codec + CRC-8) in captured images — OpenCV is used only for primitives (contour finding, perspective rectification); the marker codec, topology check and sub-pixel centroid are vpcal's own (**not** OpenCV ArUco). Or load a pre-computed `observations.jsonl` from `vpcal simulate`
3. **Solve** (`core/solver.py` → `core/solver_scipy.py`): bundle adjustment minimizing reprojection error; prefers compiled Ceres module, falls back to scipy `least_squares`
4. **Report**: compute quality metrics (RMS, inlier/outlier ratio, confidence level), assemble `CalibrationResult`

### Solver dual-backend

- **Primary**: C++ Ceres Solver compiled via CMake FetchContent, exposed to Python through pybind11 (`src/vpcal_solver/`). Uses Huber robust loss, analytic Jacobian via `ceres::AutoDiffCostFunction`.
- **Fallback**: Pure-Python scipy `least_squares` with identical residual formulation (`core/solver_scipy.py`). Slower, no covariance estimation, but zero native dependencies.

The active backend is reported in `CalibrationResult.solver_diagnostics.solver_backend` (`"ceres"` or `"scipy"`).

### Coordinate systems (`core/coordinates.py`, `core/transforms.py`)

Tracking data arrives in vendor-specific coordinate systems (Unreal LHS, OptiTrack RHS, Vicon RHS, FreeD Euler). `coordinates.py` provides the rotation matrix `m_rh_from_source()` that converts any supported system to the internal right-handed convention before solving.

### CLI contract

All subcommands follow `CLI_DESIGN_SPEC.md`:
- `--output text|json|ndjson|stream-json` — structured JSON envelope on stdout
- `AI_AGENT=1` env var defaults output to `json`
- Deterministic exit codes (see `docs/exit-codes.md`): 0=success, 1=runtime, 2=arg, 3=config, 5=resource, 6=precondition, 7=timeout, 9=partial
- `vpcal manifest` emits the contract manifest (canonical operation_id → CLI command mapping)

## Gotchas

- The C++ solver module (`_vpcal_solver`) requires CMake + a C++17 compiler + internet (FetchContent pulls Ceres/Eigen). If the build fails or is skipped, everything still works via scipy — tests explicitly cover both paths (`tests/integration/test_solver_fallback.py`).
- `vpcal simulate` produces synthetic data with `observations.jsonl` — the pipeline detects this file and skips image detection, enabling solver verification to < 0.01 px RMS.
- Screen definitions can be JSON (from `vpcal screen create`) or OBJ mesh (from `vpcal screen import`).
- The project's reference specs live in the parent workspace at `../docs/` (OpenTrackIO, OpenLensIO, OpenCV conversion math, CLI design spec).
