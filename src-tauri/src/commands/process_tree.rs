//! Cross-platform sidecar process-tree isolation and termination helpers.
//!
//! PyInstaller `--onefile` sidecars spawn a bootloader parent + real Python
//! child worker (and occasionally third-party child helpers such as ffmpeg or
//! Blender). Killing only the immediate child leaves the worker orphaned —
//! holding DeckLink/UVC capture devices or UDP sockets open indefinitely.
//!
//! - **Unix**: places each spawned child in its own process group
//!   (`process_group(0)`, so `pgid == child.pid`), and kills the entire group
//!   with `killpg(pgid, SIGKILL)` (positive `pgid`) when escalating past the
//!   graceful stdin-EOF window.
//! - **Windows**: assigns each spawned child to a Win32 Job Object configured
//!   with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`. Dropping the returned
//!   [`ProcessTreeGuard`] (or the Volo host process exiting/crashing) causes
//!   the Windows kernel to terminate the entire process tree automatically;
//!   `kill_process_tree` also invokes `taskkill /F /T /PID` as an explicit
//!   escalation backstop.

use tokio::process::{Child, Command};

/// Configure `cmd` so the child runs in its own isolated process group on Unix.
pub(crate) fn configure_process_group(cmd: &mut Command) {
    #[cfg(unix)]
    {
        cmd.process_group(0);
    }
    #[cfg(not(unix))]
    {
        let _ = cmd;
    }
}

/// RAII handle binding a spawned child's process tree to our lifetime on
/// Windows (via a Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`).
/// No-op on Unix, where `kill_process_tree` signals the process group.
pub(crate) struct ProcessTreeGuard {
    #[cfg(windows)]
    job_handle: Option<isize>,
}

impl ProcessTreeGuard {
    /// Terminate the Job Object (on Windows) and close its handle. Returns
    /// `true` iff an attached Windows Job Object was terminated — callers can
    /// skip the fallback `taskkill /F /T` invocation in that case.
    #[cfg(windows)]
    pub(crate) fn terminate_and_close(&mut self) -> bool {
        use std::ffi::c_void;
        use windows::Win32::Foundation::{CloseHandle, HANDLE};
        use windows::Win32::System::JobObjects::TerminateJobObject;

        if let Some(raw) = self.job_handle.take() {
            unsafe {
                let handle = HANDLE(raw as *mut c_void);
                let terminated = TerminateJobObject(handle, 1).is_ok();
                let _ = CloseHandle(handle);
                return terminated;
            }
        }
        false
    }

    #[cfg(not(windows))]
    pub(crate) fn terminate_and_close(&mut self) -> bool {
        false
    }
}

#[cfg(windows)]
impl Drop for ProcessTreeGuard {
    fn drop(&mut self) {
        use std::ffi::c_void;
        use windows::Win32::Foundation::{CloseHandle, HANDLE};

        if let Some(raw) = self.job_handle.take() {
            unsafe {
                let _ = CloseHandle(HANDLE(raw as *mut c_void));
            }
        }
    }
}

/// Attach a newly spawned `child` to a Job Object on Windows so its entire
/// descendant tree is killed automatically if the guard is dropped or if Volo
/// terminates unexpectedly. Best-effort: failure to create/assign a job object
/// (e.g. nested restricted job on legacy Windows) does not fail the spawn, and
/// `kill_process_tree` remains active as a backstop.
pub(crate) fn attach_child(child: &Child) -> ProcessTreeGuard {
    #[cfg(windows)]
    {
        use std::ffi::c_void;
        use std::mem::size_of;
        use windows::core::PCWSTR;
        use windows::Win32::Foundation::{CloseHandle, HANDLE};
        use windows::Win32::System::JobObjects::{
            AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
            SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        };

        let Some(proc_raw) = child.raw_handle() else {
            return ProcessTreeGuard { job_handle: None };
        };
        unsafe {
            let Ok(job) = CreateJobObjectW(None, PCWSTR::null()) else {
                return ProcessTreeGuard { job_handle: None };
            };
            let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let configured = SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                (&info as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast::<c_void>(),
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            )
            .is_ok();
            let assigned =
                configured && AssignProcessToJobObject(job, HANDLE(proc_raw)).is_ok();
            if assigned {
                ProcessTreeGuard {
                    job_handle: Some(job.0 as isize),
                }
            } else {
                let _ = CloseHandle(job);
                ProcessTreeGuard { job_handle: None }
            }
        }
    }
    #[cfg(not(windows))]
    {
        let _ = child;
        ProcessTreeGuard {}
    }
}

/// Force-kill the entire process tree rooted at `pid`.
///
/// On Unix, sends `SIGKILL` to the positive process group ID `pid` via
/// `killpg(pgid, SIGKILL)` (matching `configure_process_group`).
/// On Windows, runs `taskkill /F /T /PID <pid>` without flashing a console.
pub(crate) fn kill_process_tree(pid: Option<u32>) {
    let Some(pid) = pid else {
        return;
    };

    #[cfg(unix)]
    {
        extern "C" {
            fn killpg(pgrp: i32, sig: i32) -> i32;
        }
        const SIGKILL: i32 = 9;
        // `killpg` takes a POSITIVE pgid (unlike `kill(-pgid, sig)`). Guard
        // `pgid > 0` so we can never accidentally signal our own process group (0).
        if let Ok(pgid) = i32::try_from(pid) {
            if pgid > 0 {
                unsafe {
                    killpg(pgid, SIGKILL);
                }
            }
        }
    }

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let _ = std::process::Command::new("taskkill")
            .args(["/F", "/T", "/PID", &pid.to_string()])
            .creation_flags(CREATE_NO_WINDOW)
            .output();
    }
}

/// Async-friendly variant of [`kill_process_tree`]: offloads Windows'
/// synchronous `taskkill /F /T` onto a blocking pool thread so Tokio worker
/// threads are never stalled. On Unix `killpg` is a single non-blocking
/// syscall and runs inline.
pub(crate) async fn kill_process_tree_async(pid: Option<u32>) {
    if pid.is_none() {
        return;
    }
    #[cfg(windows)]
    {
        let _ = tokio::task::spawn_blocking(move || kill_process_tree(pid)).await;
    }
    #[cfg(not(windows))]
    {
        kill_process_tree(pid);
    }
}
