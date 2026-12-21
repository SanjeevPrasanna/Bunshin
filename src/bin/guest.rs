//! Minimal static guest agent for Firecracker's virtio-vsock device.
//! Protocol: four-byte big-endian JSON length followed by one JSON request/response.
#![cfg(target_os = "linux")]

use serde_json::{json, Value};
use std::{
    ffi::CString,
    fs,
    io::{Read, Write},
    os::fd::FromRawFd,
    os::unix::process::CommandExt,
    path::{Component, Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, Instant},
};

const PORT: u32 = 5000;
const MAX_FRAME: usize = 16 * 1024 * 1024;
const MAX_FILE: usize = 8 * 1024 * 1024;
const MAX_OUTPUT: usize = 64 * 1024;

#[repr(C)]
struct SockAddrVm {
    family: u16,
    reserved: u16,
    port: u32,
    cid: u32,
    flags: u8,
    zero: [u8; 3],
}

fn serve_client(mut stream: std::os::unix::net::UnixStream) -> anyhow::Result<()> {
    let mut header = [0; 4];
    stream.read_exact(&mut header)?;
    let size = u32::from_be_bytes(header) as usize;
    anyhow::ensure!(size <= MAX_FRAME, "request too large");
    let mut body = vec![0; size];
    stream.read_exact(&mut body)?;
    let request: Value = serde_json::from_slice(&body)?;
    let result = handle(&request);
    let response = match result {
        Ok(value) => json!({"ok":true,"result":value}),
        Err(error) => json!({"ok":false,"error":format!("{error:#}")}),
    };
    let data = serde_json::to_vec(&response)?;
    anyhow::ensure!(data.len() <= MAX_FRAME, "response too large");
    stream.write_all(&(data.len() as u32).to_be_bytes())?;
    stream.write_all(&data)?;
    stream.flush()?;
    Ok(())
}

fn safe_path(raw: &str, for_write: bool) -> anyhow::Result<PathBuf> {
    let path = Path::new(raw);
    anyhow::ensure!(
        path.is_absolute() && path.starts_with("/work"),
        "path must be within /work"
    );
    anyhow::ensure!(
        path.components()
            .all(|c| !matches!(c, Component::ParentDir)),
        "parent traversal is forbidden"
    );
    if for_write {
        fs::create_dir_all(
            path.parent()
                .ok_or_else(|| anyhow::anyhow!("missing parent"))?,
        )?;
        let parent = path
            .parent()
            .ok_or_else(|| anyhow::anyhow!("missing parent"))?
            .canonicalize()?;
        anyhow::ensure!(parent.starts_with("/work"), "resolved parent escapes /work");
        if let Ok(meta) = fs::symlink_metadata(path) {
            anyhow::ensure!(
                !meta.file_type().is_symlink(),
                "writing through symlinks is forbidden"
            );
        }
        Ok(parent.join(
            path.file_name()
                .ok_or_else(|| anyhow::anyhow!("missing file name"))?,
        ))
    } else {
        let resolved = path.canonicalize()?;
        anyhow::ensure!(
            resolved.starts_with("/work") && resolved.is_file(),
            "path must name a regular /work file"
        );
        Ok(resolved)
    }
}

fn decode64(s: &str) -> anyhow::Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut buf = 0u32;
    let mut bits = 0;
    for b in s.bytes().filter(|b| *b != b'=') {
        let value = match b {
            b'A'..=b'Z' => b - b'A',
            b'a'..=b'z' => b - b'a' + 26,
            b'0'..=b'9' => b - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => anyhow::bail!("invalid base64"),
        } as u32;
        buf = (buf << 6) | value;
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push((buf >> bits) as u8);
        }
    }
    Ok(out)
}

fn encode64(data: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut output = String::new();
    for chunk in data.chunks(3) {
        let a = chunk[0] as u32;
        let b = chunk.get(1).copied().unwrap_or(0) as u32;
        let c = chunk.get(2).copied().unwrap_or(0) as u32;
        output.push(TABLE[(a >> 2) as usize] as char);
        output.push(TABLE[(((a & 3) << 4) | (b >> 4)) as usize] as char);
        output.push(if chunk.len() > 1 {
            TABLE[(((b & 15) << 2) | (c >> 6)) as usize] as char
        } else {
            '='
        });
        output.push(if chunk.len() > 2 {
            TABLE[(c & 63) as usize] as char
        } else {
            '='
        });
    }
    output
}

