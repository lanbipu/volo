//! Locate the `lmt-vba-sidecar` binary on disk via the shared workspace
//! locator ([`volo_shared::sidecar_locate`]).
//!
//! Search order:
//!   1. env var `LMT_VBA_SIDECAR_PATH` (always honored — dev / Tauri vendor)
//!   2. workspace-relative editable venv (`sidecars/mesh-vba/.venv/...`) and
//!      `target/sidecar-vendor/<platform>/` (`--onedir` or `--onefile`)
//!   3. `current_exe()`-relative `sidecar-vendor/<platform>/` AND macOS bundle
//!      `../Resources/sidecar-vendor/<platform>/`
//!   4. `PATH` lookup ONLY if `LMT_VBA_ALLOW_PATH=1` is set explicitly.

use std::path::PathBuf;

use volo_shared::sidecar_locate::{locate, SidecarSpec};

use crate::error::{VbaError, VbaResult};

const MESH_VBA_SPEC: SidecarSpec = SidecarSpec {
    env_override: "LMT_VBA_SIDECAR_PATH",
    package_dir: "mesh-vba",
    binary_name: "lmt-vba-sidecar",
    allow_path_env: Some("LMT_VBA_ALLOW_PATH"),
};

pub fn locate_sidecar() -> VbaResult<PathBuf> {
    locate(&MESH_VBA_SPEC, env!("CARGO_MANIFEST_DIR"))
        .map_err(|tried| VbaError::SidecarNotFound { tried })
}

#[cfg(test)]
mod tests {
    use volo_shared::sidecar_locate::workspace_targets_from_current_exe;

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
}
