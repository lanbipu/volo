//! Spawn bridge for the argv-based Python sidecars `vpcal` and `tracksim`
//! (review #15).
//!
//! Unlike `mesh-vba` (a long-lived stdin-JSON / stdout-NDJSON channel driven by
//! the `mesh-adapter-visual-ba` crate), vpcal and tracksim are **plain argv CLIs**
//! (`vpcal <subcommand> …`, `tracksim <subcommand> …`) that print a JSON
//! envelope to stdout under `--output json`. So the bridge here is a simple
//! "locate the binary, run it with argv, capture stdout/stderr/exit-code"
//! command — not an NDJSON event stream. Streaming progress to the frontend is
//! deferred until the feature UIs are designed; the backend通路 just needs to be
//! reachable, which this provides.
//!
//! Binary resolution is delegated to `volo_shared::sidecar_locate::locate`
//! (shared across `mesh-adapter-visual-ba` and `src-tauri`):
//!   - env override `VOLO_<SIDECAR>_SIDECAR_PATH` (e.g. `VOLO_VPCAL_SIDECAR_PATH`)
//!   - release builds: `current_exe()`-relative packaged `sidecar-vendor/<platform>/`
//!     first (including macOS `.app/Contents/Resources/` and Linux `/usr/lib/<pkg>/`),
//!     never escaping to compile-time `CARGO_MANIFEST_DIR`
//!   - dev/debug builds: workspace editable venv `sidecars/<name>/.venv/{bin,Scripts}/<cli>`,
//!     then workspace `target/sidecar-vendor/<platform>/`, then `current_exe()`-relative

use std::ffi::OsStr;
use std::path::PathBuf;
use std::process::Command;

use serde::Serialize;
use volo_shared::error::{VoloError, VoloResult};
use volo_shared::sidecar_locate::{locate as locate_shared, SidecarSpec};

/// The two argv-based sidecars this bridge can spawn. Kept as an explicit enum
/// (not a free-form string) so the frontend can't ask us to exec an arbitrary
/// binary name off disk.
#[derive(Debug, Clone, Copy)]
enum Sidecar {
    Vpcal,
    Tracksim,
}

impl Sidecar {
    fn parse(name: &str) -> VoloResult<Self> {
        match name {
            "vpcal" => Ok(Sidecar::Vpcal),
            "tracksim" => Ok(Sidecar::Tracksim),
            other => Err(VoloError::InvalidInput(format!(
                "unknown sidecar '{other}' (expected 'vpcal' or 'tracksim')"
            ))),
        }
    }

    fn spec(self) -> SidecarSpec {
        match self {
            Sidecar::Vpcal => SidecarSpec {
                env_override: "VOLO_VPCAL_SIDECAR_PATH",
                package_dir: "vpcal",
                binary_name: "vpcal",
                allow_path_env: None,
            },
            Sidecar::Tracksim => SidecarSpec {
                env_override: "VOLO_TRACKSIM_SIDECAR_PATH",
                package_dir: "tracksim",
                binary_name: "tracksim",
                allow_path_env: None,
            },
        }
    }
}

fn locate(sidecar: Sidecar) -> VoloResult<PathBuf> {
    let spec = sidecar.spec();
    locate_shared(&spec, env!("CARGO_MANIFEST_DIR")).map_err(|tried| {
        VoloError::NotFound(format!(
            "sidecar '{}' not found; tried: {}",
            spec.binary_name,
            tried.join(", ")
        ))
    })
}

/// Resolve a sidecar binary path by its CLI name (`"vpcal"` / `"tracksim"`).
/// Shared with `sidecar_stream` so the long-running streaming bridge uses the
/// exact same binary-resolution precedence as the one-shot `spawn_sidecar`.
pub(crate) fn locate_by_name(name: &str) -> VoloResult<PathBuf> {
    locate(Sidecar::parse(name)?)
}

/// Build a sidecar process command with the environment and Windows process
/// flags required by every argv-based vpcal/tracksim invocation.
pub(crate) fn sidecar_command(exe: impl AsRef<OsStr>) -> Command {
    let mut command = Command::new(exe);
    command.env("PYTHONUTF8", "1");
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;

        // Tauri is a GUI process, so inheriting the console subsystem from a
        // Python console-script executable would flash a terminal window.
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    command
}

/// Result of running a sidecar once: its exit code plus captured streams.
#[derive(Serialize)]
pub struct SidecarOutput {
    pub exit_code: i32,
    pub stdout: String,
    pub stderr: String,
}

/// Run an argv-based sidecar (`vpcal` / `tracksim`) once and return its
/// exit-code + captured stdout/stderr. The frontend passes the sidecar name and
/// the argv after it (e.g. `["manifest", "--output", "json"]`). This is the
/// minimal backend通路 so the Tauri host can reach both sidecars; richer
/// streaming/UX is added once the feature designs land.
#[tauri::command]
pub async fn spawn_sidecar(
    app: tauri::AppHandle,
    name: String,
    args: Vec<String>,
) -> VoloResult<SidecarOutput> {
    let sidecar = Sidecar::parse(&name)?;
    let exe = locate(sidecar)?;

    tokio::task::spawn_blocking(move || {
        let output = sidecar_command(&exe)
            .args(&args)
            .output()
            .map_err(|e| VoloError::Io(format!("failed to spawn {}: {e}", exe.display())))?;

        let stdout = String::from_utf8_lossy(&output.stdout).into_owned();
        // Rust observed this subprocess output: register any image artifacts the
        // JSON envelope reports (same allowlist discipline as the streaming
        // bridge), so read_image_as_data_url can serve them later.
        if let Ok(envelope) = serde_json::from_str::<serde_json::Value>(&stdout) {
            crate::commands::sidecar_stream::register_approved_images(&app, &envelope);
        }

        Ok(SidecarOutput {
            // 128 stands in for "killed by signal, no code" — keeps the field a
            // plain i32 for the frontend rather than an Option.
            exit_code: output.status.code().unwrap_or(128),
            stdout,
            stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
        })
    })
    .await
    .map_err(|e| VoloError::Other(format!("spawn_sidecar task join: {e}")))?
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_rejects_unknown_sidecar() {
        assert!(matches!(
            Sidecar::parse("bogus"),
            Err(VoloError::InvalidInput(_))
        ));
        assert!(Sidecar::parse("vpcal").is_ok());
        assert!(Sidecar::parse("tracksim").is_ok());
    }

    #[test]
    fn sidecar_command_forces_python_utf8() {
        let command = sidecar_command("vpcal");
        assert!(command
            .get_envs()
            .any(|(key, value)| key == "PYTHONUTF8" && value == Some(OsStr::new("1"))));
    }

    #[test]
    fn env_override_resolves_when_pointed_at_a_real_file() {
        // Point the override at a known-existing file (this source file) and
        // confirm `locate` honors it. Proves the precedence-1 path without
        // depending on any installed venv.
        let here = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("src/commands/sidecars.rs");
        std::env::set_var("VOLO_VPCAL_SIDECAR_PATH", &here);
        let got = locate(Sidecar::Vpcal).unwrap();
        std::env::remove_var("VOLO_VPCAL_SIDECAR_PATH");
        assert_eq!(got, here);
    }
}