fn handle(request: &Value) -> anyhow::Result<Value> {
    match request["op"].as_str().unwrap_or("") {
        "health" => Ok(json!({"ready":true})),
        "sync" => {
            unsafe {
                libc::sync();
            }
            Ok(json!({}))
        }
        "read" => {
            let path = safe_path(request["path"].as_str().unwrap_or(""), false)?;
            let data = fs::read(path)?;
            anyhow::ensure!(data.len() <= MAX_FILE, "file exceeds 8 MiB transfer limit");
            Ok(json!({"data":encode64(&data)}))
        }
        "write" => {
            let path = safe_path(request["path"].as_str().unwrap_or(""), true)?;
            let data = decode64(request["data"].as_str().unwrap_or(""))?;
            anyhow::ensure!(data.len() <= MAX_FILE, "file exceeds 8 MiB transfer limit");
            fs::write(path, data)?;
            std::os::unix::fs::chown(request["path"].as_str().unwrap(), Some(1000), Some(1000))?;
            Ok(json!({"written":true}))
        }
        "exec" => {
            let argv: Vec<String> = serde_json::from_value(request["argv"].clone())?;
            anyhow::ensure!(!argv.is_empty(), "argv cannot be empty");
            let timeout = request["timeout_s"].as_u64().unwrap_or(300).clamp(1, 86400);
            let mut cmd = Command::new(&argv[0]);
            cmd.args(&argv[1..])
                .current_dir("/work")
                .env_clear()
                .env("PATH", "/usr/local/bin:/usr/bin:/bin")
                .env("HOME", "/home/bunshin")
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped());
            unsafe {
                cmd.pre_exec(|| {
                    if libc::setgroups(0, std::ptr::null()) == -1 {
                        return Err(std::io::Error::last_os_error());
                    }
                    if libc::setgid(1000) == -1 || libc::setuid(1000) == -1 {
                        return Err(std::io::Error::last_os_error());
                    }
                    if libc::setpgid(0, 0) == -1 {
                        return Err(std::io::Error::last_os_error());
                    }
                    Ok(())
                });
            }
            if let Some(env) = request["env"].as_object() {
                for (k, v) in env {
                    if let Some(v) = v.as_str() {
                        cmd.env(k, v);
                    }
                }
            }
            let mut child = cmd.spawn()?;
            let out = child.stdout.take().unwrap();
            let err = child.stderr.take().unwrap();
            let stdout = std::thread::spawn(move || capture(out));
            let stderr = std::thread::spawn(move || capture(err));
            let deadline = Instant::now() + Duration::from_secs(timeout);
            let (exit_code, timed_out) = loop {
                if let Some(status) = child.try_wait()? {
                    break (status.code().unwrap_or(128), false);
                }
                if Instant::now() >= deadline {
                    unsafe {
                        libc::kill(-(child.id() as i32), libc::SIGKILL);
                    }
                    let status = child.wait()?;
                    break (status.code().unwrap_or(124), true);
                }
                std::thread::sleep(Duration::from_millis(10));
            };
            unsafe {
                libc::kill(-(child.id() as i32), libc::SIGKILL);
                while libc::waitpid(-1, std::ptr::null_mut(), libc::WNOHANG) > 0 {}
            }
            let (stdout, out_truncated) = stdout.join().unwrap_or_default();
            let (stderr, err_truncated) = stderr.join().unwrap_or_default();
            Ok(
                json!({"exit_code":if timed_out { 124 } else { exit_code }, "timed_out":timed_out,
                      "stdout":encode64(&stdout), "stderr":encode64(&stderr), "output_truncated":out_truncated || err_truncated}),
            )
        }
        "post_restore" => {
            let entropy = decode64(request["entropy"].as_str().unwrap_or(""))?;
            anyhow::ensure!(
                entropy.len() >= 32,
                "host entropy seed must be at least 32 bytes"
            );
            let mut urandom = fs::OpenOptions::new().write(true).open("/dev/urandom")?;
            urandom.write_all(&entropy)?;
            fs::write("/etc/machine-id", format!("{}\n", uuid_v4()))?;
            let unix_time = request["unix_time"].as_u64().unwrap_or(0).to_string();
            let timestamp = format!("@{unix_time}");
            let _ = Command::new("date").args(["-u", "-s", &timestamp]).status();
            if let Ok(entries) = fs::read_dir("/etc/ssh") {
                for item in entries.flatten() {
                    let name = item.file_name().to_string_lossy().to_string();
                    if name.starts_with("ssh_host_")
                        && (name.ends_with("_key") || name.ends_with("_key.pub"))
                    {
                        let _ = fs::remove_file(item.path());
                    }
                }
            }
            let _ = Command::new("ssh-keygen").arg("-A").status();
            Ok(json!({"entropy_refreshed":true,"machine_id_rotated":true}))
        }
        op => anyhow::bail!("unknown operation: {op}"),
    }
}

