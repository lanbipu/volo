//! Unified sidecar executable locator shared by `mesh-adapter-visual-ba`
//! (`lmt-vba-sidecar`) and `src-tauri` (`vpcal` / `tracksim`).
//!
//! Search precedence (deterministic, zero silent PATH injection):
//!   1. Explicit env override (`spec.env_override`, e.g. `LMT_VBA_SIDECAR_PATH`,
//!      `VOLO_VPCAL_SIDECAR_PATH`, `VOLO_TRACKSIM_SIDECAR_PATH`).
//!   2. In **release builds** (`cfg!(not(debug_assertions))`), packaged
//!      `current_exe()`-relative paths are checked BEFORE any workspace lookup
//!      so an installed `.app` / `.exe` / `.deb` bundle on a developer machine
//!      is never silently hijacked by a compile-time `CARGO_MANIFEST_DIR` `.venv`.
//!      In **debug/dev builds**, workspace-relative dev lookup runs first:
//!        a. Editable `.venv/{bin,Scripts}/<binary>` under any ancestor
//!           `<dir>/sidecars/<package_dir>/` (even in sibling git worktrees
//!           sharing an external `CARGO_TARGET_DIR` where `<worktree>/target`
//!           does not exist).
//!        b. Vendored PyInstaller bundle under `<target>/sidecar-vendor/<platform>/`
//!           (checks `<binary_name>/<binary>` for `--onedir` first, then
//!           `<binary>` for `--onefile`).
//!   3. Packaged runtime (`current_exe()`-relative):
//!        - `<exe_dir>/sidecar-vendor/<platform>/` (Windows / generic bundles)
//!        - `<exe_dir>/../Resources/sidecar-vendor/<platform>/` (macOS `.app` bundle)
//!        - On Linux: `<exe_dir>/../lib/<pkg>/sidecar-vendor/<platform>/`,
//!          `$APPDIR/usr/lib/<pkg>/sidecar-vendor/<platform>/`, and
//!          `/usr/lib/<pkg>/sidecar-vendor/<platform>/` (Tauri `.deb`/`.rpm`/AppImage).
//!      Both `--onedir` (`<binary_name>/<binary>`) and `--onefile` (`<binary>`)
//!      layouts are probed so migrating packaging modes stays backward-compatible.
//!   4. Opt-in `PATH` lookup ONLY if `spec.allow_path_env` is set to `"1"`.

use std::collections::HashSet;
use std::env;
use std::path::{Path, PathBuf};

/// Static descriptor for a Python/PyInstaller sidecar executable.
#[derive(Debug, Clone, Copy)]
pub struct SidecarSpec {
    /// Environment variable that overrides resolution (e.g. `VOLO_VPCAL_SIDECAR_PATH`).
    pub env_override: &'static str,
    /// Directory name under `<workspace>/sidecars/` (e.g. `"mesh-vba"`, `"vpcal"`).
    pub package_dir: &'static str,
    /// Executable stem without `.exe` (e.g. `"lmt-vba-sidecar"`, `"vpcal"`).
    pub binary_name: &'static str,
    /// Optional env var that, when set to `"1"`, enables a `PATH` fallback.
    pub allow_path_env: Option<&'static str>,
}

/// Platform directory under `sidecar-vendor/`, shared across all three
/// sidecars' build scripts and Rust locators.
pub fn platform_dir() -> &'static str {
    #[cfg(all(target_os = "windows", target_arch = "x86_64"))]
    {
        "windows-x86_64"
    }
    #[cfg(all(target_os = "windows", target_arch = "aarch64"))]
    {
        "windows-aarch64"
    }
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    {
        "darwin-arm64"
    }
    #[cfg(all(target_os = "macos", target_arch = "x86_64"))]
    {
        "darwin-x86_64"
    }
    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    {
        "linux-x86_64"
    }
    #[cfg(all(target_os = "linux", target_arch = "aarch64"))]
    {
        "linux-aarch64"
    }
    #[cfg(not(any(
        all(target_os = "windows", target_arch = "x86_64"),
        all(target_os = "windows", target_arch = "aarch64"),
        all(target_os = "macos", target_arch = "aarch64"),
        all(target_os = "macos", target_arch = "x86_64"),
        all(target_os = "linux", target_arch = "x86_64"),
        all(target_os = "linux", target_arch = "aarch64"),
    )))]
    {
        compile_error!("unsupported target OS/arch for sidecar_locate::platform_dir")
    }
}

pub fn binary_filename(stem: &str) -> String {
    if cfg!(windows) {
        format!("{stem}.exe")
    } else {
        stem.to_string()
    }
}

/// All ancestor directories of `manifest_dir` (nearest first) that look like a
/// workspace root containing either `sidecars/` or `target/`.
fn workspace_roots_from_manifest(manifest_dir: &str) -> Vec<PathBuf> {
    let mut dir = PathBuf::from(manifest_dir);
    let mut out = Vec::new();
    while dir.pop() {
        if dir.join("sidecars").is_dir() || dir.join("target").is_dir() {
            out.push(dir.clone());
        }
    }
    out
}

