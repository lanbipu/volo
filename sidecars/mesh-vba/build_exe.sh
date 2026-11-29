#!/usr/bin/env bash
# Build a single-file macOS/Linux executable with PyInstaller.
#
# Usage: ./build_exe.sh
# Output: <workspace-root>/target/sidecar-vendor/<platform>/lmt-vba-sidecar
#
# The output dir MUST be the WORKSPACE-ROOT `target/sidecar-vendor/<platform>/`,
# matching `volo_shared::sidecar_locate`. SCRIPT_DIR is `sidecars/mesh-vba`, so
# the workspace root is TWO levels up.
#
# Uses the sidecar's own .venv (which carries the `dev` extra, including
# pyinstaller>=6.0). Re-runnable: stale build/spec dirs are wiped first.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Workspace root = two levels up from sidecars/mesh-vba.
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
# Keep PyInstaller's intermediate build + spec out of the source tree.
WORK="$SCRIPT_DIR/build"

# Re-runnable: clean stale outputs (including any prior --onedir dir) so a
# rebuild never picks up old graph state or shadows the new --onefile binary.
rm -rf "$WORK" "$OUT/lmt-vba-sidecar"
mkdir -p "$OUT" "$WORK"

# Hidden imports / data collection notes:
#   --collect-all cv2          : opencv-contrib ships native .so + cv2.aruco
#                                submodules PyInstaller's graph misses.
#   --collect-submodules scipy : scipy.optimize / scipy.sparse (+ their
#                                C-extension validation helpers) are imported
#                                lazily and must be force-collected.
#   --collect-submodules lmt_vba_sidecar : our own subcommand modules are
#                                imported via importlib at runtime, so the
#                                static graph never sees them.
"$VENV/bin/pyinstaller" \
    --onefile \
    --name lmt-vba-sidecar \
    --distpath "$OUT" \
    --workpath "$WORK" \
    --specpath "$WORK" \
    --collect-all cv2 \
    --collect-submodules scipy \
    --collect-submodules lmt_vba_sidecar \
    --paths "$SCRIPT_DIR/src" \
    "$SCRIPT_DIR/src/lmt_vba_sidecar/__main__.py"

echo "Built: $OUT/lmt-vba-sidecar"
