use crate::{
    host::{self, Config, Lock},
    publish, runner,
};
use anyhow::{bail, ensure, Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    fs::{self, File},
    path::{Path, PathBuf},
    sync::atomic::AtomicBool,
    time::UNIX_EPOCH,
};

pub const VIEW: &str = ".bunshin-view";
#[derive(Deserialize, Serialize)]
struct Manifest {
    branches: Vec<String>,
    config: Value,
}
#[derive(Deserialize, Serialize)]
struct Journal {
    branch: String,
    edits: Vec<publish::Edit>,
}
#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub struct Args {
    pub branches: Option<Vec<String>>,
    pub session: Option<String>,
    pub branch: Option<String>,
    pub argv: Option<Vec<String>>,
    pub timeout_s: Option<u64>,
}
fn all_sessions(c: &Config) -> Result<Vec<PathBuf>> {
    let mut result = Vec::new();
    for e in fs::read_dir(&c.state)? {
        let e = e?;
        if host::session_id(&e.file_name().to_string_lossy()).is_ok() {
            result.push(e.path());
        }
    }
    Ok(result)
}
fn base(s: &Path) -> PathBuf {
    s.join("baseline")
}
fn work(s: &Path, b: &str) -> PathBuf {
    s.join("volumes").join(b).join(VIEW)
}
fn record(s: &Path, b: &str) -> PathBuf {
    s.join("records").join(b)
}
fn load(c: &Config, s: &Path) -> Result<Manifest> {
    let m: Manifest = host::read(&s.join("manifest"))?;
    ensure!(
        m.config == serde_json::to_value(c)?,
        "configuration changed; restore the session configuration"
    );
    Ok(m)
}
fn remove_session(c: &Config, s: &Path) -> Result<()> {
    let id = s.file_name().unwrap().to_string_lossy();
    let trash = c.state.join(format!(".drop-{id}"));
    fs::rename(s, &trash)?;
    host::sync_dir(&c.state)?;
    purge(c, &trash, &id)
}
fn purge(c: &Config, s: &Path, id: &str) -> Result<()> {
    for e in fs::read_dir(&c.cgroup)? {
        let e = e?;
        let n = e.file_name();
        let n = n.to_string_lossy();
        if n.starts_with(&runner::group_prefix(c)) && n.split('-').nth(3) == Some(id) {
            runner::reap_group(&e.path())?;
        }
    }
    let vols = s.join("volumes");
    if vols.exists() {
        for e in fs::read_dir(vols)? {
            host::destroy(&e?.path())?;
        }
    }
    let toolchain = s.join("toolchain");
    if toolchain.exists() {
        host::destroy(&toolchain)?;
    }
    if base(s).exists() {
        host::destroy(&base(s))?;
    }
    fs::remove_dir_all(s)?;
    host::sync_dir(&c.state)
}
fn commit(c: &Config, s: &Path) -> Result<()> {
    let j: Journal = host::read(&s.join("journal"))?;
    let stage = c.project.join(format!(
        ".bunshin-txn-{}",
        s.file_name().unwrap().to_string_lossy()
    ));
    publish::apply(c, &work(s, &j.branch), &j.edits, &stage)?;
    host::save(&s.join("done"), &j.branch)
}
fn gc_locked(c: &Config) -> Result<Value> {
    let mut removed = Vec::new();
    let mut errors = Vec::new();
    for entry in fs::read_dir(&c.state)? {
        let entry = entry?;
        if let Some(id) = entry.file_name().to_string_lossy().strip_prefix(".drop-") {
            if host::session_id(id).is_ok() {
                match purge(c, &entry.path(), id) {
                    Ok(()) => removed.push(id.into()),
                    Err(e) => errors.push(format!("{id}: {e:#}")),
                }
            }
        }
    }
    for s in all_sessions(c)? {
        let Ok(_lease) = Lock::take(&s.join("lock"), true, false) else {
            continue;
        };
        let id = s.file_name().unwrap().to_string_lossy().to_string();
        let r = (|| -> Result<bool> {
            if s.join("journal").exists() && !s.join("done").exists() {
                load(c, &s)?;
                let _writer = Lock::take(&c.state.join("project.lock"), true, true)?;
                commit(c, &s)?;
            }
            let last = fs::metadata(s.join("lease"))
                .and_then(|m| m.modified())
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|v| v.as_secs())
                .unwrap_or(0);
            if s.join("done").exists()
                || s.join("discard").exists()
                || !s.join("manifest").exists()
                || host::now().saturating_sub(last) >= c.ttl_s
            {
                remove_session(c, &s)?;
                return Ok(true);
            }
            for r in fs::read_dir(s.join("records"))? {
                settle_active(c, &r?.path())?;
            }
            Ok(false)
        })();
        match r {
            Ok(true) => removed.push(id),
            Err(e) => errors.push(format!("{id}: {e:#}")),
            _ => {}
        }
    }
    Ok(json!({"removed":removed,"errors":errors}))
}
fn check_mounts(c: &Config) -> Result<()> {
    // External mounts disappear in Btrfs snapshots. Reject them inside input roots.
    let mounts = fs::read_to_string("/proc/self/mountinfo")?;
    for line in mounts.lines() {
        if let Some(p) = line.split_whitespace().nth(4) {
            let p = p
                .replace("\\040", " ")
                .replace("\\011", "\t")
                .replace("\\012", "\n")
                .replace("\\134", "\\");
            ensure!(
                !Path::new(&p).starts_with(&c.rootfs) || Path::new(&p) == c.rootfs,
                "nested toolchain mount: {p}"
            );
            for n in &c.inputs {
                ensure!(
                    !Path::new(&p).starts_with(c.project.join(n)),
                    "input includes a mounted filesystem: {p}"
                );
            }
        }
    }
    Ok(())
}
fn create(c: &Config, branches: Vec<String>) -> Result<Value> {
    ensure!(
        (2..=16).contains(&branches.len())
            && branches.iter().all(|b| host::name(b))
            && branches
                .iter()
                .collect::<std::collections::HashSet<_>>()
                .len()
                == branches.len(),
        "supply 2..16 unique branch names"
    );
    let result = gc_locked(c)?;
    ensure!(
        result["errors"].as_array().unwrap().is_empty(),
        "recovery requires attention: {result}"
    );
    ensure!(
        all_sessions(c)?.len() < c.max_sessions,
        "session limit reached"
    );
    check_mounts(c)?;
    let _writer = Lock::take(&c.state.join("project.lock"), false, true)?;
    let id = host::random_id()?;
    let s = c.state.join(&id);
    host::private_dir(&s)?;
    let res = (|| -> Result<()> {
        host::private_dir(&s.join("volumes"))?;
        host::private_dir(&s.join("records"))?;
        host::snapshot(&c.project, &base(&s), true)?;
        ensure!(
            fs::symlink_metadata(base(&s).join(VIEW)).is_err(),
            "reserved path {VIEW} exists"
        );
        // Snapshotting skips nested subvolumes. Reject that layout.
        check_subvolumes(&c.project)?;
        check_subvolumes(&c.rootfs)?;
        let toolchain = s.join("toolchain");
        host::snapshot(&c.rootfs, &toolchain, true)?;
        for mount in ["dev", "proc", "tmp", "work"] {
            ensure!(
                fs::symlink_metadata(toolchain.join(mount))?.is_dir(),
                "toolchain needs a real /{mount} directory"
            );
        }
        for b in &branches {
            let vol = s.join("volumes").join(b);
            host::snapshot(&base(&s), &vol, false)?;
            let view = vol.join(VIEW);
            host::private_dir(&view)?;
            for n in &c.inputs {
                let src = vol.join(n);
                match fs::symlink_metadata(&src) {
                    Ok(m) => {
                        ensure!(
                            m.is_dir() || m.is_file(),
                            "input root must be a file or directory: {n}"
                        );
                        fs::rename(src, view.join(n))?;
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
                    Err(e) => return Err(e.into()),
                }
            }
            host::private_dir(&record(&s, b))?;
        }
        File::create(s.join("lease"))?;
        host::save(
            &s.join("manifest"),
            &Manifest {
                branches: branches.clone(),
                config: serde_json::to_value(c)?,
            },
        )?;
        host::sync_dir(&c.state)
    })();
    if let Err(error) = res {
        remove_session(c, &s).context("cleanup incomplete snapshot")?;
        return Err(error);
    }
    Ok(json!({"session":id,"branches":branches}))
}
fn check_subvolumes(root: &Path) -> Result<()> {
    use std::os::fd::AsRawFd;
    // BTRFS_IOC_GET_SUBVOL_ROOTREF returns up to 255 child rootrefs and
    // EOVERFLOW if more exist. Reject any child, including hidden roots.
    let f = File::open(root)?;
    let mut args = [0u64; 512];
    let rc = unsafe { libc::ioctl(f.as_raw_fd(), 0xd000943du32 as _, args.as_mut_ptr()) };
    if rc != 0 {
        return Err(std::io::Error::last_os_error()).context("inspect Btrfs child subvolumes");
    }
    ensure!(
        args[511].to_ne_bytes()[0] == 0,
        "nested project subvolumes are unsupported"
    );
    Ok(())
}
fn history(p: &Path) -> Result<Vec<Value>> {
    if p.exists() {
        host::read(p)
    } else {
        Ok(Vec::new())
    }
}
fn settle_active(c: &Config, r: &Path) -> Result<()> {
    let active = r.join("active");
    if !active.exists() {
        return Ok(());
    }
    let id: String = host::read(&active)?;
    for e in fs::read_dir(&c.cgroup)? {
        let e = e?;
        let n = e.file_name();
        let n = n.to_string_lossy();
        if n.starts_with(&runner::group_prefix(c)) && n.ends_with(&format!("-{id}")) {
            runner::reap_group(&e.path())?;
        }
    }
    let hp = r.join("history");
    let mut h = history(&hp)?;
    if !h.iter().any(|v| v["run_id"] == id) {
        append(&hp, &mut h, json!({"run_id":id,"status":"interrupted"}))?;
    }
    let _ = fs::remove_file(r.join(format!("cancel-{id}")));
    fs::remove_file(active)?;
    Ok(())
}
fn append(p: &Path, h: &mut Vec<Value>, v: Value) -> Result<()> {
    h.push(v);
    if h.len() > 8 {
        h.remove(0);
    }
    host::save(p, h)
}
pub fn call(c: &Config, method: &str, args: Args, cancel: &AtomicBool) -> Result<Value> {
    let exclusive = matches!(method, "snapshot" | "select" | "discard" | "gc");
    let registry = Lock::take(&c.state.join("registry.lock"), exclusive, true)?;
    if method == "gc" {
        return gc_locked(c);
    }
    if method == "snapshot" {
        return create(c, args.branches.context("branches required")?);
    }
    let id = args.session.context("session required")?;
    host::session_id(&id)?;
    let s = c.state.join(&id);
    ensure!(s.is_dir(), "unknown or expired session");
    let _session = Lock::take(&s.join("lock"), exclusive, false)?;
    let m = load(c, &s)?;
    ensure!(
        !s.join("journal").exists() && !s.join("done").exists() && !s.join("discard").exists(),
        "session closing; run gc for recovery"
    );
    File::create(s.join("lease"))?;
    if method == "discard" {
        host::save(&s.join("discard"), &true)?;
        remove_session(c, &s)?;
        return Ok(json!({"discarded":id}));
    }
    if !exclusive {
        drop(registry);
    }
    if method == "status" {
        return Ok(
            json!({"session":id,"branches":m.branches.iter().map(|b|json!({"name":b,"active":host::read::<String>(&record(&s,b).join("active")).ok()})).collect::<Vec<_>>()}),
        );
    }
    let b = args.branch.context("branch required")?;
    ensure!(m.branches.contains(&b), "unknown branch");
    let r = record(&s, &b);
    let view = work(&s, &b);
    if method == "cancel" {
        let rid: String = host::read(&r.join("active")).context("no active command")?;
        File::create(r.join(format!("cancel-{rid}")))?;
        return Ok(json!({"cancel_requested":rid}));
    }
    let _branch = Lock::take(&r.join("lock"), true, false)?;
    settle_active(c, &r)?;
    match method {
        "run" => {
            let v = runner::run(
                c,
                &id,
                &r,
                &view,
                &args.argv.context("argv required")?,
                args.timeout_s.unwrap_or(c.timeout_s),
                cancel,
            )?;
            let hp = r.join("history");
            let mut h = history(&hp)?;
            append(&hp, &mut h, v.clone())?;
            settle_active(c, &r)?;
            Ok(v)
        }
        "report" => Ok(
            json!({"branch":b,"runs":history(&r.join("history"))?,"changes":publish::report(c,&base(&s),&view)?}),
        ),
        "select" => {
            let _writer = Lock::take(&c.state.join("project.lock"), true, true)?;
            let edits = publish::edits(c, &base(&s), &view)?;
            publish::preflight(c, &base(&s), &view, &edits)?;
            let stage = c.project.join(format!(".bunshin-txn-{id}"));
            ensure!(
                fs::symlink_metadata(stage).is_err(),
                "transaction path occupied"
            );
            // Persist payload extents before making a roll-forward journal durable.
            host::sync_fs(&view)?;
            let n = edits.len();
            host::save(
                &s.join("journal"),
                &Journal {
                    branch: b.clone(),
                    edits,
                },
            )?;

            commit(c, &s)?;
            remove_session(c, &s)?;
            Ok(json!({"selected":b,"changed_paths":n,"session":id,"cleaned":true}))
        }
        _ => bail!("unknown tool"),
    }
}