/// All ancestor `target/` directories walking up from `current_exe()`.
pub fn workspace_targets_from_current_exe() -> Vec<PathBuf> {
    let Some(exe) = env::current_exe().ok() else {
        return Vec::new();
    };
    exe.ancestors()
        .filter(|path| path.file_name().is_some_and(|name| name == "target"))
        .map(PathBuf::from)
        .collect()
}

fn workspace_roots(manifest_dir: &str, include_compile_time: bool) -> Vec<PathBuf> {
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    if include_compile_time {
        for root in workspace_roots_from_manifest(manifest_dir) {
            if seen.insert(root.clone()) {
                out.push(root);
            }
        }
    }
    for target in workspace_targets_from_current_exe() {
        if let Some(root) = target.parent() {
            let root = root.to_path_buf();
            if seen.insert(root.clone()) {
                out.push(root);
            }
        }
    }
    out
}

/// Probe `<vendor_root>/<platform>/` for both `--onedir` (`<name>/<bin>`) and
/// `--onefile` (`<bin>`) layouts.
fn probe_vendor_dir(
    vendor_root: &Path,
    platform: &str,
    binary_name: &str,
    tried: &mut Vec<String>,
) -> Option<PathBuf> {
    let bin = binary_filename(binary_name);
    let platform_root = vendor_root.join(platform);
    // Prefer `--onedir` layout (`<platform>/<name>/<name[.exe]>`) if present,
    // then fall back to `--onefile` (`<platform>/<name[.exe]>`).
    for candidate in [
        platform_root.join(binary_name).join(&bin),
        platform_root.join(&bin),
    ] {
        if candidate.is_file() {
            return Some(candidate);
        }
        tried.push(candidate.to_string_lossy().into_owned());
    }
    None
}

/// Probe packaged locations relative to `exe_path`:
/// - `<exe_dir>/sidecar-vendor` (Windows / generic bundles)
/// - `<exe_dir>/../Resources/sidecar-vendor` (macOS `.app` bundle)
/// - Linux Tauri `.deb`/`.rpm`/AppImage resource dirs (`/usr/lib/<pkg>/sidecar-vendor`).
fn probe_packaged_relative_to_exe(
    exe_path: &Path,
    platform: &str,
    binary_name: &str,
    tried: &mut Vec<String>,
) -> Option<PathBuf> {
    let exe_dir = exe_path.parent()?;
    let mut roots = vec![exe_dir.join("sidecar-vendor")];
    if let Some(contents_dir) = exe_dir.parent() {
        roots.push(contents_dir.join("Resources").join("sidecar-vendor"));
        #[cfg(target_os = "linux")]
        {
            if let Some(stem) = exe_path.file_stem().and_then(|s| s.to_str()) {
                roots.push(contents_dir.join("lib").join(stem).join("sidecar-vendor"));
                if let Ok(appdir) = env::var("APPDIR") {
                    roots.push(
                        PathBuf::from(appdir)
                            .join("usr/lib")
                            .join(stem)
                            .join("sidecar-vendor"),
                    );
                }
                roots.push(PathBuf::from("/usr/lib").join(stem).join("sidecar-vendor"));
            }
        }
    }
    for vendor_root in roots {
        if let Some(found) = probe_vendor_dir(&vendor_root, platform, binary_name, tried) {
            return Some(found);
        }
    }
    None
}

fn probe_workspace(
    spec: &SidecarSpec,
    manifest_dir: &str,
    include_compile_time: bool,
    platform: &str,
    bin: &str,
    tried: &mut Vec<String>,
) -> Option<PathBuf> {
    let venv_bin = if cfg!(windows) { "Scripts" } else { "bin" };
    for workspace in workspace_roots(manifest_dir, include_compile_time) {
        let venv = workspace
            .join("sidecars")
            .join(spec.package_dir)
            .join(".venv")
            .join(venv_bin)
            .join(bin);
        if venv.is_file() {
            return Some(venv);
        }
        tried.push(venv.to_string_lossy().into_owned());

        let target = workspace.join("target");
        if target.is_dir() {
            if let Some(found) = probe_vendor_dir(
                &target.join("sidecar-vendor"),
                platform,
                spec.binary_name,
                tried,
            ) {
                return Some(found);
            }
        }
    }
    None
}

