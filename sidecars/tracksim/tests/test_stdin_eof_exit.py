"""Regression test: `tracksim run` exits promptly on stdin EOF when piped."""

from __future__ import annotations

from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import time

from tests.test_cli_conformance import _make_freed_config

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")


def _env() -> dict[str, str]:
    env = {
        **os.environ,
        "PYTHONPATH": _SRC_DIR,
        "PYSDL3_NO_UPDATE_CHECK": "1",
    }
    env.pop("VOLO_EXIT_ON_STDIN_EOF", None)
    return env


def test_run_unbounded_exits_promptly_on_stdin_eof() -> None:
    cfg_path = _make_freed_config(59991)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tracksim",
            "run",
            "--source",
            "static",
            "--protocol",
            "freed",
            "--rate",
            "20",
            "--config",
            cfg_path,
            "-o",
            "ndjson",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_env(),
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        first_line = proc.stdout.readline()
        assert first_line, "expected initial NDJSON start event"
        start_ev = json.loads(first_line)
        assert start_ev["type"] == "start"

        t0 = time.monotonic()
        proc.stdin.close()
        rc = proc.wait(timeout=3.0)
        elapsed = time.monotonic() - t0
        assert rc == 0, f"expected clean exit 0 on stdin EOF, got {rc}"
        assert elapsed < 1.0, f"stdin EOF stop took too long: {elapsed:.3f}s"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        try:
            os.unlink(cfg_path)
        except OSError:
            pass


def test_run_finite_track_with_closed_stdin_completes_to_exhaustion() -> None:
    """Standalone finite `--source track` (no `--loop`) must not abort on closed pipe stdin."""
    cfg_path = _make_freed_config(59992)
    track = {
        "schema": "tracksim.track/1",
        "rate": 100.0,
        "camera": "CamA",
        "frames": [
            {"t": 0.00, "pose": {"x": 0.0, "y": 0.0, "z": 1.5, "pan": 0.0, "tilt": 0.0, "roll": 0.0, "focal_length": 35.0, "focus_distance": 3.0}},
            {"t": 0.01, "pose": {"x": 0.1, "y": 0.0, "z": 1.5, "pan": 1.0, "tilt": 0.0, "roll": 0.0, "focal_length": 35.0, "focus_distance": 3.0}},
            {"t": 0.02, "pose": {"x": 0.2, "y": 0.0, "z": 1.5, "pan": 2.0, "tilt": 0.0, "roll": 0.0, "focal_length": 35.0, "focus_distance": 3.0}},
        ],
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
        json.dump(track, tf)
        track_path = tf.name

    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tracksim",
                "run",
                track_path,
                "--source",
                "track",
                "--protocol",
                "freed",
                "--rate",
                "100",
                "--config",
                cfg_path,
                "-o",
                "ndjson",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_env(),
        )
        out, err = proc.communicate(input="", timeout=5.0)
        assert proc.returncode == 0, f"stderr={err}"
        events = [json.loads(line) for line in out.splitlines() if line.strip()]
        results = [ev for ev in events if ev.get("type") == "result"]
        assert results, f"expected result event, got {events}"
        assert results[-1]["reason"] == "source-exhausted"
        assert results[-1]["total_packets"] >= 3
    finally:
        for p in (cfg_path, track_path):
            try:
                os.unlink(p)
            except OSError:
                pass
