use crate::host::{self, Config, Lock};
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use std::{
    fs::{self, File},
    io::{Read, Write},
    os::unix::{
        io::AsRawFd,
        process::{CommandExt, ExitStatusExt},
    },
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::atomic::{AtomicBool, Ordering},
    thread,
    time::{Duration, Instant},
};

pub fn reap_group(path: &Path) -> Result<()> {
    fs::write(path.join("cgroup.kill"), "1")?;
    for _ in 0..100 {
        match fs::remove_dir(path) {
            Ok(()) => return Ok(()),
            Err(e) if e.raw_os_error() == Some(libc::EBUSY) => {
                thread::sleep(Duration::from_millis(10))
            }
            Err(e) => return Err(e.into()),
        }
    }
    anyhow::bail!("cgroup still populated: {}", path.display())
}
struct Group(PathBuf);
impl Drop for Group {
    fn drop(&mut self) {
        if self.0.exists() {
            let _ = reap_group(&self.0);
        }
    }
}

fn filter() -> Result<File> {
    // Classic BPF, installed by bubblewrap immediately before the workload exec.
    let arch = if cfg!(target_arch = "aarch64") {
        0xc00000b7
    } else {
        0xc000003e
    };
    const KILL: u32 = 0x80000000;
    const DENY: u32 = 0x00050000 | libc::EPERM as u32;
    let mut code: Vec<(u16, u8, u8, u32)> = vec![
        (0x20, 0, 0, 4),
        (0x15, 1, 0, arch),
        (0x06, 0, 0, KILL),
        (0x20, 0, 0, 0),
        (0x35, 0, 1, 0x40000000),
        (0x06, 0, 0, DENY),
    ];
    for nr in [
        libc::SYS_bpf,
        libc::SYS_ptrace,
        libc::SYS_perf_event_open,
        libc::SYS_add_key,
        libc::SYS_request_key,
        libc::SYS_keyctl,
        libc::SYS_io_uring_setup,
        libc::SYS_userfaultfd,
        libc::SYS_mount,
        libc::SYS_umount2,
        libc::SYS_open_by_handle_at,
        libc::SYS_setns,
        libc::SYS_unshare,
        libc::SYS_fsopen,
        libc::SYS_fsmount,
        libc::SYS_move_mount,
        libc::SYS_open_tree,
        libc::SYS_mount_setattr,
    ] {
        code.extend([(0x15, 0, 1, nr as u32), (0x06, 0, 0, DENY)]);
    }
    code.extend([
        (0x15, 0, 4, libc::SYS_ioctl as u32),
        (0x20, 0, 0, 24),
        (0x54, 0, 0, 0xff00),
        (0x15, 0, 1, 0x9400),
        (0x06, 0, 0, DENY),
        (0x06, 0, 0, 0x7fff0000),
    ]);
    let fd = unsafe {
        libc::syscall(
            libc::SYS_memfd_create,
            c"bunshin-filter".as_ptr(),
            libc::MFD_CLOEXEC,
        )
    };
    ensure!(fd >= 0, "memfd_create: {}", std::io::Error::last_os_error());
    use std::io::Seek;
    use std::os::fd::FromRawFd;
    let mut f = unsafe { File::from_raw_fd(fd as i32) };
    for (op, jt, jf, k) in code {
        f.write_all(&op.to_ne_bytes())?;
        f.write_all(&[jt, jf])?;
        f.write_all(&k.to_ne_bytes())?;
    }
    f.rewind()?;
    Ok(f)
}
fn capture(mut pipe: impl Read) -> (String, bool) {
    let mut out = Vec::new();
    let mut b = [0; 8192];
    let mut truncated = false;
    loop {
        match pipe.read(&mut b) {
            Ok(0) => break,
            Ok(n) => {
                let keep = n.min(32768 - out.len());
                out.extend_from_slice(&b[..keep]);
                truncated |= n > keep;
            }
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => break,
        }
    }
    (String::from_utf8_lossy(&out).into_owned(), truncated)
}
fn field(text: &str, key: &str) -> Option<u64> {
    text.lines().find_map(|s| {
        let (k, v) = s.split_once(' ')?;
        if k == key {
            v.parse().ok()
        } else {
            None
        }
    })
}
pub fn group_prefix(c: &Config) -> String {
    use sha2::{Digest, Sha256};
    format!(
        "fb-{:x}-",
        u64::from_le_bytes(
            Sha256::digest(c.state.as_os_str().as_encoded_bytes())[..8]
                .try_into()
                .unwrap()
        )
    )
}
pub fn run(
    c: &Config,
    session: &str,
    branch: &Path,
    work: &Path,
    argv: &[String],
    secs: u64,
    cancel: &AtomicBool,
) -> Result<Value> {
    ensure!(
        !argv.is_empty()
            && argv.len() <= 512
            && argv.iter().map(String::len).sum::<usize>() <= 131072
            && !argv[0].is_empty(),
        "invalid argv"
    );
    ensure!(
        (1..=c.timeout_s).contains(&secs),
        "timeout outside worker limit"
    );
    let (slot, _lease) = (0..c.slots)
        .find_map(|i| {
            Lock::take(&c.state.join(format!("slot-{i}")), true, false)
                .ok()
                .map(|l| (i, l))
        })
        .context("busy: no free execution slots")?;
    let prefix = format!("{}{slot}-", group_prefix(c));
    for old in fs::read_dir(&c.cgroup)? {
        let old = old?;
        if old.file_name().to_string_lossy().starts_with(&prefix) {
            reap_group(&old.path())?;
        }
    }
    let id = host::random_id()?;
    let group = c.cgroup.join(format!("{prefix}{session}-{id}"));
    fs::create_dir(&group).context("create a job in the delegated cgroup")?;
    let _guard = Group(group.clone());
    for (file, value) in [
        ("memory.max", (c.memory_mib * 1048576).to_string()),
        ("memory.swap.max", "0".into()),
        ("memory.oom.group", "1".into()),
        ("pids.max", c.pids.to_string()),
        ("cpu.max", format!("{} 100000", c.cpu_percent * 1000)),
    ] {
        fs::write(group.join(file), value).with_context(|| format!("set cgroup {file}"))?;
    }
    let mut procs = File::options()
        .write(true)
        .open(group.join("cgroup.procs"))?;
    let filter = filter()?;
    let fd = filter.as_raw_fd();
    let mut cmd = Command::new("/usr/bin/bwrap");
    cmd.env_clear()
        .args([
            "--unshare-all",
            "--unshare-user",
            "--disable-userns",
            "--die-with-parent",
            "--new-session",
            "--cap-drop",
            "ALL",
            "--clearenv",
            "--ro-bind",
        ])
        .arg(c.state.join(session).join("toolchain"))
        .arg("/")
        .args([
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--bind",
        ])
        .arg(work)
        .args([
            "/work",
            "--chdir",
            "/work",
            "--setenv",
            "PATH",
            "/usr/local/bin:/usr/bin:/bin",
            "--setenv",
            "HOME",
            "/tmp",
            "--setenv",
            "LC_ALL",
            "C",
            "--seccomp",
        ])
        .arg(fd.to_string())
        .arg("--")
        .args(argv)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    unsafe {
        cmd.pre_exec(move || {
            // The kernel treats 0 as the writing process. Only async-signal-safe syscalls here.
            procs.write_all(b"0")?;
            libc::umask(0o022);
            if libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0
                || libc::fcntl(fd, libc::F_SETFD, 0) != 0
            {
                return Err(std::io::Error::last_os_error());
            }
            let limit = libc::rlimit {
                rlim_cur: 1073741824,
                rlim_max: 1073741824,
            };
            if libc::setrlimit(libc::RLIMIT_FSIZE, &limit) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    host::save(&branch.join("active"), &id)?;
    let start = Instant::now();
    let mut child = cmd.spawn().context("start bubblewrap")?;
    let stdout = child.stdout.take().unwrap();
    let stderr = child.stderr.take().unwrap();
    let out = thread::spawn(move || capture(stdout));
    let err = thread::spawn(move || capture(stderr));
    let mut reason = "exited";
    let status = loop {
        if let Some(s) = child.try_wait()? {
            break s;
        }
        reason = if start.elapsed() >= Duration::from_secs(secs) {
            "timeout"
        } else if cancel.load(Ordering::Relaxed) || branch.join(format!("cancel-{id}")).exists() {
            "cancelled"
        } else {
            "exited"
        };
        if reason != "exited" {
            fs::write(group.join("cgroup.kill"), "1")?;
            break child.wait()?;
        }
        thread::sleep(Duration::from_millis(5));
    };
    let elapsed = start.elapsed().as_micros();
    fs::write(group.join("cgroup.kill"), "1")?;
    let (stdout, ot) = out
        .join()
        .map_err(|_| anyhow::anyhow!("stdout reader failed"))?;
    let (stderr, et) = err
        .join()
        .map_err(|_| anyhow::anyhow!("stderr reader failed"))?;
    let cpu = fs::read_to_string(group.join("cpu.stat"))?;
    let memory = fs::read_to_string(group.join("memory.peak"))?;
    let events = fs::read_to_string(group.join("memory.events"))?;
    if field(&events, "oom_kill").unwrap_or(0) > 0 {
        reason = "oom";
    }
    reap_group(&group)?;
    Ok(
        json!({"run_id":id,"status":reason,"exit_code":status.code(),"signal":status.signal(),"wall_us":elapsed as u64,
        "cpu_us":field(&cpu,"usage_usec"),"peak_memory_bytes":memory.trim().parse::<u64>()?,"stdout":stdout,"stderr":stderr,"output_truncated":ot||et}),
    )
}