fn search_path(filename: &str) -> Option<PathBuf> {
    let path = env::var_os("PATH")?;
    for dir in env::split_paths(&path) {
        let candidate = dir.join(filename);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

/// Locate a sidecar executable according to [`SidecarSpec`]. On failure,
/// returns the ordered list of attempted locations for actionable error
/// diagnostics.
pub fn locate(spec: &SidecarSpec, manifest_dir: &str) -> Result<PathBuf, Vec<String>> {
    let mut tried: Vec<String> = Vec::new();
    let bin = binary_filename(spec.binary_name);
    let platform = platform_dir();

    // 1. Explicit env override.
    if let Ok(p) = env::var(spec.env_override) {
        let path = PathBuf::from(&p);
        if path.is_file() {
            return Ok(path);
        }
        tried.push(format!("env {}={p}", spec.env_override));
    }

    // 2 & 3. Precedence depends on build profile:
    // - Release builds probe packaged `current_exe()` locations FIRST so an
    //   installed `.app`/`.exe` on a dev machine is never silently hijacked by
    //   compile-time `CARGO_MANIFEST_DIR` `.venv`s, and only fall back to
    //   runtime `current_exe()` workspace targets (never compile-time paths).
    // - Debug/dev builds probe workspace `.venv` + `target/sidecar-vendor`
    //   first so editable source changes take effect immediately.
    if cfg!(not(debug_assertions)) {
        if let Ok(exe) = env::current_exe() {
            if let Some(found) =
                probe_packaged_relative_to_exe(&exe, platform, spec.binary_name, &mut tried)
            {
                return Ok(found);
            }
        }
        if let Some(found) = probe_workspace(spec, manifest_dir, false, platform, &bin, &mut tried)
        {
            return Ok(found);
        }
    } else {
        if let Some(found) = probe_workspace(spec, manifest_dir, true, platform, &bin, &mut tried) {
            return Ok(found);
        }
        if let Ok(exe) = env::current_exe() {
            if let Some(found) =
                probe_packaged_relative_to_exe(&exe, platform, spec.binary_name, &mut tried)
            {
                return Ok(found);
            }
        }
    }

    // 4. Optional PATH fallback (disabled unless explicitly opted in).
    if let Some(allow_var) = spec.allow_path_env {
        if env::var(allow_var).map(|v| v == "1").unwrap_or(false) {
            if let Some(found) = search_path(&bin) {
                return Ok(found);
            }
            tried.push(format!("PATH:{} ({allow_var}=1, not found)", spec.binary_name));
        } else {
            tried.push(format!(
                "PATH lookup disabled (set {allow_var}=1 to enable)"
            ));
        }
    }

    Err(tried)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use tempfile::tempdir;

    #[test]
    fn runtime_target_walk_finds_cargo_target_ancestor() {
        let targets = workspace_targets_from_current_exe();
        assert!(
            targets
                .iter()
                .any(|path| path.file_name().is_some_and(|name| name == "target")),
            "test executable should run below a Cargo target directory: {targets:?}"
        );
    }

    #[test]
    fn packaged_lookup_finds_macos_resources_and_supports_onefile_and_onedir() {
        let tmp = tempdir().unwrap();
        let contents = tmp.path().join("Volo.app").join("Contents");
        let exe_path = contents.join("MacOS").join("volo");
        let res_platform = contents
            .join("Resources")
            .join("sidecar-vendor")
            .join(platform_dir());
        fs::create_dir_all(exe_path.parent().unwrap()).unwrap();
        fs::create_dir_all(&res_platform).unwrap();

        let onefile_bin = res_platform.join(binary_filename("lmt-vba-sidecar"));
        fs::write(&onefile_bin, b"stub").unwrap();
        let mut tried = Vec::new();
        let found =
            probe_packaged_relative_to_exe(&exe_path, platform_dir(), "lmt-vba-sidecar", &mut tried);
        assert_eq!(found, Some(onefile_bin.clone()));

        // When an --onedir directory layout exists, it resolves cleanly too.
        let onedir_bin = res_platform
            .join("lmt-vba-sidecar")
            .join(binary_filename("lmt-vba-sidecar"));
        fs::remove_file(&onefile_bin).unwrap();
        fs::create_dir_all(onedir_bin.parent().unwrap()).unwrap();
        fs::write(&onedir_bin, b"stub-onedir").unwrap();

        let mut tried2 = Vec::new();
        let found2 = probe_packaged_relative_to_exe(
            &exe_path,
            platform_dir(),
            "lmt-vba-sidecar",
            &mut tried2,
        );
        assert_eq!(found2, Some(onedir_bin));
    }

    #[test]
    fn sibling_worktree_without_target_dir_still_resolves_its_own_venv() {
        let tmp = tempdir().unwrap();
        let worktree = tmp.path().join("wt-feature");
        let crate_dir = worktree.join("crates").join("mesh-adapter-visual-ba");
        let venv_bin_dir = worktree
            .join("sidecars")
            .join("mesh-vba")
            .join(".venv")
            .join(if cfg!(windows) { "Scripts" } else { "bin" });
        fs::create_dir_all(&crate_dir).unwrap();
        fs::create_dir_all(&venv_bin_dir).unwrap();
        let expected = venv_bin_dir.join(binary_filename("lmt-vba-sidecar"));
        fs::write(&expected, b"stub").unwrap();

        let spec = SidecarSpec {
            env_override: "LMT_VBA_SIDECAR_PATH",
            package_dir: "mesh-vba",
            binary_name: "lmt-vba-sidecar",
            allow_path_env: None,
        };
        let mut tried = Vec::new();
        let found = probe_workspace(
            &spec,
            crate_dir.to_str().unwrap(),
            true,
            platform_dir(),
            &binary_filename("lmt-vba-sidecar"),
            &mut tried,
        );
        assert_eq!(found, Some(expected));
    }
}
