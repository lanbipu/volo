#!/usr/bin/env bash
# Build a single-file macOS/Linux executable for the `vpcal` sidecar with PyInstaller.
#
# Usage: ./build_exe.sh [--require-solver]
# Output: <workspace-root>/target/sidecar-vendor/<platform>/vpcal
#
# Output dir MUST be the WORKSPACE-ROOT `target/sidecar-vendor/<platform>/` —
# the same layout `volo_shared::sidecar_locate` searches. SCRIPT_DIR is
# `sidecars/vpcal`, so the workspace root is TWO levels up.
#
# Uses the sidecar's own .venv (which must carry the `dev` extra, incl.
# pyinstaller>=6.0). Compiled native extensions (`_vpcal_solver`, and optional
# `_vpcal_capture` for DeckLink) are resolved via the venv Python's exact
# `platlib` + `EXT_SUFFIX` ABI tag and bundled via `--add-binary`; pass
# `--require-solver` (or set `VPCAL_REQUIRE_SOLVER=1`) in CI/release builds to
# fail loudly if `_vpcal_solver` is absent.
# Re-runnable: stale build/spec/output paths are wiped first.
set -euo pipefail

REQUIRE_SOLVER="${VPCAL_REQUIRE_SOLVER:-0}"
for arg in "$@"; do
    case "$arg" in
        --require-solver) REQUIRE_SOLVER=1 ;;
        *) echo "error: unknown argument: $arg" >&2; exit 2 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
VENV="$SCRIPT_DIR/.venv"

if [[ ! -x "$VENV/bin/pyinstaller" ]]; then
    echo "error: $VENV/bin/pyinstaller not found." >&2
    echo "Install the dev extra into the sidecar venv first, e.g.:" >&2
    echo "  python3.12 -m venv $VENV && $VENV/bin/pip install -e '$SCRIPT_DIR[dev]'" >&2
    exit 1
fi

case "$(uname -s)/$(uname -m)" in
    Darwin/arm64) PLATFORM="darwin-arm64" ;;
    Darwin/x86_64) PLATFORM="darwin-x86_64" ;;
    Linux/x86_64) PLATFORM="linux-x86_64" ;;
    Linux/aarch64) PLATFORM="linux-aarch64" ;;
    *) echo "unsupported platform: $(uname -s)/$(uname -m)" >&2; exit 1 ;;
esac

OUT="$ROOT/target/sidecar-vendor/$PLATFORM"
WORK="$SCRIPT_DIR/build/pyinstaller"

rm -rf "$WORK" "$OUT/vpcal"
mkdir -p "$OUT" "$WORK"

# Probe compiled native extensions using the venv Python's exact EXT_SUFFIX so
# stale ABI builds in another python3.x site-packages dir can never be picked up.
resolve_ext() {
    local mod_name="$1"
    "$VENV/bin/python" - "$SCRIPT_DIR/src/vpcal" "$mod_name" <<'PY'
import pathlib, sys, sysconfig

src_pkg = pathlib.Path(sys.argv[1])
mod_name = sys.argv[2]
ext_suffix = sysconfig.get_config_var("EXT_SUFFIX") or ".so"
platlib_pkg = pathlib.Path(sysconfig.get_path("platlib")) / "vpcal"

hits = []
for base in (platlib_pkg, src_pkg):
    cand = base / f"{mod_name}{ext_suffix}"
    if cand.is_file():
        resolved = str(cand.resolve())
        if resolved not in hits:
            hits.append(resolved)

if len(hits) > 1:
    sys.stderr.write(f"error: ambiguous {mod_name} extensions found: {hits}\n")
    sys.exit(2)
if len(hits) == 1:
    print(hits[0])
PY
}

EXTRA_ARGS=()
SOLVER_SO="$(resolve_ext "_vpcal_solver")"
if [[ -n "$SOLVER_SO" ]]; then
    echo "Bundling native Ceres solver: $SOLVER_SO"
    EXTRA_ARGS+=(--add-binary "$SOLVER_SO:vpcal")
elif [[ "$REQUIRE_SOLVER" == "1" ]]; then
    echo "error: compiled _vpcal_solver extension matching venv ABI not found (--require-solver)." >&2
    exit 1
else
    echo "warning: _vpcal_solver not found; packaged vpcal will fall back to scipy." >&2
fi

CAPTURE_SO="$(resolve_ext "_vpcal_capture")"
if [[ -n "$CAPTURE_SO" ]]; then
    echo "Bundling native DeckLink capture extension: $CAPTURE_SO"
    EXTRA_ARGS+=(--add-binary "$CAPTURE_SO:vpcal")
fi

# Distinguish "cyndilib not installed" (skip) from "installed but broken" (fail loudly).
NDI_STATE="$("$VENV/bin/python" - <<'PY'
import importlib, importlib.util, sys
if importlib.util.find_spec("cyndilib") is None:
    print("absent")
    sys.exit(0)
try:
    importlib.import_module("cyndilib")
    print("ok")
except Exception as exc:
    sys.stderr.write(f"error: cyndilib is installed in venv but failed to import: {exc}\n")
    sys.exit(1)
PY
)"
if [[ "$NDI_STATE" == "ok" ]]; then
    echo "Bundling cyndilib (NDI support)"
    EXTRA_ARGS+=(--collect-all cyndilib)
else
    echo "note: cyndilib not installed in $VENV; skipping NDI runtime collection." >&2
fi

# Collection notes:
#   --collect-all cv2          : opencv ships native .so PyInstaller's graph misses.
#   --collect-submodules scipy : scipy.optimize / scipy.sparse are imported lazily.
#   --collect-submodules vpcal : Click subcommands + the compiled solver module
#                                are imported dynamically, so force-collect them.
# Note: `${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}` avoids unbound-variable error on
# macOS /bin/bash 3.2 under `set -u` when EXTRA_ARGS is empty.
"$VENV/bin/pyinstaller" \
    --onefile \
    --name vpcal \
    --distpath "$OUT" \
    --workpath "$WORK" \
    --specpath "$WORK" \
    --collect-all cv2 \
    --collect-submodules scipy \
    --collect-submodules vpcal \
    ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} \
    --paths "$SCRIPT_DIR/src" \
    "$SCRIPT_DIR/src/vpcal/cli/main.py"

echo "Built: $OUT/vpcal"
