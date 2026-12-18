//! Optional process confinement with argv-preserving supervision.

mod protocol;
mod snapshot;
mod supervise;

use protocol::{native_backend, ExecRequest, Mode};
use std::io::{self, Read, Write};
use std::path::Path;

fn main() {
    let mut args = std::env::args().skip(1);
    let result = match args.next().as_deref() {
        Some("probe") => Ok(probe()),
        Some("exec") => exec(),
        Some("supervise") => supervise::run_confined(&args.next().unwrap_or_default()),
        _ => Err(io::Error::other("expected probe, exec or supervise")),
    };
    std::process::exit(result.unwrap_or_else(|err| {
        eprintln!("voidcode-sandbox-helper: {err}");
        1
    }));
}

fn probe() -> i32 {
    let backend = native_backend();
    let usable = mxc_sdk::v1::available_backends()
        .iter()
        .any(|b| b.backend == backend);
    println!(
        "{}",
        serde_json::json!({
            "protocol": protocol::VERSION,
            "helper": protocol::helper_identity(),
            "native_backend": backend,
            "usable": usable,
        })
    );
    if usable {
        0
    } else {
        1
    }
}

fn read_request(mut input: impl Read) -> io::Result<ExecRequest> {
    let mut head = [0; 8];
    input.read_exact(&mut head)?;
    let len = u64::from_be_bytes(head);
    if !(1..=4 * 1024 * 1024).contains(&len) {
        return Err(io::Error::other("invalid launch frame length"));
    }
    let mut bytes = vec![0u8; len as usize];
    input.read_exact(&mut bytes)?;
    let request: ExecRequest = serde_json::from_slice(&bytes)?;
    if request.argv.is_empty() {
        return Err(io::Error::other("empty argv"));
    }
    Ok(request)
}

fn exec() -> io::Result<i32> {
    let request = read_request(io::stdin().lock())?;
    let mut dir = std::fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        dir.mode(0o700);
    }
    dir.create(&request.policy.scratch)?;
    if request.policy.mode == Mode::DangerFullAccess {
        return supervise::run(&request);
    }
    exec_confined(&request)
}

fn exec_confined(request: &ExecRequest) -> io::Result<i32> {
    use mxc_sdk::v1::{
        ContainerRequest, Containment, FilesystemPolicy, NetworkAction, NetworkEgressPolicy,
        NetworkIngressPolicy, NetworkPolicy, WaitResult,
    };
    let policy = &request.policy;
    let helper = std::env::current_exe()?;
    let helper_dir = helper
        .parent()
        .ok_or_else(|| io::Error::other("helper has no parent"))?;
    let argv_path = Path::new(&policy.scratch).join("request.json");
    std::fs::write(&argv_path, serde_json::to_vec(request)?)?;
    let mut writable = vec![policy.scratch.clone()];
    let mut readonly = vec![helper_dir.to_string_lossy().into_owned()];
    if policy.mode == Mode::ReadOnly {
        readonly.push(policy.workspace.clone());
    } else {
        writable.push(policy.workspace.clone());
        writable.extend(policy.writable_roots.iter().cloned());
    }
    // mxc takes a shell command. User arguments travel only in the typed request file.
    let command = format!(
        "{} supervise {}",
        shell_quote(&helper.to_string_lossy()),
        shell_quote(&argv_path.to_string_lossy())
    );
    let mut req = ContainerRequest::new(command);
    req.filesystem = Some(FilesystemPolicy {
        readwrite_paths: writable,
        readonly_paths: readonly,
        denied_paths: policy.protected_paths.clone(),
        clear_policy_on_exit: None,
    });
    req.network = Some(NetworkPolicy {
        egress: Some(NetworkEgressPolicy {
            default: Some(if policy.network {
                NetworkAction::Allow
            } else {
                NetworkAction::Deny
            }),
            allow: None,
            deny: None,
        }),
        ingress: Some(NetworkIngressPolicy {
            default: Some(NetworkAction::Deny),
            host_loopback: Some(NetworkAction::Deny),
        }),
        runtime_config: None,
    });
    req.containment = Containment::Process;
    req.working_directory = Some(request.cwd.clone());
    req.environment = Some(std::env::vars().collect());
    req.inherit_default_environment = Some(false);
    let mut child = mxc_sdk::v1::spawn(req, Default::default()).map_err(io::Error::other)?;
    let stdin = child
        .take_stdin()
        .ok_or_else(|| io::Error::other("missing child stdin"))?;
    forward_stdin(stdin);
    let stdout = child.take_stdout().map(|pipe| pump(pipe, io::stdout()));
    let stderr = child.take_stderr().map(|pipe| pump(pipe, io::stderr()));
    let outcome = child.wait()?;
    for thread in [stdout, stderr].into_iter().flatten() {
        thread
            .join()
            .map_err(|_| io::Error::other("output pump panicked"))??;
    }
    match outcome {
        WaitResult::Exited(code) => Ok(code),
        WaitResult::TimedOut => Err(io::Error::other("backend timed out")),
    }
}

// The launch frame and subsequent child bytes share Rust's buffered stdin.
// A service may exit while its caller still has the input pipe open.
fn forward_stdin(mut sink: impl Write + Send + 'static) {
    std::thread::spawn(move || {
        let _ = io::copy(&mut io::stdin().lock(), &mut sink);
    });
}

fn pump(
    mut source: impl Read + Send + 'static,
    mut sink: impl Write + Send + 'static,
) -> std::thread::JoinHandle<io::Result<()>> {
    std::thread::spawn(move || {
        let mut buffer = [0u8; 8192];
        loop {
            let n = source.read(&mut buffer)?;
            if n == 0 {
                return Ok(());
            }
            sink.write_all(&buffer[..n])?;
            sink.flush()?;
        }
    })
}

fn shell_quote(value: &str) -> String {
    format!("'{}'", value.replace('\'', "'\\''"))
}
