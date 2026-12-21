use anyhow::{bail, ensure, Context, Result};
use serde::{Deserialize, Serialize};
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    os::unix::{
        fs::{MetadataExt, OpenOptionsExt, PermissionsExt},
        io::AsRawFd,
    },
    path::{Path, PathBuf},
    time::{SystemTime, UNIX_EPOCH},
};

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub project: PathBuf,
    pub state: PathBuf,
    pub rootfs: PathBuf,
    pub cgroup: PathBuf,
    pub inputs: Vec<String>,
    pub publish: Vec<String>,
    pub slots: usize,
    pub memory_mib: u64,
    pub cpu_percent: u64,
    pub pids: u64,
    pub timeout_s: u64,
    pub ttl_s: u64,
    pub max_sessions: usize,
}

pub fn name(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 64
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_-.".contains(&b))
        && !s.starts_with('.')
        && !s.starts_with('-')
}
pub fn session_id(s: &str) -> Result<()> {
    ensure!(
        s.len() == 32 && s.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid session id"
    );
    Ok(())
}
pub fn uid() -> u32 {
    unsafe { libc::geteuid() }
}
pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}
pub fn random_id() -> Result<String> {
    let mut b = [0u8; 16];
    File::open("/dev/urandom")?.read_exact(&mut b)?;
    Ok(b.iter().map(|b| format!("{b:02x}")).collect())
}
impl Config {
    pub fn load(path: &Path) -> Result<Self> {
        let meta = fs::metadata(path).context("open worker configuration")?;
        ensure!(
            (meta.uid() == uid() || meta.uid() == 0) && meta.mode() & 0o022 == 0,
            "unsafe configuration ownership or permissions"
        );
        let c: Self = serde_json::from_reader(File::open(path)?)?;
        c.validate()?;
        Ok(c)
    }
    pub fn validate(&self) -> Result<()> {
        for p in [&self.project, &self.state, &self.rootfs, &self.cgroup] {
            ensure!(
                p.is_absolute() && p.canonicalize()? == *p && p.is_dir() && p.parent().is_some(),
                "expected canonical absolute directory: {}",
                p.display()
            );
        }
        let paths = [&self.project, &self.state, &self.rootfs, &self.cgroup];
        for (i, a) in paths.iter().enumerate() {
            for b in &paths[i + 1..] {
                ensure!(
                    !a.starts_with(b) && !b.starts_with(a),
                    "overlapping worker paths"
                );
            }
        }
        let sm = fs::metadata(&self.state)?;
        ensure!(
            sm.uid() == uid() && sm.mode() & 0o077 == 0,
            "state must be private (0700) and worker-owned"
        );
        let project = fs::metadata(&self.project)?;
        let toolchain = fs::metadata(&self.rootfs)?;
        ensure!(
            project.ino() == 256 && toolchain.ino() == 256,
            "project and toolchain must be Btrfs subvolumes"
        );
        ensure!(uid() != 0, "run the worker as an unprivileged account");
        ensure!(
            self.inputs.len() <= 64
                && !self.publish.is_empty()
                && self
                    .inputs
                    .iter()
                    .all(|x| name(x.strip_prefix('.').unwrap_or(x)) && x != ".bunshin-view")
                && self
                    .publish
                    .iter()
                    .all(|x| x != ".git" && self.inputs.contains(x)),
            "publish and input roots must be explicit top-level names"
        );
        for list in [&self.inputs, &self.publish] {
            let unique: std::collections::HashSet<_> = list.iter().collect();
            ensure!(unique.len() == list.len(), "duplicate configured root");
        }
        ensure!(
            (1..=64).contains(&self.slots)
                && (1..=64).contains(&self.max_sessions)
                && (16..=65536).contains(&self.memory_mib)
                && (1..=6400).contains(&self.cpu_percent)
                && (4..=8192).contains(&self.pids)
                && (1..=86400).contains(&self.timeout_s)
                && (1..=604800).contains(&self.ttl_s),
            "limits out of range"
        );
        Ok(())
    }
}
pub fn sync_fs(p: &Path) -> Result<()> {
    let file = File::open(p)?;
    if unsafe { libc::syncfs(file.as_raw_fd()) } != 0 {
        return Err(std::io::Error::last_os_error()).context("sync filesystem");
    }
    Ok(())
}
pub fn sync_dir(p: &Path) -> Result<()> {
    File::open(p)?.sync_all()?;
    Ok(())
}
pub fn save<T: Serialize>(p: &Path, value: &T) -> Result<()> {
    let parent = p.parent().context("missing parent")?;
    let tmp = parent.join(format!(".write-{}", random_id()?));
    let result = (|| -> Result<()> {
        let mut f = OpenOptions::new()
            .create_new(true)
            .write(true)
            .mode(0o600)
            .open(&tmp)?;
        serde_json::to_writer(&mut f, value)?;
        f.flush()?;
        f.sync_all()?;
        fs::rename(&tmp, p)?;
        sync_dir(parent)
    })();
    if result.is_err() {
        let _ = fs::remove_file(tmp);
    }
    result
}
pub fn read<T: serde::de::DeserializeOwned>(p: &Path) -> Result<T> {
    Ok(serde_json::from_reader(
        File::open(p).with_context(|| format!("open {}", p.display()))?,
    )?)
}
pub fn private_dir(p: &Path) -> Result<()> {
    fs::create_dir(p)?;
    fs::set_permissions(p, fs::Permissions::from_mode(0o700))?;
    Ok(())
}
pub struct Lock {
    _file: File,
}
impl Lock {
    pub fn take(path: &Path, exclusive: bool, wait: bool) -> Result<Self> {
        let f = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .open(path)?;
        let mut op = if exclusive {
            libc::LOCK_EX
        } else {
            libc::LOCK_SH
        };
        if !wait {
            op |= libc::LOCK_NB;
        }
        if unsafe { libc::flock(f.as_raw_fd(), op) } != 0 {
            return Err(std::io::Error::last_os_error()).context("busy: lock unavailable");
        }
        Ok(Self { _file: f })
    }
}

