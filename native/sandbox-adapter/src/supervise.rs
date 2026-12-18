//! Run the exact argv and publish this process's filesystem observations.

use crate::protocol::{
    helper_identity, native_backend, network_observation, ExecRequest, Mode, ObservedEffects,
};
use crate::snapshot::Snapshot;
use std::io;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

pub fn run_confined(argv_file: &str) -> io::Result<i32> {
    let request: ExecRequest = serde_json::from_slice(&std::fs::read(argv_file)?)?;
    std::fs::remove_file(argv_file)?;
    run(&request)
}

pub fn run(request: &ExecRequest) -> io::Result<i32> {
    let policy = &request.policy;
    let scratch = Path::new(&policy.scratch);
    let unconfined = policy.mode == Mode::DangerFullAccess;
    let mut roots = Vec::new();
    if policy.mode != Mode::ReadOnly {
        roots.push(PathBuf::from(&policy.workspace));
        roots.extend(policy.writable_roots.iter().map(PathBuf::from));
    }
    let before = Snapshot::capture(&roots, scratch);
    let dying = Arc::new(AtomicBool::new(false));
    #[cfg(unix)]
    for signal in [signal_hook::consts::SIGTERM, signal_hook::consts::SIGINT] {
        signal_hook::flag::register(signal, dying.clone())?;
    }
    #[cfg(windows)]
    {
        let flag = dying.clone();
        ctrlc::set_handler(move || flag.store(true, Ordering::SeqCst)).map_err(io::Error::other)?;
    }
    let mut command = Command::new(&request.argv[0]);
    command.args(&request.argv[1..]).current_dir(&request.cwd);
    if unconfined {
        command.stdin(Stdio::piped());
    }
    let exit_code = match command.spawn() {
        Ok(mut child) => {
            if let Some(pipe) = child.stdin.take() {
                crate::forward_stdin(pipe);
            }
            loop {
                if dying.load(Ordering::SeqCst) {
                    let _ = child.kill();
                }
                if let Some(status) = child.try_wait()? {
                    break status.code().unwrap_or(1);
                }
                std::thread::sleep(std::time::Duration::from_millis(20));
            }
        }
        Err(err) => {
            eprintln!("cannot start {}: {err}", request.argv[0]);
            127
        }
    };
    let after = Snapshot::capture(&roots, scratch);
    let (changes, truncated) = Snapshot::diff(before, after);
    let mut detail = network_observation(policy.network);
    if unconfined {
        detail.detail.push_str(" (best-effort observation)");
    }
    let effects = ObservedEffects {
        changes,
        denials: vec![],
        network: Some(detail),
        backend: if unconfined {
            "unconfined"
        } else {
            native_backend()
        }
        .into(),
        helper: helper_identity(),
        truncated,
    };
    let pending = scratch.join("effects.tmp");
    serde_json::to_writer(std::fs::File::create_new(&pending)?, &effects)?;
    std::fs::rename(pending, scratch.join("effects.json"))?;
    Ok(exit_code)
}
