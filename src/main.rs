mod engine;
mod host;
mod publish;
mod rpc;
mod runner;
use anyhow::{ensure, Context, Result};
use std::{
    env, fs,
    io::{self, Read, Write},
    os::unix::{
        fs::FileTypeExt,
        net::{UnixListener, UnixStream},
    },
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        Arc,
    },
    thread,
    time::Duration,
};

fn socket() -> Result<PathBuf> {
    Ok(
        PathBuf::from(env::var_os("XDG_RUNTIME_DIR").context("XDG_RUNTIME_DIR required")?)
            .join("bunshin.sock"),
    )
}
fn delegated() -> Result<PathBuf> {
    let groups = fs::read_to_string("/proc/self/cgroup")?;
    let rel = groups
        .lines()
        .find_map(|l| l.strip_prefix("0::/"))
        .context("unified cgroup v2 required")?;
    ensure!(
        !rel.is_empty()
            && Path::new(rel)
                .file_name()
                .is_some_and(|n| n == "bunshin.service"),
        "launch using the delegated bunshin.service"
    );
    let root = Path::new("/sys/fs/cgroup").join(rel);
    let control = root.join("control");
    fs::create_dir_all(&control)?;
    fs::write(control.join("cgroup.procs"), "0")?;
    fs::write(root.join("cgroup.subtree_control"), "+memory +pids +cpu")?;
    Ok(root)
}
fn gc(c: &host::Config) -> Result<()> {
    let v = engine::call(c, "gc", Default::default(), &AtomicBool::new(false))?;
    if !v["errors"].as_array().unwrap().is_empty() {
        anyhow::bail!("recovery: {v}");
    }
    Ok(())
}
fn daemon(path: &Path) -> Result<()> {
    let mut c = host::Config::load(path)?;
    ensure!(
        c.cgroup == delegated()?,
        "configured cgroup differs from service cgroup"
    );
    c.cgroup = c.cgroup.canonicalize()?;
    let _owner = host::Lock::take(&c.state.join("daemon.lock"), true, false)?;
    let addr = socket()?;
    if let Ok(m) = fs::symlink_metadata(&addr) {
        ensure!(
            m.file_type().is_socket() && UnixStream::connect(&addr).is_err(),
            "socket already in use"
        );
        fs::remove_file(&addr)?;
    }
    let sock = UnixListener::bind(addr)?;
    if let Err(e) = gc(&c) {
        eprintln!("{e:#}");
    }
    let server = Arc::new(rpc::Server::new(c));
    let s = server.clone();
    thread::spawn(move || loop {
        thread::sleep(Duration::from_secs(s.config.ttl_s.clamp(1, 30)));
        if let Err(e) = gc(&s.config) {
            eprintln!("bunshin gc: {e:#}");
        }
    });
    let clients = Arc::new(AtomicUsize::new(0));
    for incoming in sock.incoming() {
        let stream = incoming?;
        if clients.fetch_add(1, Ordering::Relaxed) >= 64 {
            clients.fetch_sub(1, Ordering::Relaxed);
            continue;
        }
        let output = stream.try_clone()?;
        let server = server.clone();
        let clients = clients.clone();
        thread::spawn(move || {
            if let Err(e) = rpc::serve(server, stream, output) {
                eprintln!("MCP: {e:#}");
            }
            clients.fetch_sub(1, Ordering::Relaxed);
        });
    }
    Ok(())
}
fn pump(mut from: impl Read, mut to: impl Write) -> io::Result<()> {
    let mut buf = [0; 16384];
    loop {
        let n = from.read(&mut buf)?;
        if n == 0 {
            return Ok(());
        }
        to.write_all(&buf[..n])?;
        to.flush()?;
    }
}
fn connect() -> Result<()> {
    let stream = UnixStream::connect(socket()?)?;
    let writer = stream.try_clone()?;
    thread::spawn(move || {
        let _ = pump(io::stdin().lock(), &writer);
        let _ = writer.shutdown(std::net::Shutdown::Write);
    });
    pump(&stream, io::stdout().lock())?;
    Ok(())
}
fn main() -> Result<()> {
    unsafe {
        libc::umask(0o077);
    }
    let mut args = env::args().skip(1);
    match args.next().as_deref(){
        Some("connect")=>connect(),
        Some("daemon")=>daemon(Path::new(&args.next().context("configuration path required")?)),
        Some("gc")=>gc(&host::Config::load(Path::new(&args.next().context("configuration path required")?))?),
        Some("with-lock")=>{
            let c=host::Config::load(Path::new(&args.next().context("configuration path required")?))?;
            let _lock=host::Lock::take(&c.state.join("project.lock"),true,true)?;
            let status=std::process::Command::new(args.next().context("command required")?).args(args).status()?;
            std::process::exit(status.code().unwrap_or(1));
        }
        Some("tools")=>{println!("{}",serde_json::to_string_pretty(&rpc::tools())?);Ok(())},
        _=>anyhow::bail!("usage: bunshin daemon CONFIG | connect | gc CONFIG | with-lock CONFIG COMMAND [ARG...] | tools")
    }
}

#[cfg(test)]
mod tests;