// linux/uapi/linux/btrfs.h, generic Linux ioctl ABI on x86-64 and arm64.
#[repr(C)]
struct SnapArgs {
    fd: i64,
    transid: u64,
    flags: u64,
    unused: [u64; 4],
    name: [u8; 4040],
}
pub fn snapshot(from: &Path, to: &Path, readonly: bool) -> Result<()> {
    let src = File::open(from)?;
    let parent = File::open(to.parent().unwrap())?;
    let mut args = SnapArgs {
        fd: src.as_raw_fd() as i64,
        transid: 0,
        flags: if readonly { 2 } else { 0 },
        unused: [0; 4],
        name: [0; 4040],
    };
    let n = to.file_name().context("snapshot name")?.as_encoded_bytes();
    ensure!(n.len() < 256, "long snapshot name");
    args.name[..n.len()].copy_from_slice(n);
    if unsafe { libc::ioctl(parent.as_raw_fd(), 0x50009417u32 as _, &args) } != 0 {
        bail!(
            "Btrfs snapshot {}: {}",
            from.display(),
            std::io::Error::last_os_error()
        )
    }
    Ok(())
}
pub fn destroy(p: &Path) -> Result<()> {
    // user_subvol_rm_allowed checks write permission on the doomed inode.
    // Thaw only after the session has been renamed to a private tombstone.
    let sub = File::open(p)?;
    let mut flags = 0u64;
    if unsafe { libc::ioctl(sub.as_raw_fd(), 0x80089419u32 as _, &mut flags) } != 0 {
        return Err(std::io::Error::last_os_error()).context("get subvolume flags");
    }
    if flags & 2 != 0 {
        flags &= !2;
        if unsafe { libc::ioctl(sub.as_raw_fd(), 0x4008941au32 as _, &flags) } != 0 {
            return Err(std::io::Error::last_os_error()).context("thaw retired snapshot");
        }
    }

    let parent = File::open(p.parent().unwrap())?;
    let mut arg = [0u64; 512];
    let n = p.file_name().context("subvolume name")?.as_encoded_bytes();
    ensure!(n.len() < 256, "long subvolume name");
    unsafe {
        std::ptr::copy_nonoverlapping(n.as_ptr(), arg.as_mut_ptr().cast::<u8>().add(8), n.len());
    }
    if unsafe { libc::ioctl(parent.as_raw_fd(), 0x5000940fu32 as _, arg.as_ptr()) } != 0 {
        bail!(
            "Btrfs delete {}: {}",
            p.display(),
            std::io::Error::last_os_error()
        );
    }
    Ok(())
}