fn capture(mut reader: impl Read) -> (Vec<u8>, bool) {
    let mut out = Vec::new();
    let mut buf = [0u8; 8192];
    let mut truncated = false;
    loop {
        match reader.read(&mut buf) {
            Ok(0) | Err(_) => break,
            Ok(n) => {
                let available = MAX_OUTPUT.saturating_sub(out.len());
                out.extend_from_slice(&buf[..n.min(available)]);
                truncated |= n > available;
            }
        }
    }
    (out, truncated)
}

fn uuid_v4() -> String {
    let mut b = [0u8; 16];
    let _ = fs::File::open("/dev/urandom").and_then(|mut f| f.read_exact(&mut b));
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    format!("{:02x}{:02x}{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}", b[0],b[1],b[2],b[3],b[4],b[5],b[6],b[7],b[8],b[9],b[10],b[11],b[12],b[13],b[14],b[15])
}

fn mount_fs(kind: &str, target: &str) -> anyhow::Result<()> {
    let source = CString::new(kind)?;
    let target_c = CString::new(target)?;
    let kind_c = CString::new(kind)?;
    let result = unsafe {
        libc::mount(
            source.as_ptr(),
            target_c.as_ptr(),
            kind_c.as_ptr(),
            0,
            std::ptr::null(),
        )
    };
    anyhow::ensure!(
        result == 0 || std::io::Error::last_os_error().raw_os_error() == Some(libc::EBUSY),
        "mount {kind} on {target}: {}",
        std::io::Error::last_os_error()
    );
    Ok(())
}

fn main() -> anyhow::Result<()> {
    anyhow::ensure!(
        unsafe { libc::geteuid() } == 0,
        "guest agent must start as init/root"
    );
    for directory in ["/proc", "/sys", "/dev", "/work", "/tmp", "/home/bunshin"] {
        fs::create_dir_all(directory)?;
    }
    mount_fs("proc", "/proc")?;
    mount_fs("sysfs", "/sys")?;
    mount_fs("devtmpfs", "/dev")?;
    unsafe {
        libc::chown(c"/work".as_ptr(), 1000, 1000);
    }
    unsafe {
        libc::chmod(c"/work".as_ptr(), 0o755);
    }
    let fd = unsafe { libc::socket(40, libc::SOCK_STREAM | libc::SOCK_CLOEXEC, 0) };
    anyhow::ensure!(fd >= 0, "AF_VSOCK unavailable");
    let address = SockAddrVm {
        family: 40,
        reserved: 0,
        port: PORT,
        cid: u32::MAX,
        flags: 0,
        zero: [0; 3],
    };
    let result = unsafe {
        libc::bind(
            fd,
            &address as *const _ as *const libc::sockaddr,
            std::mem::size_of::<SockAddrVm>() as u32,
        )
    };
    anyhow::ensure!(
        result == 0,
        "bind AF_VSOCK: {}",
        std::io::Error::last_os_error()
    );
    anyhow::ensure!(
        unsafe { libc::listen(fd, 128) } == 0,
        "listen AF_VSOCK failed"
    );
    loop {
        let client = unsafe {
            libc::accept4(
                fd,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                libc::SOCK_CLOEXEC,
            )
        };
        if client < 0 {
            continue;
        }
        let stream = unsafe { std::os::unix::net::UnixStream::from_raw_fd(client) };
        let _ = serve_client(stream);
    }
}
