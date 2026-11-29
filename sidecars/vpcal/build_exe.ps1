# Build a single-file Windows x86_64 executable with PyInstaller.
#
# Usage: pwsh -File build_exe.ps1
# Output: target\sidecar-vendor\windows-x86_64\vpcal.exe
#
# The output platform dir must match `volo_shared::sidecar_locate::platform_dir()`
# so the Rust locator finds the vendored binary.
$ErrorActionPreference = 'Stop'

$root = Resolve-Path "$PSScriptRoot/../.."
$venv = "$PSScriptRoot/.venv"
$pyinstaller = Join-Path $venv 'Scripts/pyinstaller.exe'
$python = Join-Path $venv 'Scripts/python.exe'
$solverDir = Join-Path $venv 'Lib/site-packages/vpcal'

if (-not (Test-Path $pyinstaller)) {
    Write-Error @"
$pyinstaller not found.
Install the dev and ndi extras into the sidecar venv first, e.g.:
  python -m venv $venv; & '$venv/Scripts/pip.exe' install -e '$PSScriptRoot[dev,ndi]'
"@
}

$solverModules = @(Get-ChildItem -LiteralPath $solverDir -Filter '_vpcal_solver*.pyd' -File -ErrorAction SilentlyContinue)
if ($solverModules.Count -ne 1) {
    Write-Error "Expected exactly one compiled vpcal solver in $solverDir; found $($solverModules.Count). Reinstall the sidecar before packaging."
}
$solverModule = $solverModules[0].FullName

$extraArgs = @('--add-binary', "$solverModule;vpcal")

# Bundle optional DeckLink native extension if compiled into site-packages/vpcal.
$captureModules = @(Get-ChildItem -LiteralPath $solverDir -Filter '_vpcal_capture*.pyd' -File -ErrorAction SilentlyContinue)
if ($captureModules.Count -gt 1) {
    Write-Error "Expected at most one _vpcal_capture*.pyd in $solverDir; found $($captureModules.Count)."
} elseif ($captureModules.Count -eq 1) {
    Write-Host "Bundling native DeckLink capture extension: $($captureModules[0].FullName)"
    $extraArgs += @('--add-binary', "$($captureModules[0].FullName);vpcal")
}

# Verify cyndilib imports cleanly when installed (required for Windows NDI builds).
$ndiCheck = & $python -c "import importlib, importlib.util, sys; spec = importlib.util.find_spec('cyndilib'); print('absent' if spec is None else (importlib.import_module('cyndilib') and 'ok'))"
if ($LASTEXITCODE -ne 0) {
    Write-Error "cyndilib is installed in $venv but failed to import (exit $LASTEXITCODE)."
}
if ($ndiCheck.Trim() -eq 'ok') {
    Write-Host "Bundling cyndilib (NDI support)"
    $extraArgs += @('--collect-all', 'cyndilib')
} else {
    Write-Warning "cyndilib not installed in $venv; skipping NDI runtime collection."
}

$out = Join-Path $root 'target/sidecar-vendor/windows-x86_64'
$work = Join-Path $PSScriptRoot 'build/pyinstaller'

if (Test-Path $work) { Remove-Item -Recurse -Force $work }
$exe = Join-Path $out 'vpcal.exe'
$onedir = Join-Path $out 'vpcal'
if (Test-Path $exe) { Remove-Item -Force $exe }
if (Test-Path $onedir) { Remove-Item -Recurse -Force $onedir }
New-Item -ItemType Directory -Force -Path $out | Out-Null
New-Item -ItemType Directory -Force -Path $work | Out-Null

# cyndilib bundles Processing.NDI.Lib.x64.dll under wrapper/bin. Collecting
# the whole package keeps that runtime beside the frozen Python modules.
# Because --paths points PyInstaller at src, compiled .pyd extensions under
# site-packages are added explicitly via --add-binary above.
& $pyinstaller `
    --onefile `
    --name vpcal `
    --distpath $out `
    --workpath $work `
    --specpath $work `
    --collect-all cv2 `
    --collect-submodules scipy `
    --collect-submodules vpcal `
    @extraArgs `
    --paths "$PSScriptRoot/src" `
    "$PSScriptRoot/src/vpcal/cli/main.py"

if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if (-not (Test-Path $exe)) { Write-Error "PyInstaller succeeded but expected output is missing: $exe" }

Write-Host "Built: $exe"
