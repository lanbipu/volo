# Build a single-file Windows x86_64 executable for the `tracksim` sidecar with PyInstaller.
#
# Usage: pwsh -File build_exe.ps1
# Output: target\sidecar-vendor\windows-x86_64\tracksim.exe
#
# The output platform dir must match `volo_shared::sidecar_locate::platform_dir()`
# so the Rust locator finds the vendored binary.
$ErrorActionPreference = 'Stop'

# Workspace root = two levels up from sidecars/tracksim.
$root = Resolve-Path "$PSScriptRoot/../.."
$venv = "$PSScriptRoot/.venv"
$pyinstaller = Join-Path $venv 'Scripts/pyinstaller.exe'
$python = Join-Path $venv 'Scripts/python.exe'

if (-not (Test-Path $pyinstaller)) {
    Write-Error @"
$pyinstaller not found.
Install the dev extra into the sidecar venv first, e.g.:
  python -m venv $venv; & '$venv/Scripts/pip.exe' install -e '$PSScriptRoot[dev]'
"@
}

$blenderExtract = Join-Path $PSScriptRoot 'src/tracksim/infra/blender_extract.py'
if (-not (Test-Path $blenderExtract)) {
    Write-Error "Missing required data script: $blenderExtract"
}

# Pre-warm and verify pysdl3's native SDL3 DLLs inside the venv's sdl3/bin
# directory BEFORE PyInstaller runs so `--collect-all sdl3` never silently
# packages an empty directory.
$prevSdlPath = $env:SDL_BINARY_PATH
Remove-Item Env:SDL_BINARY_PATH -ErrorAction SilentlyContinue
$env:SDL_CHECK_VERSION = '0'
try {
    & $python -c "import pathlib, sys, sdl3; d = pathlib.Path(sdl3.__file__).resolve().parent / 'bin'; meta = d / 'metadata.json'; lib = sdl3.SDL_GET_BINARY('SDL3'); sys.exit(0 if (meta.is_file() and lib is not None) else f'SDL3 native runtime missing in {d}')"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    if ($null -ne $prevSdlPath) { $env:SDL_BINARY_PATH = $prevSdlPath }
}

$out = Join-Path $root 'target/sidecar-vendor/windows-x86_64'
$work = Join-Path $PSScriptRoot 'build/pyinstaller'

if (Test-Path $work) { Remove-Item -Recurse -Force $work }
$exe = Join-Path $out 'tracksim.exe'
$onedir = Join-Path $out 'tracksim'
if (Test-Path $exe) { Remove-Item -Force $exe }
if (Test-Path $onedir) { Remove-Item -Recurse -Force $onedir }
New-Item -ItemType Directory -Force -Path $out | Out-Null
New-Item -ItemType Directory -Force -Path $work | Out-Null

# Collection notes (mirror build_exe.sh):
#   --collect-all sdl3            : pysdl3 bundles SDL3 native DLLs + ctypes bindings.
#   --collect-submodules tracksim : subcommands + emitters/sources load dynamically.
#   --add-data blender_extract.py : blender_fbx.py passes this file path directly to
#                                   Blender (`Path(__file__).with_name(...)`).
& $pyinstaller `
    --onefile `
    --name tracksim `
    --distpath $out `
    --workpath $work `
    --specpath $work `
    --collect-all sdl3 `
    --collect-submodules tracksim `
    --add-data "$blenderExtract;tracksim/infra" `
    --paths "$PSScriptRoot/src" `
    "$PSScriptRoot/src/tracksim/__main__.py"

if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if (-not (Test-Path $exe)) { Write-Error "PyInstaller succeeded but expected output is missing: $exe" }

Write-Host "Built: $exe"
