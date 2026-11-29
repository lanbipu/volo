#!/usr/bin/env bash
# Build a single-file macOS/Linux executable for the `tracksim` sidecar with PyInstaller.
#
# Usage: ./build_exe.sh
# Output: <workspace-root>/target/sidecar-vendor/<platform>/tracksim
#
# Output dir MUST be the WORKSPACE-ROOT `target/sidecar-vendor/<platform>/` —
# the same layout `volo_shared::sidecar_locate` searches. SCRIPT_DIR is
# `sidecars/tracksim`, so the workspace root is TWO levels up.
#
# Uses the sidecar's own .venv (which must carry the `dev` extra, incl.
# pyinstaller>=6.0). Pre-warms and verifies pysdl3's bundled SDL3 native
# libraries BEFORE running PyInstaller so `--collect-all sdl3` never silently
# packages an empty SDL3 directory. Re-runnable: stale outputs are wiped first.
set -euo pipefail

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

# Ensure pysdl3's native SDL3 binaries live inside the venv's sdl3/bin dir so
# PyInstaller's `--collect-all sdl3` actually bundles them (an un-warmed venv
# or external SDL_BINARY_PATH would silently omit SDL3 native libs).
env -u SDL_BINARY_PATH SDL_CHECK_VERSION=0 "$VENV/bin/python" - <<'PY'
import pathlib, sys, sdl3
bin_dir = pathlib.Path(sdl3.__file__).resolve().parent / "bin"
meta = bin_dir / "metadata.json"
lib = sdl3.SDL_GET_BINARY("SDL3")
if not meta.is_file() or lib is None:
    sys.stderr.write(
        f"error: pysdl3 native SDL3 runtime missing in {bin_dir} "
        f"(metadata={meta.is_file()}, SDL3={lib!r}). Check network/SDL_GITHUB_TOKEN.\n"
    )
    sys.exit(1)
print(f"Verified bundled SDL3 runtime: {bin_dir}")
PY

OUT="$ROOT/target/sidecar-vendor/$PLATFORM"
WORK="$SCRIPT_DIR/build/pyinstaller"

rm -rf "$WORK" "$OUT/tracksim"
mkdir -p "$OUT" "$WORK"

# Collection notes:
#   --collect-all sdl3         : pysdl3 bundles the SDL3 native lib + ctypes
#                                bindings the static graph misses.
#   --collect-submodules tracksim : argparse subcommands + protocol/controller
#                                modules are imported dynamically.
#   --add-data blender_extract.py : blender_fbx.py passes this script path to
#                                external Blender (`Path(__file__).with_name(...)`),
#                                so it must exist as a plain .py file in _MEIPASS.
"$VENV/bin/pyinstaller" \
    --onefile \
    --name tracksim \
    --distpath "$OUT" \
    --workpath "$WORK" \
    --specpath "$WORK" \
    --collect-all sdl3 \
    --collect-submodules tracksim \
    --add-data "$SCRIPT_DIR/src/tracksim/infra/blender_extract.py:tracksim/infra" \
    --paths "$SCRIPT_DIR/src" \
    "$SCRIPT_DIR/src/tracksim/__main__.py"

echo "Built: $OUT/tracksim"
